# managers/sect_industry_manager.py
"""宗门产业 v3.59.0 - 宗门成员共同投资产业，每日领取产业分红

玩法：
- /宗门产业：查看本宗产业等级、每日收益与今日领取状态
- /宗门产业 投资 <产业名> <灵石>：任一宗门成员一次捐足升级费用即可提升 1 级
- /宗门产业 领取：每日 1 次领取产业分红（灵石/修为/真实材料 + 宗门贡献）

约定：
- 状态全部存 system_config，不建新表、无需数据库迁移
  sect_industry_<sect_id>（JSON：产业名 → 等级）
  sect_industry_daily_<uid>_<YYYYMMDD>（每日领取标记，随日键清理）
- 投资在 BEGIN IMMEDIATE 事务内重读等级与余额，条件扣款后写回等级
- 领取在事务内重读玩家/产业/日键，防并发重复领取
"""

import json
import time
from typing import Dict, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["SectIndustryManager", "INDUSTRIES", "MAX_LEVEL", "KEY_PREFIX"]

INDUSTRIES: Dict[str, dict] = {
    "灵矿场": {"base_cost": 10000, "desc": "每日领取灵石", "icon": "⛏️"},
    "灵药园": {"base_cost": 12000, "desc": "每日领取修为", "icon": "🌿"},
    "百宝坊": {"base_cost": 15000, "desc": "每日领取强化材料", "icon": "🏪"},
}
MAX_LEVEL = 5
KEY_PREFIX = "sect_industry_"
DAILY_PREFIX = "sect_industry_daily_"


