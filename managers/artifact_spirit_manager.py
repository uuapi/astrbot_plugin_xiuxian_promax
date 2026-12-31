# managers/artifact_spirit_manager.py
"""器灵 v3.60.0 - 唤醒本命武器器灵，消耗材料蕴养提升永久战斗加成

玩法：
- /器灵：查看器灵等级、加成与下一阶消耗
- /器灵 觉醒：装备武器后唤醒器灵（Lv.1），消耗 5,000 灵石 + 强化石x2
- /器灵 蕴养：消耗灵石与真实材料提升器灵等级（上限 Lv.10）

加成：
- 每级 +1.5% 物理/法术攻防倍率，+1% 暴击率（Lv.10：+15% 攻防 / +10% 暴击）
- 器灵数据存于 players.permanent_bonus["artifact_spirit"]，由 EquipmentManager.get_combat_effects 同步读取

约定：
- 不建新表、无需数据库迁移；全部状态在 permanent_bonus JSON 内
- 觉醒/蕴养在 BEGIN IMMEDIATE 事务内重读玩家最新 permanent_bonus、条件扣款与扣材料，
  只写回 permanent_bonus 字段（不覆盖称号/词条/炼器等级）
"""

import json
import time
from typing import Dict, Optional, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["ArtifactSpiritManager"]


