# managers/merit_manager.py
"""功德善堂（v3.26.0 新玩法）：功德/业力的消费闭环

背景：/行善 积功德、劫镖偷窃积业力，但功德此前只有"突破加成/奇遇概率"的被动收益，
没有消费出口。善堂让功德成为软货币（消耗功德会降低突破加成——善行取舍，天道自衡）。

- /功德善堂 查看面板与货架
- /功德兑换 <编号> 原子扣功德兑换
  1 引雷符x1（3功德）  2 空间石x1（5功德）  3 天道庇佑24h（2功德）  4 称号【济世善人】（10功德）
"""

import time
from typing import Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["MeritManager"]


class MeritManager:
    """功德善堂：以功德兑换珍宝，善行终有回响"""

    # 编号 -> (名称, 所需功德, 类型, 附加数据)
    SHOP = {
        1: {"name": "引雷符 x1", "cost": 3, "type": "item", "item": "引雷符", "count": 1},
        2: {"name": "空间石 x1", "cost": 5, "type": "item", "item": "空间石", "count": 1},
        3: {"name": "天道庇佑 24时（闭关收益+10%）", "cost": 2, "type": "bless"},
        4: {"name": "称号【济世善人】", "cost": 10, "type": "title", "title": "济世善人", "require": 10},
    }

    def __init__(self, db: DataBase, storage_ring_mgr=None):
        self.db = db
        self.storage_ring_mgr = storage_ring_mgr

    async def get_panel(self, player: Player) -> str:
        karma = int(getattr(player, "karma", 0) or 0)
        bless_until = 0
        try:
            raw = await self.db.ext.get_system_config(f"tide_bless_{player.user_id}")
            bless_until = int(raw) if raw and raw.isdigit() else 0
        except Exception:
            pass
        bless_sec = max(0, bless_until - int(time.time()))
        if bless_sec > 0:
            bless_h, bless_m = bless_sec // 3600, (bless_sec % 3600) // 60
            bless_text = f"剩余 {bless_h} 小时 {bless_m} 分"
        else:
            bless_text = "未生效"

        lines = [
            "🪷【功德善堂】",
            "━━━━━━━━━━━━━━━",
            f"☯ 你的功德：{karma:+d}" + ("（业力缠身，多行善可消解）" if karma < 0 else ""),
            f"🌟 天道庇佑：{bless_text}",
            "━━━━━━━━━━━━━━━",
            "【货架】（消耗功德，功德降低会影响突破加成）",
        ]
        for idx, g in self.SHOP.items():
            note = f"（需当前功德≥{g['require']}）" if g.get("require") else ""
            lines.append(f"  [{idx}] {g['name']} —— {g['cost']} 功德{note}")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 /功德兑换 <编号> · /行善 每日积德（+1功德）")
        lines.append("💡 天道庇佑与魔潮抵御奖励同源，可续时叠加")
        return "\n".join(lines)

    async def redeem(self, player: Player, item_id: int) -> Tuple[bool, str]:
        """功德兑换（事务内重读最新功德，扣功德与发奖/入库同事务）"""
        goods = self.SHOP.get(item_id)
        if not goods:
            ids = " / ".join(str(k) for k in self.SHOP)
            return False, f"❌ 无效的兑换编号。可选：{ids}"

        uid = player.user_id
        cost = goods["cost"]
        tmsg = ""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 未找到你的修仙档案，无法兑换。"
            karma = int(getattr(fresh, "karma", 0) or 0)
            if goods.get("require") and karma < goods["require"]:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 兑换【{goods['name']}】需当前功德 ≥ {goods['require']}（你 {karma}）。\n"
                    f"💡 /行善 积德后再来。"
                )

            # 称号类在事务内重读图鉴判重，避免并发/旧快照重复兑换
            if goods["type"] == "title":
                try:
                    import json as _json
                    owned = _json.loads(fresh.permanent_bonus or "{}").get("titles", {}) \
                        if fresh.permanent_bonus else {}
                except Exception:
                    owned = {}
                if isinstance(owned, dict) and goods.get("title") in owned:
                    await self.db.conn.rollback()
                    return False, "❌ 你已拥有该称号，无需重复兑换。"

            # 原子扣功德（不可透支为负——善堂只收善功）
            cursor = await self.db.conn.execute(
                "UPDATE players SET karma = karma - ? WHERE user_id = ? AND karma >= ?",
                (cost, uid, cost)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 功德不足！需要 {cost}，你当前 {karma}。\n"
                    f"💡 /行善 每日积德（+1功德）。"
                )

            if goods["type"] == "item":
                if not self.storage_ring_mgr:
                    await self.db.conn.rollback()
                    return False, "❌ 储物戒系统未加载，兑换取消。"
                ok, msg = await self.storage_ring_mgr.store_item(
                    fresh, goods["item"], goods["count"], silent=True, external_transaction=True
                )
                if not ok:
                    await self.db.conn.rollback()
                    return False, f"❌ 兑换失败：储物戒已满（{msg}）\n💰 功德已退还。"
                await self.db.update_player_fields(
                    uid, storage_ring_items=fresh.storage_ring_items, commit=False
                )
            elif goods["type"] == "bless":
                now = int(time.time())
                base = now
                try:
                    raw = await self.db.ext.get_system_config(f"tide_bless_{uid}")
                    old = int(raw) if raw and raw.isdigit() else 0
                    base = max(now, old)  # 未过期的庇佑顺延（可叠加续时）
                except Exception:
                    pass
                await self.db.ext.set_system_config(
                    f"tide_bless_{uid}", str(base + 86400), commit=False
                )
            elif goods["type"] == "title":
                from .title_hooks import TitleHooks
                tmsg = await TitleHooks(self.db).grant_manual(fresh, goods["title"])
                if not tmsg:
                    await self.db.conn.rollback()
                    return False, "❌ 你已拥有该称号，功德已退还。"
            else:
                await self.db.conn.rollback()
                return False, "❌ 未知兑换类型。"

            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[功德善堂] 兑换异常: {e}")
            return False, "❌ 兑换异常，功德已退还。"

        fresh_after = await self.db.get_player_by_id(uid)
        if fresh_after:
            player.karma = int(getattr(fresh_after, "karma", 0) or 0)
            player.permanent_bonus = fresh_after.permanent_bonus
            try:
                player.set_storage_ring_items(fresh_after.get_storage_ring_items())
            except Exception:
                pass
        remaining = int(getattr(player, "karma", 0) or 0)
        if goods["type"] == "item":
            return True, (
                f"🪷 兑换成功！【{goods['item']}】x{goods['count']} 已存入储物戒\n"
                f"☯ 消耗功德 {cost}（剩余 {remaining}）"
            )
        if goods["type"] == "bless":
            return True, (
                f"🌟 天道庇佑降临！24 小时内闭关收益 +10%\n"
                f"☯ 消耗功德 {cost}（剩余 {remaining}）\n"
                f"💡 若已有庇佑，将顺延 24 小时"
            )
        return True, f"🪷 {tmsg.strip()}\n☯ 消耗功德 {cost}（剩余 {remaining}）"
