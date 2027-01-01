# managers/life_skill_manager.py
"""生活职业系统 - 炼器师/符箓师/阵法师专精"""
import time
from typing import Tuple

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["LifeSkillManager", "LIFE_SKILLS"]


LIFE_SKILLS = {
    "炼器师": {
        "desc": "强化装备的灵石消耗减半",
        "perk_hint": "发送 /强化 时自动生效",
    },
    "符箓师": {
        "desc": "每日可免费绘制一张【引雷符】",
        "perk_hint": "发送 /制符 获取（每日一次）",
    },
    "阵法师": {
        "desc": "护府大阵持续时间 24小时 → 36小时",
        "perk_hint": "发送 /开启护府 时自动生效",
    },
}

CHANGE_COST = 10000  # 改换职业费用


class LifeSkillManager:
    """生活职业管理器"""

    def __init__(self, db: DataBase, storage_ring_mgr=None):
        self.db = db
        self.storage_ring_mgr = storage_ring_mgr

    def get_skill(self, player: Player) -> str:
        return getattr(player, "life_skill", "") or ""

    async def choose_skill(self, player: Player, skill_name: str) -> Tuple[bool, str]:
        """选择/改换生活职业"""
        if skill_name not in LIFE_SKILLS:
            listing = "\n".join(f"  · {n}：{c['desc']}" for n, c in LIFE_SKILLS.items())
            current = self.get_skill(player) or "无"
            return False, (
                "⚒️ 生活职业\n"
                "━━━━━━━━━━━━━━━\n"
                f"当前职业：{current}\n"
                f"{listing}\n"
                "━━━━━━━━━━━━━━━\n"
                "💡 用法：/选择生活职业 <名称>\n"
                f"改换职业需消耗 {CHANGE_COST:,} 灵石"
            )

        # v3.57.2：事务内重读 + 条件扣款 + 写职业，防并发改换双扣
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 未找到你的修仙档案。"
            current = self.get_skill(fresh)
            if current == skill_name:
                await self.db.conn.rollback()
                return False, f"❌ 你已经是【{skill_name}】了。"
            cost = 0 if not current else CHANGE_COST
            if cost and fresh.gold < cost:
                await self.db.conn.rollback()
                return False, f"❌ 改换职业需要 {cost:,} 灵石。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ?, life_skill = ? WHERE user_id = ? AND gold >= ?",
                (cost, skill_name, player.user_id, cost)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 改换职业需要 {cost:,} 灵石。"
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        fresh_after = await self.db.get_player_by_id(player.user_id)
        if fresh_after:
            player.gold = fresh_after.gold
            player.life_skill = fresh_after.life_skill
        else:
            player.gold = max(0, int(fresh.gold or 0) - cost)
            player.life_skill = skill_name

        info = LIFE_SKILLS[skill_name]
        return True, (
            f"⚒️ 生活职业设定成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"你已成为一名【{skill_name}】\n"
            f"专精效果：{info['desc']}\n"
            f"{info['perk_hint']}"
            + (f"\n花费：{cost:,} 灵石" if cost else "")
        )

    async def daily_talisman(self, player: Player) -> Tuple[bool, str]:
        """符箓师专属：每日免费绘制一张引雷符（事务内校验职业/日限并入库）"""
        if not self.storage_ring_mgr:
            return False, "❌ 系统异常：储物戒管理器未加载。"
        today = time.strftime("%Y-%m-%d")
        key = f"talisman_{player.user_id}"
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 未找到你的修仙档案。"
            if self.get_skill(fresh) != "符箓师":
                await self.db.conn.rollback()
                return False, "❌ 只有【符箓师】才能制符。发送 /选择生活职业 符箓师 转职。"
            async with self.db.conn.execute(
                "SELECT value FROM system_config WHERE key = ?", (key,)
            ) as cur:
                row = await cur.fetchone()
            last_day = row[0] if row else None
            if last_day == today:
                await self.db.conn.rollback()
                return False, "❌ 你今日已经绘制过符箓了，明日再来。"
            try:
                success, msg = await self.storage_ring_mgr.store_item(
                    fresh, "引雷符", 1, silent=True, external_transaction=True
                )
            except TypeError:
                success, msg = await self.storage_ring_mgr.store_item(fresh, "引雷符", 1, silent=True)
            if not success:
                await self.db.conn.rollback()
                return False, f"❌ 绘制成功但存入储物戒失败：{msg}"
            await self.db.update_player_fields(
                fresh.user_id,
                storage_ring_items=fresh.storage_ring_items,
                commit=False,
            )
            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, today, int(time.time())),
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        player.life_skill = fresh.life_skill
        try:
            player.set_storage_ring_items(fresh.get_storage_ring_items())
        except Exception:
            pass
        return True, (
            "🖌️ 符箓绘制成功！\n"
            "━━━━━━━━━━━━━━━\n"
            "你以朱砂灵墨勾画雷纹，一笔成符——\n"
            "获得【引雷符】x1（已存入储物戒）\n"
            "💡 高阶炼丹的丹劫保命神器"
        )
