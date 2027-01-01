# managers/robbery_manager.py
import time
import random
from typing import Tuple, TYPE_CHECKING
from ..data import DataBase
from ..models import Player

__all__ = ["RobberyManager"]

if TYPE_CHECKING:
    from ..core import StorageRingManager

class RobberyManager:
    def __init__(self, db: DataBase, storage_ring_mgr: "StorageRingManager"):
        self.db = db
        self.storage_ring_mgr = storage_ring_mgr

    async def use_shield(self, player: Player) -> Tuple[bool, str]:
        """使用护府令（单事务校验/扣令/写护盾，防过期快照与扣令失败）"""
        now = int(time.time())
        caller = player
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(caller.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            if fresh.shield_expire_time > now:
                remain_h = (fresh.shield_expire_time - now) // 3600
                await self.db.conn.rollback()
                return False, f"❌ 你的护府大阵已经开启，剩余 {remain_h} 小时。"

            if not self.storage_ring_mgr.has_item(fresh, "护府令", 1):
                await self.db.conn.rollback()
                return False, "❌ 你的储物戒里没有【护府令】，请前往百宝阁购买。"

            try:
                success, _ = await self.storage_ring_mgr.retrieve_item(
                    fresh, "护府令", 1, external_transaction=True
                )
            except TypeError:
                success, _ = await self.storage_ring_mgr.retrieve_item(fresh, "护府令", 1)
            if not success:
                await self.db.conn.rollback()
                return False, "❌ 消耗护府令失败。"

            # 阵法师专精：护府大阵持续时间延长至36小时
            duration = 86400
            duration_note = ""
            if getattr(fresh, "life_skill", "") == "阵法师":
                duration = 86400 + 43200
                duration_note = "\n⚒️ 阵法师专精生效：大阵持续36小时"

            new_expire = now + duration
            await self.db.update_player_fields(
                fresh.user_id,
                shield_expire_time=new_expire,
                storage_ring_items=fresh.storage_ring_items,
                commit=False,
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        caller.shield_expire_time = new_expire
        try:
            caller.set_storage_ring_items(fresh.get_storage_ring_items())
        except Exception:
            pass

        title_msg = ""
        try:
            from .title_hooks import TitleHooks
            title_msg = await TitleHooks(self.db).bump(caller, "shield_count")
        except Exception:
            pass
        return True, (
            "🛡️ 护府大阵已开启！\n"
            "━━━━━━━━━━━━━━━\n"
            f"在接下来的 {duration // 3600} 小时内，你将免疫所有玩家的潜入偷窃。\n"
            "⚠️ 代价：你的洞天福地与灵田产出将降低 20%。"
            f"{duration_note}{title_msg}"
        )

    async def _consume_item_in_tx(self, attacker: Player, item_name: str, count: int = 1) -> bool:
        """事务内扣除储物戒物品并校验返回值（兼容测试用简化储物戒桩）
        v3.92.0：只写 DB，不修改调用方对象；事务提交成功后再由调用方同步。"""
        fresh = await self.db.get_player_by_id(attacker.user_id)
        if not fresh:
            return False
        try:
            ok, _ = await self.storage_ring_mgr.retrieve_item(
                fresh, item_name, count, external_transaction=True
            )
        except TypeError:
            ok, _ = await self.storage_ring_mgr.retrieve_item(fresh, item_name, count)
        if not ok:
            return False
        await self.db.update_player_fields(
            fresh.user_id, storage_ring_items=fresh.storage_ring_items, commit=False
        )
        return True

    async def _sync_attacker(self, attacker: Player):
        """提交成功后把最新余额/功德/储物戒同步回调用方对象"""
        fresh = await self.db.get_player_by_id(attacker.user_id)
        if not fresh:
            return
        attacker.gold = fresh.gold
        attacker.karma = fresh.karma
        try:
            attacker.set_storage_ring_items(fresh.get_storage_ring_items())
        except Exception:
            pass

    async def rob_player(self, attacker: Player, target_id: str) -> Tuple[bool, str, bool]:
        """发起掠夺"""
        now = int(time.time())

        if attacker.user_id == target_id:
            return False, "❌ 不能偷自己。", False

        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            # v3.92.0：事务内重读双方最新数据（护盾/境界/道具），防并发护盾与过期快照绕过
            fresh_attacker = await self.db.get_player_by_id(attacker.user_id)
            if not fresh_attacker:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。", False
            target = await self.db.get_player_by_id(target_id)
            if not target:
                await self.db.conn.rollback()
                return False, "❌ 对方不存在或未踏入修仙之路。", False

            # 检查防守方最新护盾
            if target.shield_expire_time > now:
                remain_h = (target.shield_expire_time - now) // 3600
                await self.db.conn.rollback()
                return False, f"❌ 对方开启了护府大阵，你被阵法反噬弹飞了！（剩余 {remain_h} 小时）", False

            # 检查进攻方最新道具（事务内还会再次校验实际扣除结果）
            if not self.storage_ring_mgr.has_item(fresh_attacker, "迷神香", 1):
                await self.db.conn.rollback()
                return False, "❌ 潜入失败：你的储物戒里没有【迷神香】。", False

            # 成功率判定：受双方最新境界差影响
            success_rate = 0.6
            if target.level_index > fresh_attacker.level_index:
                success_rate -= (target.level_index - fresh_attacker.level_index) * 0.05
            success_rate = max(0.1, min(0.9, success_rate))

            # 事务内重读目标洞天，确保并发偷窃基于同一最新时间戳结算
            async with self.db.conn.execute(
                "SELECT gold_per_hour, last_collect_time FROM blessed_lands WHERE user_id = ?",
                (target_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await self.db.conn.rollback()
                return False, "❌ 对方穷得连洞天都没有，你白跑了一趟。", False

            gold_per_hour = max(0, int(row[0] or 0))
            last_collect = int(row[1] or 0)
            hours_passed = max(0.0, (now - last_collect) / 3600.0)
            # 与洞天收取口径一致：最多按 24 小时可收产出计算
            effective_hours = float(min(24, int(hours_passed)))
            pending_gold = int(effective_hours * gold_per_hour)

            if pending_gold < 100:
                await self.db.conn.rollback()
                return False, "❌ 对方洞府穷得叮当响，没有任何油水可捞。", False

            # 迷神香确认有油水后才扣除；扣除失败（并发耗尽）立即中止
            if not await self._consume_item_in_tx(attacker, "迷神香", 1):
                await self.db.conn.rollback()
                return False, "❌ 消耗【迷神香】失败：储物戒中数量不足。", False

            if random.random() < success_rate:
                rob_amount = int(pending_gold * 0.15)
                if rob_amount <= 0:
                    await self.db.conn.rollback()
                    return False, "❌ 对方洞府穷得叮当响，没有任何油水可捞。", False

                # 只扣掉被偷走的那部分产出：以当前时间戳为基准回拨剩余可收时长，
                # 这样即使目标挂机远超 24 小时，其可收产出也会真实减少 rob_amount，
                # 不会出现“偷完仍能收满 24 小时”的零损失刷取。
                stolen_hours = rob_amount / gold_per_hour if gold_per_hour > 0 else 0.0
                remaining_hours = max(0.0, effective_hours - stolen_hours)
                new_collect_time = int(now - remaining_hours * 3600)
                upd = await self.db.conn.execute(
                    "UPDATE blessed_lands SET last_collect_time = ? "
                    "WHERE user_id = ? AND last_collect_time = ?",
                    (new_collect_time, target_id, last_collect),
                )
                if upd.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, "❌ 对方洞天刚刚发生变化，请稍后再试。", False

                await self.db.conn.execute(
                    "UPDATE players SET gold = gold + ?, karma = karma - 1 WHERE user_id = ?",
                    (rob_amount, attacker.user_id),
                )
                await self.db.conn.commit()
                await self._sync_attacker(attacker)
                try:
                    from .weekly_report_manager import WeeklyReportManager
                    await WeeklyReportManager(self.db).record_rob(attacker.user_id)
                except Exception:
                    pass
                return True, (
                    f"🦹 潜入成功！你从【{target.user_name or target_id[:6]}】的洞天里"
                    f"偷走了 {rob_amount:,} 灵石！"
                ), False
            else:
                # 偷窃失败（挂树上）：迷神香照常消耗并提交
                await self.db.conn.commit()
                await self._sync_attacker(attacker)
                try:
                    from .weekly_report_manager import WeeklyReportManager
                    await WeeklyReportManager(self.db).record_rob(attacker.user_id)
                except Exception:
                    pass
                return True, "⚠️ 潜入失败！", True
        except Exception:
            await self.db.conn.rollback()
            raise
