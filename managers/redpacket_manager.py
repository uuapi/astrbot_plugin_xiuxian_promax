# managers/redpacket_manager.py
"""灵石红包（v3.42.0 新玩法）：拼手气红包，仙缘共享

- /发红包 <总额> <份数>：预扣总额（条件原子），按"拼手气"算法预切份额
- /抢红包 <编号>：原子认领一份（syscfg_claim_slot 逐份占坑，天然防重复抢/超抢）
- 5 分钟未领完 → 惰性退还剩余份额给发红包者
- 状态：每个红包一个 JSON 键（redpacket_{id}），无新表
"""

import json
import random
import time
import uuid
from typing import Tuple


from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["RedPacketManager"]


class RedPacketManager:
    """灵石红包：手气最好的道友，请客吃丹"""

    MAX_TOTAL = 100000
    MAX_COUNT = 20
    EXPIRE_SECONDS = 300
    MIN_UNIT = 10  # 每份最低 10 灵石

    def __init__(self, db: DataBase, config=None):
        self.db = db
        # v3.57.1：接入 WebUI RED_PACKET_CONFIG（此前配置项从未被读取）
        cfg = config.get("RED_PACKET_CONFIG", {}) if isinstance(config, dict) else {}
        if not isinstance(cfg, dict):
            cfg = {}
        try:
            self.MAX_TOTAL = max(1, int(cfg.get("MAX_TOTAL", self.MAX_TOTAL)))
        except (TypeError, ValueError):
            pass
        try:
            self.MAX_COUNT = max(1, int(cfg.get("MAX_COUNT", self.MAX_COUNT)))
        except (TypeError, ValueError):
            pass
        try:
            self.EXPIRE_SECONDS = max(1, int(cfg.get("EXPIRE_SECONDS", self.EXPIRE_SECONDS)))
        except (TypeError, ValueError):
            pass

    @staticmethod
    def _key(packet_id: str) -> str:
        return f"redpacket_{packet_id}"

    async def _load(self, packet_id: str):
        raw = await self.db.ext.get_system_config(self._key(packet_id))
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None

    async def send(self, player: Player, total: int, count: int) -> Tuple[bool, str]:
        """/发红包 <总额> <份数>"""
        try:
            total = int(str(total).strip().translate(str.maketrans("０１２３４５６７８９", "0123456789")))
            count = int(str(count).strip())
        except (TypeError, ValueError):
            return False, "❌ 用法：/发红包 <总额> <份数>（如 /发红包 1000 5）"
        if total < count * self.MIN_UNIT:
            return False, f"❌ 总额过低！每份至少 {self.MIN_UNIT} 灵石（{count} 份需 ≥ {count * self.MIN_UNIT:,}）。"
        if total > self.MAX_TOTAL:
            return False, f"❌ 单个红包上限 {self.MAX_TOTAL:,} 灵石——仙界反洗钱条例。"
        if not (1 <= count <= self.MAX_COUNT):
            return False, f"❌ 份数需在 1 - {self.MAX_COUNT} 之间。"

        # 条件原子预扣总额
        # v3.52.9：扣款与建红包状态包进同一事务——原实现两段独立提交，
        # 中间崩溃则钱已扣、红包不存在（无退款记录、无法对账）
        fresh_gold = int(getattr(player, "gold", 0) or 0)
        sender_name = player.user_name or player.user_id[:8]
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            fresh_gold = int(getattr(fresh, "gold", 0) or 0)
            if fresh.user_name:
                sender_name = fresh.user_name
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (total, player.user_id, total)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！红包总额 {total:,}（你持有 {fresh_gold:,}）。"

            # 拼手气切分：二倍均值法，保证每份 ≥ MIN_UNIT 且恰好分完
            shares = []
            remain, remain_cnt = total, count
            for _i in range(count - 1):
                avg = remain / remain_cnt
                upper = int(avg * 2)
                share = random.randint(self.MIN_UNIT, max(self.MIN_UNIT, upper))
                # 保证剩余份额都可达 MIN_UNIT
                share = min(share, remain - self.MIN_UNIT * (remain_cnt - 1))
                share = max(share, self.MIN_UNIT)
                shares.append(share)
                remain -= share
                remain_cnt -= 1
            shares.append(remain)

            packet_id = uuid.uuid4().hex[:8]
            state = {
                "sender": player.user_id,
                "sender_name": sender_name,
                "total": total,
                "count": count,
                "shares": shares,
                "claimed": {},
                "created_at": int(time.time()),
                "expire_ts": int(time.time()) + self.EXPIRE_SECONDS,
            }
            await self.db.ext.set_system_config(
                self._key(packet_id), json.dumps(state, ensure_ascii=False), commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        player.gold = max(0, fresh_gold - total)
        return True, (
            f"🧧 {sender_name} 发出了拼手气红包！\n"
            "━━━━━━━━━━━━━━━\n"
            f"💰 总额 {total:,} 灵石 · {count} 份\n"
            f"🪪 红包编号：{packet_id}\n"
            f"⏳ {self.EXPIRE_SECONDS // 60} 分钟内 /抢红包 {packet_id}，手慢无！"
        )

    async def _refund_if_expired(self, packet_id: str, state: dict) -> Tuple[bool, str]:
        """过期惰性结算：未领份额退回发送者。返回 (已过期, 展示消息)"""
        if time.time() <= int(state.get("expire_ts", 0)):
            return False, ""
        # v3.56.0 修复：CAS 标记过期、退回未领灵石、清理份额占坑键放进同一事务并在事务内
        # 重读红包原文（原实现 CAS 先提交，再单独退款/删键：退款失败则未领灵石永久蒸发，
        # 且基于调用方传入的旧快照做 CAS 期望值，并发下可能与最新内容不匹配）
        key = self._key(packet_id)
        sender_exists = False
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw = await self.db.ext.get_system_config(key)
            if not raw:
                await self.db.conn.rollback()
                return True, "🧧 该红包已过期。"
            try:
                fresh_state = json.loads(raw)
            except (json.JSONDecodeError, TypeError, ValueError):
                fresh_state = None
            if not isinstance(fresh_state, dict) or fresh_state.get("expired"):
                await self.db.conn.rollback()
                return True, "🧧 该红包已过期。"
            refunded = {**fresh_state, "expired": True}
            cur = await self.db.conn.execute(
                "UPDATE system_config SET value = ?, updated_at = ? WHERE key = ? AND value = ?",
                (json.dumps(refunded, ensure_ascii=False), int(time.time()), key, raw)
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return True, "🧧 该红包已过期。"
            unclaimed_idx = [i for i in range(fresh_state["count"]) if str(i) not in (fresh_state.get("claimed") or {})]
            refund = sum(fresh_state["shares"][i] for i in unclaimed_idx)
            sender_exists = await self.db.get_player_by_id(fresh_state["sender"]) is not None
            if refund > 0 and sender_exists:
                await self.db.add_player_gold(fresh_state["sender"], refund, commit=False)
            # v3.52.8：清理份额占坑键（rp_{pid}_{i}）——过期红包的坑位键不再残留，
            # system_config 不因红包玩法无限膨胀（红包主键保留作领取记录展示）
            for i in range(int(fresh_state.get("count", 0)) or 0):
                await self.db.conn.execute(
                    "DELETE FROM system_config WHERE key = ?", (f"rp_{packet_id}_{i}",))
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        # 保留展示（领取记录），标记 expired
        if refund > 0 and not sender_exists:
            return True, (
                f"🧧 红包（{fresh_state.get('sender_name', '?')}发出）已过期，"
                f"发送者已不存在，未领的 {len(unclaimed_idx)} 份（{refund:,} 灵石）无法退回。"
            )
        return True, (
            f"🧧 红包（{fresh_state.get('sender_name', '?')}发出）已过期，"
            f"未领的 {len(unclaimed_idx)} 份（{refund:,} 灵石）已退回发送者。"
        )

    async def grab(self, player: Player, packet_id: str) -> Tuple[bool, str]:
        """/抢红包 <编号>"""
        if await self.db.get_player_by_id(player.user_id) is None:
            return False, "❌ 未找到你的修仙档案，无法领取红包。"
        packet_id = (packet_id or "").strip()
        state = await self._load(packet_id)
        if not state:
            return False, "❌ 红包不存在（编号有误或已被系统清理）。"
        if state.get("expired"):
            return False, "🧧 该红包已过期，手慢了……"
        expired, expire_msg = await self._refund_if_expired(packet_id, state)
        if expired:
            return False, expire_msg
        if player.user_id == state.get("sender"):
            return False, "❌ 不能抢自己的红包（天道看着呢）。"
        if player.user_id in (state.get("claimed") or {}).values():
            return False, "❌ 你已经抢过这个红包了！"

        # 份额占坑、CAS 写入认领记录与发放灵石放进同一事务：
        # 失败整体回滚，不会残留占坑键或出现"已记领取但灵石未到账"。
        key = self._key(packet_id)
        await self.db.ext.ensure_system_config_table()
        for _attempt in range(int(state.get("count", 0) or 0) + 2):
            await self.db.begin_immediate()
            try:
                raw = await self.db.ext.get_system_config(key)
                fresh = None
                if raw:
                    try:
                        fresh = json.loads(raw)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        fresh = None
                if not isinstance(fresh, dict):
                    await self.db.conn.rollback()
                    return False, "❌ 红包不存在（编号有误或已被系统清理）。"
                if fresh.get("expired"):
                    await self.db.conn.rollback()
                    return False, "🧧 该红包已过期，手慢了……"
                if time.time() > int(fresh.get("expire_ts", 0) or 0):
                    await self.db.conn.rollback()
                    expired, expire_msg = await self._refund_if_expired(packet_id, fresh)
                    return False, expire_msg or "🧧 该红包已过期，手慢了……"
                now = int(time.time())
                if player.user_id == fresh.get("sender"):
                    await self.db.conn.rollback()
                    return False, "❌ 不能抢自己的红包（天道看着呢）。"
                fresh_claimed = dict(fresh.get("claimed") or {})
                if player.user_id in fresh_claimed.values():
                    await self.db.conn.rollback()
                    return False, "❌ 你已经抢过这个红包了！"

                idx = None
                for i in range(int(fresh.get("count", 0) or 0)):
                    if str(i) in fresh_claimed:
                        continue
                    slot_key = f"rp_{packet_id}_{i}"
                    cur = await self.db.conn.execute(
                        "INSERT INTO system_config (key, value, updated_at) VALUES (?, '1', ?) "
                        "ON CONFLICT(key) DO NOTHING",
                        (slot_key, now),
                    )
                    if cur.rowcount == 0:
                        cur = await self.db.conn.execute(
                            "UPDATE system_config SET value = '1', updated_at = ? "
                            "WHERE key = ? AND CAST(value AS INTEGER) < 1",
                            (now, slot_key),
                        )
                    if cur.rowcount > 0:
                        idx = i
                        break
                if idx is None:
                    await self.db.conn.rollback()
                    return False, "🧧 手慢了！红包已被抢完。"

                fresh_claimed[str(idx)] = player.user_id
                cur = await self.db.conn.execute(
                    "UPDATE system_config SET value = ?, updated_at = ? WHERE key = ? AND value = ?",
                    (json.dumps({**fresh, "claimed": fresh_claimed}, ensure_ascii=False), now, key, raw),
                )
                if cur.rowcount == 0:
                    await self.db.conn.rollback()
                    state = await self._load(packet_id) or state
                    continue

                amount = int(fresh["shares"][idx])
                fresh_player = await self.db.get_player_by_id(player.user_id)
                if not fresh_player:
                    await self.db.conn.rollback()
                    return False, "❌ 未找到你的修仙档案，无法领取红包。"
                new_gold = max(0, int(getattr(fresh_player, "gold", 0) or 0) + amount)
                await self.db.add_player_gold(player.user_id, amount, commit=False)
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise

            player.gold = new_gold
            lucky = ""
            if amount == max(fresh["shares"]) and fresh["count"] > 1:
                lucky = "（手气最佳！）"
            return True, (
                f"🧧 你抢到 {amount:,} 灵石{lucky}！\n"
                f"来自 {fresh.get('sender_name', '?')} 的红包（{idx + 1}/{fresh['count']} 份）"
            )
        return False, "🧧 手慢了！红包已被抢完。"

    async def get_info(self, packet_id: str) -> str:
        packet_id = (packet_id or "").strip()
        state = await self._load(packet_id)
        if not state:
            return "❌ 红包不存在。"
        expired, expire_msg = await self._refund_if_expired(packet_id, state)
        if expired:
            refreshed = await self._load(packet_id)
            if refreshed:
                state = refreshed
        claimed = state.get("claimed") or {}
        lines = [
            f"🧧【红包详情】{packet_id}",
            "━━━━━━━━━━━━━━━",
            f"发起人：{state.get('sender_name', '?')} · 总额 {state['total']:,} / {state['count']} 份",
        ]
        if claimed:
            lines.append("—— 领取记录 ——")
            for idx_str, uid in claimed.items():
                amount = state["shares"][int(idx_str)]
                p = await self.db.get_player_by_id(uid)
                name = (p.user_name if p and p.user_name else uid[:8])
                lines.append(f"  {int(idx_str) + 1}. {name}：{amount:,} 灵石")
        else:
            lines.append("（尚无人领取）")
        left = state["count"] - len(claimed)
        if expired:
            lines.insert(1, expire_msg)
            lines.append("剩余 0 份 · 红包已过期")
        else:
            lines.append(f"剩余 {left} 份 · /抢红包 {packet_id}")
        return "\n".join(lines)
