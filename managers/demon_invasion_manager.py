# managers/demon_invasion_manager.py
import json
import random
import time
from typing import Tuple
from ..data import DataBase
from ..models import Player

__all__ = ["DemonInvasionManager"]

class DemonInvasionManager:
    """天魔入侵管理器"""
    
    def __init__(self, db: DataBase):
        self.db = db

    async def start_invasion(self, duration_hours: int = 24) -> Tuple[bool, str]:
        """开启天魔入侵（事务内检查状态并原子写入活动键，防并发重复开启）"""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            is_active = await self.db.ext.get_system_config("demon_invasion_active")
            if is_active == "1":
                await self.db.conn.rollback()
                return False, "❌ 当前已有天魔入侵正在进行中。"

            players = await self.db.get_all_players()
            if len(players) < 10:
                await self.db.conn.rollback()
                return False, f"❌ 开启失败！当前全服修仙者仅有 {len(players)} 人。\n(天魔入侵至少需要 10 名修士参与才能开启)"

            demon_count = 1 if len(players) < 16 else 2
            demons = random.sample(players, demon_count)
            demon_ids = [p.user_id for p in demons]
            now = int(time.time())
            end_time = now + duration_hours * 3600
            for key, value in (
                ("demon_invasion_active", "1"),
                ("demon_invasion_end_time", str(end_time)),
                ("demon_invasion_list", json.dumps(demon_ids)),
            ):
                await self.db.conn.execute(
                    "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, value, now),
                )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, f"天魔已降临！{demon_count}名修士被附体。活动时长：{duration_hours}小时。"

    async def end_invasion(self) -> Tuple[bool, str]:
        """结束天魔入侵（结算）"""
        # v3.56.0 修复：抢占结算权、清空名单与全服发奖放进同一事务
        # （原实现 CAS 抢占先提交、发奖后提交：发奖失败则活动已结束且天魔名单已清，
        #  全服奖励永久丢失）
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            cur = await self.db.conn.execute(
                "UPDATE system_config SET value = '0', updated_at = ? "
                "WHERE key = 'demon_invasion_active' AND value = '1'",
                (int(time.time()),)
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 当前没有正在进行的活动。"

            demon_list_str = await self.db.ext.get_system_config("demon_invasion_list")
            try:
                raw_demon_ids = json.loads(demon_list_str) if demon_list_str else []
                if not isinstance(raw_demon_ids, list):
                    raw_demon_ids = []
            except (json.JSONDecodeError, TypeError):
                raw_demon_ids = []
            await self.db.ext.set_system_config("demon_invasion_list", "[]", commit=False)

            demon_ids = []
            for uid in raw_demon_ids:
                if not uid:
                    continue
                if await self.db.get_player_by_id(uid):
                    demon_ids.append(uid)

            if demon_ids:
                # v3.25.5：批量原子发放（原逐玩家整行回写，并发下会覆盖且性能差）
                placeholders = ",".join("?" for _ in demon_ids)
                await self.db.conn.execute(
                    f"UPDATE players SET gold = gold + 50000 WHERE user_id IN ({placeholders})",
                    tuple(demon_ids)
                )
                await self.db.conn.execute(
                    f"UPDATE players SET gold = gold + 5000 WHERE user_id NOT IN ({placeholders})",
                    tuple(demon_ids)
                )
            elif raw_demon_ids:
                await self.db.conn.execute("UPDATE players SET gold = gold + 5000")
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        if not raw_demon_ids:
            return True, "天魔入侵已结束。"
        if not demon_ids:
            return True, "🌑 天魔入侵结束！天魔已不在，全服正道修士获得 5000 灵石安慰奖。"
        return True, f"🌑 天魔入侵结束！天魔潜伏成功（共 {len(demon_ids)} 人），每人获得丰厚奖励。\n全服正道修士获得 5000 灵石安慰奖。"

    async def _sync_caller(self, player: Player) -> None:
        """把事务内实际落库的余额/气血/储物戒同步回调用方快照"""
        fresh = await self.db.get_player_by_id(player.user_id)
        if not fresh:
            return
        for field in ("gold", "hp", "experience", "storage_ring_items"):
            if hasattr(fresh, field):
                setattr(player, field, getattr(fresh, field))

    async def catch_demon(self, player: Player, target_id: str, storage_ring_mgr) -> Tuple[bool, str]:
        """查验并捉拿天魔"""
        # v3.25.5 修复（漏洞）：允许查验自己 → 天魔 @ 自己即可消耗一面照妖镜白拿 3 万灵石
        if player.user_id == target_id:
            return False, "❌ 不能查验自己。"

        # v3.56.0 修复：照妖镜扣除、名单 CAS 摘除、发奖、天魔扣修为、活动收尾放进同一事务
        # （原实现每一步独立提交：扣镜后并发冲突/异常会白丢照妖镜；摘除名单与发奖分离，
        #  中间失败则天魔消失但无人获奖）
        await self.db.ext.ensure_system_config_table()
        ext_ok = False
        item_taken = False
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 未找到你的修仙档案。"
            is_active = await self.db.ext.get_system_config("demon_invasion_active")
            if is_active != "1":
                await self.db.conn.rollback()
                return False, "❌ 当前没有进行天魔入侵。"

            if not storage_ring_mgr.has_item(fresh, "照妖镜", 1):
                await self.db.conn.rollback()
                return False, "❌ 你没有【照妖镜】，无法查验。"

            try:
                ok_ret, _ret_msg = await storage_ring_mgr.retrieve_item(
                    fresh, "照妖镜", 1, external_transaction=True
                )
                ext_ok = True
            except TypeError:
                ok_ret, _ret_msg = await storage_ring_mgr.retrieve_item(fresh, "照妖镜", 1)
            if not ok_ret:
                await self.db.conn.rollback()
                return False, "❌ 你没有【照妖镜】，无法查验。"
            item_taken = True
            if ext_ok:
                await self.db.update_player_fields(
                    fresh.user_id, storage_ring_items=fresh.storage_ring_items, commit=False
                )

            demon_list_str = await self.db.ext.get_system_config("demon_invasion_list")
            try:
                demon_ids = json.loads(demon_list_str) if demon_list_str else []
                if not isinstance(demon_ids, list):
                    demon_ids = []
            except (json.JSONDecodeError, TypeError):
                demon_ids = []

            if target_id not in demon_ids:
                # 抓错了，被反噬（v3.25.5：原子扣血，不再整行覆写玩家快照）
                await self.db.conn.execute(
                    "UPDATE players SET hp = MAX(1, hp / 2) WHERE user_id = ?",
                    (fresh.user_id,)
                )
                await self.db.conn.commit()
                item_taken = False  # 已提交，不再回退
                await self._sync_caller(player)
                return False, "💥 查验失败！对方是清清白白的正道修士。你遭到天道反噬，气血减半，照妖镜碎裂。"

            # CAS 从天魔名单原子摘除（基于事务内读到的原始文本）
            new_ids = [d for d in demon_ids if d != target_id]
            cur = await self.db.conn.execute(
                "UPDATE system_config SET value = ?, updated_at = ? "
                "WHERE key = 'demon_invasion_list' AND value = ?",
                (json.dumps(new_ids), int(time.time()), demon_list_str)
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                if item_taken and not ext_ok:
                    try:
                        await storage_ring_mgr.store_item(player, "照妖镜", 1, silent=True)
                    except Exception:
                        pass
                return False, "⚠️ 天机紊乱，查验失败，请稍后再试。"

            # 给抓妖人发奖（事务内挂账）
            await self.db.add_player_gold(fresh.user_id, 30000, commit=False)

            # 给被捉的天魔惩罚（扣修为）
            target_p = await self.db.get_player_by_id(target_id)
            if target_p:
                await self.db.conn.execute(
                    "UPDATE players SET experience = CAST(experience * 0.8 AS INTEGER) WHERE user_id = ?",
                    (target_id,)
                )

            if not new_ids:
                await self.db.ext.set_system_config("demon_invasion_active", "0", commit=False)
                await self.db.ext.set_system_config("demon_invasion_list", "[]", commit=False)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            if item_taken and not ext_ok:
                try:
                    await storage_ring_mgr.store_item(player, "照妖镜", 1, silent=True)
                except Exception:
                    pass
            raise

        await self._sync_caller(player)
        if not new_ids:
            return True, "🎉 天地震动！你一语道破天机，【最后一名天魔】被你成功揪出！天魔入侵彻底结束！你获得了 30,000 灵石奖励。"

        return True, "🔔 降妖除魔！你成功查验出对方是【天魔】！对方修为受损，你获得了 30,000 灵石奖励。但似乎还有天魔潜伏..."