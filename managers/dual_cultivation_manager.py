# managers/dual_cultivation_manager.py
"""双修系统管理器"""
import time
from typing import Tuple, Optional, Dict
from ..data import DataBase
from ..models import Player
from ..models_extended import UserStatus

__all__ = ["DualCultivationManager"]

# 双修配置
DUAL_CULT_COOLDOWN = 3600  # 1小时冷却
DUAL_CULT_EXP_BONUS = 0.1  # 10%修为互增
DUAL_CULT_REQUEST_EXPIRE = 300  # 请求过期时间（5分钟）
DUAL_CULT_MAX_EXP_RATIO = 3.0  # 双修双方修为差距最大3倍


class DualCultivationManager:
    """双修管理器"""
    
    def __init__(self, db: DataBase):
        self.db = db
    
    async def _create_request(self, from_id: str, from_name: str, target_id: str) -> int:
        """创建双修请求（持久化到数据库）
        v3.93.0：清理目标旧请求与写入新请求合并单事务，并发请求只保留一条。"""
        now = int(time.time())
        expires_at = now + DUAL_CULT_REQUEST_EXPIRE

        await self.db.begin_immediate()
        try:
            await self.db.conn.execute(
                "DELETE FROM dual_cultivation_requests WHERE target_id = ?",
                (target_id,)
            )
            cursor = await self.db.conn.execute(
                """
                INSERT INTO dual_cultivation_requests (from_id, from_name, target_id, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (from_id, from_name, target_id, now, expires_at)
            )
            request_id = cursor.lastrowid or 0
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return request_id
    
    async def _get_pending_request(self, target_id: str) -> Optional[Dict]:
        """获取待处理的双修请求"""
        now = int(time.time())
        
        # 清理过期请求
        await self.db.conn.execute(
            "DELETE FROM dual_cultivation_requests WHERE expires_at < ?",
            (now,)
        )
        await self.db.conn.commit()
        
        async with self.db.conn.execute(
            """
            SELECT id, from_id, from_name, target_id, created_at, expires_at
            FROM dual_cultivation_requests
            WHERE target_id = ? AND expires_at > ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (target_id, now)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return {
                    "id": row[0],
                    "from_id": row[1],
                    "from_name": row[2],
                    "target_id": row[3],
                    "created_at": row[4],
                    "expires_at": row[5]
                }
            return None
    
    async def _delete_request(self, request_id: int):
        """删除双修请求"""
        await self.db.conn.execute(
            "DELETE FROM dual_cultivation_requests WHERE id = ?",
            (request_id,)
        )
        await self.db.conn.commit()
    
    async def send_request(self, initiator: Player, target_id: str) -> Tuple[bool, str]:
        """发起双修请求"""
        if initiator.user_id == target_id:
            return False, "❌ 不能与自己双修。"
        fresh_initiator = await self.db.get_player_by_id(initiator.user_id)
        if fresh_initiator is None:
            return False, "❌ 玩家数据不存在，请重新踏入仙途。"
        initiator = fresh_initiator

        # 仙灵道侣互斥：已结缘仙灵者不可与真人双修（防收益叠加）
        try:
            async with self.db.conn.execute(
                "SELECT npc_id FROM npc_partners WHERE user_id = ?", (initiator.user_id,)
            ) as cursor:
                row = await cursor.fetchone()
            if row:
                return False, f"❌ 你已与仙灵【{row[0]}】结缘，尘缘已定，不可再与真人双修。\n💡 可 /仙灵解除 后再寻人间道侣。"
        except Exception:
            pass
        
        # 检查发起者状态（状态互斥）
        user_cd = await self.db.ext.get_user_cd(initiator.user_id)
        if user_cd and user_cd.type != UserStatus.IDLE:
            current_status = UserStatus.get_name(user_cd.type)
            return False, f"❌ 你当前正{current_status}，无法发起双修！"
        
        # 检查目标是否存在
        target = await self.db.get_player_by_id(target_id)
        if not target:
            return False, "❌ 对方还未踏入修仙之路。"
        
        # 检查修为差距
        exp_ratio = max(initiator.experience, target.experience) / max(min(initiator.experience, target.experience), 1)
        if exp_ratio > DUAL_CULT_MAX_EXP_RATIO:
            return False, f"❌ 双方修为差距过大（最大{DUAL_CULT_MAX_EXP_RATIO}倍），无法双修。"
        
        # 检查目标状态
        target_cd = await self.db.ext.get_user_cd(target_id)
        if target_cd and target_cd.type != UserStatus.IDLE:
            return False, "❌ 对方正忙，无法接受双修请求。"
        
        # 检查发起者冷却
        last_dual = await self._get_last_dual_time(initiator.user_id)
        now = int(time.time())
        if last_dual and (now - last_dual) < DUAL_CULT_COOLDOWN:
            remaining = DUAL_CULT_COOLDOWN - (now - last_dual)
            return False, f"❌ 双修冷却中，还需 {remaining // 60} 分钟。"

        # 检查目标冷却
        target_last_dual = await self._get_last_dual_time(target_id)
        if target_last_dual and (now - target_last_dual) < DUAL_CULT_COOLDOWN:
            remaining = DUAL_CULT_COOLDOWN - (now - target_last_dual)
            return False, f"❌ 对方正在双修冷却，还需 {remaining // 60} 分钟。"
        
        # 发起请求（持久化到数据库）
        await self._create_request(
            initiator.user_id,
            initiator.user_name or initiator.user_id[:8],
            target_id
        )
        
        return True, (
            f"💕 已向【{target.user_name or target_id[:8]}】发起双修请求！\n"
            f"对方使用 /接受双修 或 /拒绝双修 响应。\n"
            f"请求将在5分钟后过期。"
        )
    
    async def accept_request(self, acceptor: Player) -> Tuple[bool, str]:
        """接受双修请求（单事务校验请求/状态/冷却并原子占位、发奖、删请求）"""
        now = int(time.time())
        request = await self._get_pending_request(acceptor.user_id)
        if not request:
            return False, "❌ 没有待处理的双修请求。"

        await self.db.begin_immediate()
        try:
            async with self.db.conn.execute(
                "SELECT id, from_id, from_name, target_id, created_at, expires_at "
                "FROM dual_cultivation_requests WHERE id = ? AND target_id = ? AND expires_at > ?",
                (request["id"], acceptor.user_id, now),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await self.db.conn.rollback()
                return False, "❌ 没有待处理的双修请求。"
            request = {
                "id": row[0], "from_id": row[1], "from_name": row[2],
                "target_id": row[3], "created_at": row[4], "expires_at": row[5],
            }

            # 仙灵道侣互斥：双方任一结缘仙灵则请求作废
            async with self.db.conn.execute(
                "SELECT npc_id FROM npc_partners WHERE user_id = ?", (acceptor.user_id,)
            ) as cursor:
                npc_row = await cursor.fetchone()
            if npc_row:
                await self.db.conn.execute(
                    "DELETE FROM dual_cultivation_requests WHERE id = ?", (request["id"],)
                )
                await self.db.conn.commit()
                return False, f"❌ 你已与仙灵【{npc_row[0]}】结缘，双修请求已自动婉拒。"
            async with self.db.conn.execute(
                "SELECT npc_id FROM npc_partners WHERE user_id = ?", (request["from_id"],)
            ) as cursor:
                npc_row = await cursor.fetchone()
            if npc_row:
                await self.db.conn.execute(
                    "DELETE FROM dual_cultivation_requests WHERE id = ?", (request["id"],)
                )
                await self.db.conn.commit()
                return False, f"❌ 对方已与仙灵【{npc_row[0]}】结缘，双修取消。"

            initiator = await self.db.get_player_by_id(request["from_id"])
            if not initiator:
                await self.db.conn.execute(
                    "DELETE FROM dual_cultivation_requests WHERE id = ?", (request["id"],)
                )
                await self.db.conn.commit()
                return False, "❌ 请求发起者数据异常。"
            request["from_name"] = initiator.user_name or request["from_name"]
            fresh_acceptor = await self.db.get_player_by_id(acceptor.user_id)
            if not fresh_acceptor:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"

            exp_ratio = max(initiator.experience, fresh_acceptor.experience) / max(
                min(initiator.experience, fresh_acceptor.experience), 1
            )
            if exp_ratio > DUAL_CULT_MAX_EXP_RATIO:
                await self.db.conn.execute(
                    "DELETE FROM dual_cultivation_requests WHERE id = ?", (request["id"],)
                )
                await self.db.conn.commit()
                return False, "❌ 双方修为差距已超过限制，双修取消。"

            async with self.db.conn.execute(
                "SELECT last_dual_time FROM dual_cultivation WHERE user_id = ?", (acceptor.user_id,)
            ) as cursor:
                r = await cursor.fetchone()
            acceptor_last_dual = r[0] if r else None
            if acceptor_last_dual and (now - acceptor_last_dual) < DUAL_CULT_COOLDOWN:
                await self.db.conn.execute(
                    "DELETE FROM dual_cultivation_requests WHERE id = ?", (request["id"],)
                )
                await self.db.conn.commit()
                remaining = DUAL_CULT_COOLDOWN - (now - acceptor_last_dual)
                return False, f"❌ 你的双修冷却中，还需 {remaining // 60} 分钟。"

            async with self.db.conn.execute(
                "SELECT last_dual_time FROM dual_cultivation WHERE user_id = ?", (initiator.user_id,)
            ) as cursor:
                r = await cursor.fetchone()
            initiator_last_dual = r[0] if r else None
            if initiator_last_dual and (now - initiator_last_dual) < DUAL_CULT_COOLDOWN:
                await self.db.conn.execute(
                    "DELETE FROM dual_cultivation_requests WHERE id = ?", (request["id"],)
                )
                await self.db.conn.commit()
                remaining = DUAL_CULT_COOLDOWN - (now - initiator_last_dual)
                return False, f"❌ 对方仍在双修冷却，还需 {remaining // 60} 分钟。"

            # 原子占用双方冷却位（同一事务内，任一失败整体回滚）
            for uid in (acceptor.user_id, initiator.user_id):
                cur = await self.db.conn.execute(
                    "INSERT INTO dual_cultivation (user_id, last_dual_time) VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET last_dual_time = excluded.last_dual_time "
                    "WHERE dual_cultivation.last_dual_time < ?",
                    (uid, now, now - DUAL_CULT_COOLDOWN),
                )
                if cur.rowcount == 0:
                    await self.db.conn.rollback()
                    await self._delete_request(request["id"])
                    if uid == acceptor.user_id:
                        return False, "❌ 你的双修冷却中，请稍后再试。"
                    remaining = DUAL_CULT_COOLDOWN - (now - (initiator_last_dual or 0))
                    return False, f"❌ 对方仍在双修冷却，还需 {remaining // 60} 分钟。"

            init_exp_gain = int(fresh_acceptor.experience * DUAL_CULT_EXP_BONUS)
            accept_exp_gain = int(initiator.experience * DUAL_CULT_EXP_BONUS)
            await self.db.conn.execute(
                "UPDATE players SET experience = experience + ? WHERE user_id = ?",
                (init_exp_gain, initiator.user_id),
            )
            await self.db.conn.execute(
                "UPDATE players SET experience = experience + ? WHERE user_id = ?",
                (accept_exp_gain, acceptor.user_id),
            )
            await self.db.conn.execute(
                "DELETE FROM dual_cultivation_requests WHERE id = ?", (request["id"],)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        fresh_after = await self.db.get_player_by_id(acceptor.user_id)
        if fresh_after:
            acceptor.experience = fresh_after.experience

        # v3.19.0 道侣周任务：双修计数（双方各记一次，异常安全）
        try:
            from .couple_quest_manager import CoupleQuestManager
            cq = CoupleQuestManager(self.db)
            await cq.record_action(acceptor, "dual")
            await cq.record_action(initiator, "dual")
        except Exception:
            pass
        # v3.20.0 结契羁绊：玩家道侣双修 +2（NPC 道侣无结契关系则自动跳过）
        try:
            from .marriage_manager import MarriageManager
            mm = MarriageManager(self.db)
            await mm.add_bond(initiator.user_id, acceptor.user_id, 2)
        except Exception:
            pass
        # 天骄榜：双修修为增量
        try:
            from .season_manager import SeasonManager
            sm = SeasonManager(self.db)
            await sm.record_exp_gain(initiator.user_id, init_exp_gain)
            await sm.record_exp_gain(acceptor.user_id, accept_exp_gain)
        except Exception:
            pass
        
        return True, (
            f"💕 双修成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"与【{request['from_name']}】双修\n"
            f"{request['from_name']} 获得修为：+{init_exp_gain:,}\n"
            f"你 获得修为：+{accept_exp_gain:,}\n"
            f"━━━━━━━━━━━━━━━\n"
            f"下次双修：1小时后"
        )
    
    async def reject_request(self, rejecter_id: str) -> Tuple[bool, str]:
        """拒绝双修请求"""
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(rejecter_id)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            await self.db.conn.execute(
                "DELETE FROM dual_cultivation_requests WHERE expires_at < ?", (now,)
            )
            async with self.db.conn.execute(
                "SELECT id, from_name FROM dual_cultivation_requests "
                "WHERE target_id = ? AND expires_at > ? "
                "ORDER BY created_at DESC LIMIT 1",
                (rejecter_id, now),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await self.db.conn.rollback()
                return False, "❌ 没有待处理的双修请求。"
            await self.db.conn.execute(
                "DELETE FROM dual_cultivation_requests WHERE id = ?", (row[0],)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, f"已拒绝【{row[1]}】的双修请求。"
    
    async def _get_last_dual_time(self, user_id: str) -> Optional[int]:
        """获取上次双修时间"""
        async with self.db.conn.execute(
            "SELECT last_dual_time FROM dual_cultivation WHERE user_id = ?",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None
    
    async def _set_last_dual_time(self, user_id: str, timestamp: int):
        """设置上次双修时间"""
        await self.db.conn.execute(
            """
            INSERT INTO dual_cultivation (user_id, last_dual_time)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET last_dual_time = excluded.last_dual_time
            """,
            (user_id, timestamp)
        )
        await self.db.conn.commit()

    async def _claim_dual_slot(self, user_id: str, now: int, cooldown: int) -> bool:
        """原子占用双修冷却位（v3.25.5）：仅当 last_dual_time 已过冷却期时写入 now，
        并发下同一时刻只有一方能占用成功。返回是否占用成功。"""
        cursor = await self.db.conn.execute(
            """
            INSERT INTO dual_cultivation (user_id, last_dual_time)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET last_dual_time = excluded.last_dual_time
            WHERE dual_cultivation.last_dual_time < ?
            """,
            (user_id, now, now - cooldown)
        )
        await self.db.conn.commit()
        return cursor.rowcount > 0
