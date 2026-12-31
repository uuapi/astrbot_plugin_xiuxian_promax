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
        player.gold = max(0, int(getattr(player, "gold", 0) or 0) - cost)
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
        """符箓师专属：每日免费绘制一张引雷符"""
        if self.get_skill(player) != "符箓师":
            return False, "❌ 只有【符箓师】才能制符。发送 /选择生活职业 符箓师 转职。"

        today = time.strftime("%Y-%m-%d")
        key = f"talisman_{player.user_id}"
        last_day = await self.db.ext.get_system_config(key)
        if last_day == today:
            return False, "❌ 你今日已经绘制过符箓了，明日再来。"

        if not self.storage_ring_mgr:
            return False, "❌ 系统异常：储物戒管理器未加载。"

        # v3.56.0 修复：先用 CAS 抢占今日名额，再入库；入库失败则回滚日期标记
        # （原实现先入库后写日期，并发 /制符 可多领、写标记失败可无限重复领）
        expect_old = last_day if last_day else None
        if not await self.db.ext.syscfg_cas(key, today, expect_old):
            return False, "❌ 你今日已经绘制过符箓了，明日再来。"

        success, msg = await self.storage_ring_mgr.store_item(player, "引雷符", 1, silent=True)
        if not success:
            # 回滚今日名额标记（仅当标记仍是本次写入的 today）
            try:
                await self.db.ext.syscfg_cas(key, last_day or "", today)
            except Exception:
                pass
            return False, f"❌ 绘制成功但存入储物戒失败：{msg}"
        return True, (
            "🖌️ 符箓绘制成功！\n"
            "━━━━━━━━━━━━━━━\n"
            "你以朱砂灵墨勾画雷纹，一笔成符——\n"
            "获得【引雷符】x1（已存入储物戒）\n"
            "💡 高阶炼丹的丹劫保命神器"
        )