class SectIndustryManager:
    """宗门产业：众人拾柴，产业兴宗"""

    def __init__(self, db: DataBase):
        self.db = db

    # ===== 存取与纯函数 =====

    @staticmethod
    def _data_key(sect_id: int) -> str:
        return f"{KEY_PREFIX}{int(sect_id)}"

    @classmethod
    def _daily_key(cls, user_id: str, day: str = None) -> str:
        day = day or time.strftime("%Y%m%d", time.localtime())
        return f"{DAILY_PREFIX}{user_id}_{day}"

    @staticmethod
    def _parse_levels(raw) -> Dict[str, int]:
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        levels: Dict[str, int] = {}
        for name in INDUSTRIES:
            try:
                levels[name] = max(0, min(MAX_LEVEL, int(data.get(name, 0) or 0)))
            except (TypeError, ValueError):
                levels[name] = 0
        return levels

    async def _get_raw(self, key: str):
        async with self.db.conn.execute(
            "SELECT value FROM system_config WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def _put_raw(self, key: str, value: str, now: int):
        await self.db.conn.execute(
            "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, now),
        )

    @staticmethod
    def next_cost(industry: str, cur_lv: int) -> int:
        return int(INDUSTRIES[industry]["base_cost"] * (int(cur_lv) + 1))

    @staticmethod
    def _mine_gold(level: int) -> int:
        return 0 if level <= 0 else 1500 + 1500 * level

    @staticmethod
    def _herb_exp(level: int) -> int:
        return 0 if level <= 0 else 2000 * level

    @staticmethod
    def _shop_items(level: int) -> Dict[str, int]:
        if level <= 0:
            return {}
        items: Dict[str, int] = {"强化石": 1 + (1 if level >= 5 else 0)}
        if level >= 3:
            items["洗练石"] = 1
        if level >= 5:
            items["空间石"] = 1
        return items

    async def _load_levels(self, sect_id: int) -> Dict[str, int]:
        raw = await self.db.ext.get_system_config(self._data_key(sect_id))
        return self._parse_levels(raw)

    async def _alliance_building_in_tx(self, sect_id: int) -> int:
        """读取所属联盟的聚灵阵等级（无联盟返回 0）；事务内裸读不提交"""
        try:
            aid = await self._get_raw(f"sect_alliance_of_{int(sect_id)}")
            if not aid:
                return 0
            raw = await self._get_raw(f"sect_alliance_{aid}")
            if not raw:
                return 0
            data = json.loads(raw)
            if not isinstance(data, dict):
                return 0
            if str(sect_id) not in (data.get("sects") or {}):
                return 0
            return max(0, min(5, int(data.get("building", 0) or 0)))
        except (TypeError, ValueError, json.JSONDecodeError):
            return 0

    # ===== 面板 =====

    async def get_panel(self, player: Player) -> str:
        if not getattr(player, "sect_id", 0):
            return "🚫 你尚未加入宗门，无法查看宗门产业。先 /创建宗门 或 /加入宗门 吧！"
        try:
            await self.db.ext.ensure_system_config_table()
            sect = await self.db.ext.get_sect_by_id(int(player.sect_id))
            if not sect:
                return "❌ 你的宗门信息异常，请重新加入宗门。"
            levels = await self._load_levels(int(player.sect_id))
            claimed = await self.db.ext.get_system_config(self._daily_key(player.user_id))
        except Exception as e:
            logger.error(f"[宗门产业] 读取面板异常: {e}")
            return "❌ 宗门产业面板读取失败，请稍后再试。"

        lines = [
            f"🏭【宗门产业】{sect.sect_name}",
            "━━━━━━━━━━━━━━━",
        ]
        for name, cfg in INDUSTRIES.items():
            lv = int(levels.get(name, 0))
            if lv >= MAX_LEVEL:
                next_text = "已满级"
            else:
                next_text = f"升 {lv + 1} 级需 {self.next_cost(name, lv):,} 灵石"
            lines.append(f"{cfg['icon']} {name} Lv.{lv}/{MAX_LEVEL} · {cfg['desc']}（{next_text}）")
            if name == "灵矿场" and lv > 0:
                lines.append(f"   └ 每日灵石 +{self._mine_gold(lv):,}")
            elif name == "灵药园" and lv > 0:
                lines.append(f"   └ 每日修为 +{self._herb_exp(lv):,}")
            elif name == "百宝坊" and lv > 0:
                item_text = "、".join(f"{k}x{v}" for k, v in self._shop_items(lv).items())
                lines.append(f"   └ 每日材料：{item_text}")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append(f"今日产业分红：{'已领取 ✅' if claimed else '可领取 💰'}")
        lines.append("💡 投资：/宗门产业 投资 <产业名> <灵石>（任一成员可投资，一次捐足升级）")
        lines.append("💡 领取：/宗门产业 领取（每日 1 次）")
        return "\n".join(lines)

    # ===== 投资 =====

    async def invest(self, player: Player, industry: str, amount: int) -> Tuple[bool, str]:
        industry = (industry or "").strip()
        if industry not in INDUSTRIES:
            names = " / ".join(INDUSTRIES)
            return False, f"❌ 未知产业「{industry or '???'}」。可选：{names}。"
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            return False, "❌ 投资灵石须为整数。"
        if amount <= 0:
            return False, "❌ 投资灵石须为正整数。"

        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh or not fresh.sect_id:
                await self.db.conn.rollback()
                return False, "🚫 散修无宗可投产业（或已不在宗门中）。先 /创建宗门 或 /加入宗门 吧！"
            sect = await self.db.ext.get_sect_by_id(int(fresh.sect_id))
            if not sect:
                await self.db.conn.rollback()
                return False, "❌ 宗门信息异常，投资已取消。"
            sect_id = int(fresh.sect_id)
            raw = await self._get_raw(self._data_key(sect_id))
            levels = self._parse_levels(raw)
            cur_lv = int(levels.get(industry, 0))
            if cur_lv >= MAX_LEVEL:
                await self.db.conn.rollback()
                return False, f"✨【{industry}】已臻满级（{MAX_LEVEL} 级），无需继续投资。"
            cost = self.next_cost(industry, cur_lv)
            if amount < cost:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 投资不足。【{industry}】升至 {cur_lv + 1} 级需一次捐足 "
                    f"{cost:,} 灵石（你投入 {amount:,}）。"
                )
            if int(fresh.gold or 0) < cost:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足（持有 {int(fresh.gold or 0):,}，需 {cost:,}）。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (cost, uid, cost),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足（需 {cost:,}）。"
            levels[industry] = cur_lv + 1
            await self._put_raw(
                self._data_key(sect_id),
                json.dumps(levels, ensure_ascii=False),
                now,
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门产业] 投资异常: {e}")
            return False, "❌ 投资失败，已取消（灵石未扣除），请稍后再试。"

        latest = await self.db.get_player_by_id(uid)
        if latest:
            player.gold = latest.gold
        else:
            player.gold = max(0, int(fresh.gold or 0) - cost)
        per_text = ""
        if industry == "灵矿场":
            per_text = f"\n每日灵石：{self._mine_gold(cur_lv + 1):,}"
        elif industry == "灵药园":
            per_text = f"\n每日修为：{self._herb_exp(cur_lv + 1):,}"
        elif industry == "百宝坊":
            per_text = "\n每日材料：" + "、".join(
                f"{k}x{v}" for k, v in self._shop_items(cur_lv + 1).items()
            )
        return True, (
            f"🏭【{sect.sect_name}】产业投资成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"{INDUSTRIES[industry]['icon']} {industry} 升至 Lv.{cur_lv + 1}/{MAX_LEVEL}{per_text}\n"
            f"💰 投入 {cost:,} 灵石（由 {player.user_name or uid[:8]} 慷慨解囊）\n"
            f"💡 /宗门产业 领取 每日分红"
        )

    # ===== 领取分红 =====

    async def claim(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh or not fresh.sect_id:
                await self.db.conn.rollback()
                return False, "🚫 你已不在宗门中，无法领取产业分红。"
            sect = await self.db.ext.get_sect_by_id(int(fresh.sect_id))
            if not sect:
                await self.db.conn.rollback()
                return False, "❌ 宗门信息异常，无法领取产业分红。"
            sect_id = int(fresh.sect_id)
            daily_key = self._daily_key(uid, day)
            if await self._get_raw(daily_key):
                await self.db.conn.rollback()
                return False, "❌ 今日已领取过宗门产业分红，明日再来。"

            raw = await self._get_raw(self._data_key(sect_id))
            levels = self._parse_levels(raw)
            if not any(levels.values()):
                await self.db.conn.rollback()
                return False, "❌ 本宗尚未开辟任何产业，请先 /宗门产业 投资 <产业名> <灵石>。"

            gold_gain = self._mine_gold(int(levels.get("灵矿场", 0)))
            exp_gain = self._herb_exp(int(levels.get("灵药园", 0)))
            item_gains = self._shop_items(int(levels.get("百宝坊", 0)))
            contrib_gain = 5 + sum(levels.values())
            alliance_building = await self._alliance_building_in_tx(sect_id)
            if alliance_building > 0:
                bonus = 1 + 0.05 * alliance_building
                gold_gain = int(gold_gain * bonus)
                exp_gain = int(exp_gain * bonus)

            await self._put_raw(daily_key, "1", now)
            if gold_gain or exp_gain or contrib_gain:
                await self.db.conn.execute(
                    "UPDATE players SET gold = gold + ?, experience = experience + ?, "
                    "sect_contribution = sect_contribution + ? WHERE user_id = ?",
                    (gold_gain, exp_gain, contrib_gain, uid),
                )
            update_kwargs = {}
            if item_gains:
                items = fresh.get_storage_ring_items()
                if not isinstance(items, dict):
                    items = {}
                for item_name, count in item_gains.items():
                    items[item_name] = int(items.get(item_name, 0) or 0) + count
                fresh.set_storage_ring_items(items)
                update_kwargs["storage_ring_items"] = fresh.storage_ring_items
            if update_kwargs:
                await self.db.update_player_fields(uid, commit=False, **update_kwargs)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门产业] 领取分红异常: {e}")
            return False, "❌ 领取产业分红失败，请稍后再试。"

        latest = await self.db.get_player_by_id(uid)
        if latest:
            player.gold = latest.gold
            player.experience = latest.experience
            player.sect_contribution = latest.sect_contribution
            player.set_storage_ring_items(latest.get_storage_ring_items())
        else:
            player.gold = int(fresh.gold or 0) + gold_gain
            player.experience = int(fresh.experience or 0) + exp_gain
            player.sect_contribution = int(fresh.sect_contribution or 0) + contrib_gain
            if item_gains:
                try:
                    player.set_storage_ring_items(fresh.get_storage_ring_items())
                except Exception:
                    pass
        lines = [
            f"🏭【宗门产业】{sect.sect_name} 分红已领取！",
            "━━━━━━━━━━━━━━━",
            f"💰 灵石：+{gold_gain:,}",
            f"📈 修为：+{exp_gain:,}",
        ]
        if item_gains:
            lines.append("📦 材料：" + "、".join(f"{k}x{v}" for k, v in item_gains.items()) + "（已存入储物戒）")
        lines.append(f"🏛️ 宗门贡献：+{contrib_gain}")
        if alliance_building > 0:
            lines.append(
                f"🏯 联盟聚灵阵 Lv.{alliance_building} 加持：产业灵石/修为 +{alliance_building * 5}%"
            )
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 每日可领取 1 次，投资产业可提升明日分红")
        return True, "\n".join(lines)