class ArtifactSpiritManager:
    """器灵管理器"""

    MAX_LEVEL = 10
    BONUS_PER_LEVEL = 0.015
    CRIT_PER_LEVEL = 1.0
    SPIRIT_FIELD = "artifact_spirit"

    GOLD_COSTS = [5000, 10000, 15000, 25000, 40000, 60000, 80000, 110000, 150000, 200000]

    def __init__(self, db: DataBase, storage_ring_mgr=None, config_manager=None):
        self.db = db
        self.storage_ring_mgr = storage_ring_mgr
        self.config_manager = config_manager

    # ===== 读取与纯函数 =====

    @staticmethod
    def _parse_bonus(player: Player) -> Dict:
        try:
            data = json.loads(player.permanent_bonus) if player.permanent_bonus else {}
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}

    @classmethod
    def _parse_spirit(cls, bonus_data: Dict) -> Dict:
        spirit = (bonus_data or {}).get(cls.SPIRIT_FIELD)
        if not isinstance(spirit, dict):
            return {"level": 0, "name": "", "weapon": "", "awakened_at": 0}
        try:
            level = max(0, min(cls.MAX_LEVEL, int(spirit.get("level", 0) or 0)))
        except (TypeError, ValueError):
            level = 0
        try:
            awakened_at = int(spirit.get("awakened_at", 0) or 0)
        except (TypeError, ValueError):
            awakened_at = 0
        return {
            "level": level,
            "name": str(spirit.get("name", "") or ""),
            "weapon": str(spirit.get("weapon", "") or ""),
            "awakened_at": awakened_at,
        }

    def get_spirit(self, player: Player) -> Dict:
        return self._parse_spirit(self._parse_bonus(player))

    @classmethod
    def get_upgrade_cost(cls, level: int) -> Dict:
        try:
            lv = max(0, min(cls.MAX_LEVEL - 1, int(level)))
        except (TypeError, ValueError):
            lv = 0
        items = {"强化石": 2 + lv // 2}
        if lv >= 2:
            items["洗练石"] = 1 + lv // 4
        if lv >= 5:
            items["空间石"] = 1 + (1 if lv >= 8 else 0)
        return {"gold": int(cls.GOLD_COSTS[lv]), "items": items}

    @classmethod
    def bonus_text(cls, level: int) -> str:
        try:
            lv = max(0, min(cls.MAX_LEVEL, int(level)))
        except (TypeError, ValueError):
            lv = 0
        return f"+{lv * cls.BONUS_PER_LEVEL * 100:.1f}% 攻防 / +{lv * cls.CRIT_PER_LEVEL:.0f}% 暴击"

    def _weapon_name(self, player: Player) -> str:
        weapon = (getattr(player, "weapon", "") or "").strip()
        if not weapon:
            return ""
        if self.config_manager:
            weapons = getattr(self.config_manager, "weapons_data", {}) or {}
            items = getattr(self.config_manager, "items_data", {}) or {}
            if weapon not in weapons and weapon not in items:
                return ""
        return weapon

    # ===== 面板 =====

    async def get_panel(self, player: Player) -> str:
        spirit = self.get_spirit(player)
        level = int(spirit.get("level", 0) or 0)
        weapon = (getattr(player, "weapon", "") or "").strip()
        name = spirit.get("name") or (f"{weapon}之灵" if weapon else "未觉醒")
        lines = [
            f"🗡️【器灵】{name}",
            "━━━━━━━━━━━━━━━",
            f"本命武器：{weapon or '未装备'}",
            f"器灵等级：Lv.{level}/{self.MAX_LEVEL}",
            f"当前加成：{self.bonus_text(level)}（计入战斗攻防与暴击）",
            "━━━━━━━━━━━━━━━",
        ]
        if level >= self.MAX_LEVEL:
            lines.append("✨ 器灵已臻圆满（Lv.10），无需继续蕴养。")
        else:
            cost = self.get_upgrade_cost(level)
            item_text = "、".join(f"{k}x{v}" for k, v in cost["items"].items())
            lines.append(f"下一阶消耗：{cost['gold']:,} 灵石 + {item_text}")
            if level <= 0:
                if weapon:
                    lines.append("💡 /器灵 觉醒 唤醒本命器灵（需装备武器）")
                else:
                    lines.append("💡 请先装备一把武器，再发送 /器灵 觉醒")
            else:
                lines.append("💡 /器灵 蕴养 消耗材料提升器灵等级")
        lines.append("💡 器灵永久随主，换武器仍生效")
        return "\n".join(lines)

    # ===== 觉醒 / 蕴养 =====

    async def awaken(self, player: Player) -> Tuple[bool, str]:
        spirit = self.get_spirit(player)
        if int(spirit.get("level", 0) or 0) > 0:
            return False, "❌ 你的器灵已经觉醒，使用 /器灵 蕴养 提升等级。"
        if not self._weapon_name(player):
            return False, "❌ 请先装备一把武器，才能唤醒器灵。"
        return await self._do_upgrade(player, awaken_only=True)

    async def upgrade(self, player: Player) -> Tuple[bool, str]:
        spirit = self.get_spirit(player)
        level = int(spirit.get("level", 0) or 0)
        if level <= 0:
            return False, "❌ 你尚未觉醒器灵，请先发送 /器灵 觉醒。"
        if level >= self.MAX_LEVEL:
            return False, f"✨ 器灵已臻圆满（Lv.{self.MAX_LEVEL}），无需继续蕴养。"
        if not self._weapon_name(player):
            return False, "❌ 请先装备一把武器，才能蕴养器灵。"
        return await self._do_upgrade(player, awaken_only=False)

    async def _do_upgrade(self, player: Player, awaken_only: bool) -> Tuple[bool, str]:
        uid = player.user_id
        if not self.storage_ring_mgr:
            return False, "❌ 储物戒系统不可用，无法扣除器灵材料。"
        await self.db.begin_immediate()
        fresh = None
        cost = None
        new_level = 0
        spirit_name = ""
        weapon = ""
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            bonus_data = self._parse_bonus(fresh)
            spirit = self._parse_spirit(bonus_data)
            cur_level = int(spirit.get("level", 0) or 0)
            if awaken_only:
                if cur_level > 0:
                    await self.db.conn.rollback()
                    return False, "❌ 你的器灵已经觉醒，使用 /器灵 蕴养 提升等级。"
                cost = self.get_upgrade_cost(0)
                new_level = 1
            else:
                if cur_level <= 0:
                    await self.db.conn.rollback()
                    return False, "❌ 你尚未觉醒器灵，请先发送 /器灵 觉醒。"
                if cur_level >= self.MAX_LEVEL:
                    await self.db.conn.rollback()
                    return False, f"✨ 器灵已臻圆满（Lv.{self.MAX_LEVEL}），无需继续蕴养。"
                cost = self.get_upgrade_cost(cur_level)
                new_level = cur_level + 1
            weapon = self._weapon_name(fresh)
            if not weapon:
                await self.db.conn.rollback()
                return False, "❌ 请先装备一把武器，才能觉醒/蕴养器灵。"
            if int(fresh.gold or 0) < int(cost["gold"]):
                await self.db.conn.rollback()
                return False, (
                    f"❌ 灵石不足！器灵升至 Lv.{new_level} 需要 {cost['gold']:,} 灵石，"
                    f"你当前有 {int(fresh.gold or 0):,} 灵石。"
                )
            items = fresh.get_storage_ring_items()
            if not isinstance(items, dict):
                items = {}
            missing = []
            for item_name, need in cost["items"].items():
                have = int(items.get(item_name, 0) or 0)
                if have < need:
                    missing.append(f"{item_name} 需{need}/有{have}")
            if missing:
                await self.db.conn.rollback()
                return False, f"❌ 器灵材料不足：{'、'.join(missing)}。"
            for item_name, need in cost["items"].items():
                ok, msg = await self.storage_ring_mgr.retrieve_item(
                    fresh, item_name, need, external_transaction=True
                )
                if not ok:
                    await self.db.conn.rollback()
                    return False, f"❌ 扣除【{item_name}】失败：{msg}"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (int(cost["gold"]), uid, int(cost["gold"])),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 灵石不足，器灵提升失败。"
            spirit_name = spirit.get("name") or f"{weapon}之灵"
            bonus_data[self.SPIRIT_FIELD] = {
                "level": new_level,
                "name": spirit_name,
                "weapon": weapon,
                "awakened_at": int(spirit.get("awakened_at", 0) or 0) or int(time.time()),
            }
            fresh.permanent_bonus = json.dumps(bonus_data, ensure_ascii=False)
            await self.db.update_player_fields(
                uid, permanent_bonus=fresh.permanent_bonus, commit=False
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[器灵] 提升异常: {e}")
            return False, "❌ 器灵提升失败，已取消（材料与灵石未扣除），请稍后再试。"

        player.gold = max(0, int(player.gold or 0) - int(cost["gold"]))
        player.permanent_bonus = fresh.permanent_bonus
        try:
            player.set_storage_ring_items(fresh.get_storage_ring_items())
        except Exception:
            pass
        item_text = "、".join(f"{k}x{v}" for k, v in cost["items"].items())
        action = "觉醒" if awaken_only else "蕴养"
        return True, (
            f"🗡️【器灵】{spirit_name} {action}成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"器灵等级：Lv.{new_level}/{self.MAX_LEVEL}\n"
            f"当前加成：{self.bonus_text(new_level)}\n"
            f"消耗：{cost['gold']:,} 灵石 + {item_text}\n"
            f"💡 /器灵 查看详情 · /器灵 蕴养 继续提升"
        )
