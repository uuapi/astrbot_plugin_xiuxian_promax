# managers/loot_auction_manager.py
"""世界Boss战利品拍卖行（v3.20.0 新玩法）

世界Boss被击杀后掉落稀有战利品，全服公开竞价拍卖：
- 同一时间全服只有一场拍卖（loot_auction_state，存 system_config，JSON）
- 出价即托管：出价全额扣款，被超越者自动退还旧出价（同一玩家可多次加价，净额托管）
- 拍期 30 分钟，到期价高者得；无人出价则流拍（托管款已在各自出价时扣除/退还，流拍无款可退）
- 设计目的：Boss 尾刀 2 万灵石、满级押镖 30 分钟 2 万灵石的水位下，
  拍卖品价值 5-20 万灵石当量，作为大额灵石回收口抑制通货膨胀
"""

import json
import time
from typing import Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["LootAuctionManager"]


class LootAuctionManager:
    """世界Boss战利品拍卖行"""

    STATE_KEY = "loot_auction_state"   # system_config 键
    DURATION_SECONDS = 30 * 60         # 拍期 30 分钟
    MIN_BID = 1_000                    # 最低出价
    MAX_BID = 1_000_000                # 最高出价
    MIN_INCREMENT = 1_000              # 加价最小幅度

    # 拍品表：tier -> 拍品（价值 5-20 万灵石当量，大额灵石回收口）
    LOOT_TABLE = {
        1: {"name": "魔核残片", "exp": 30_000, "gold": 20_000, "desc": "深渊魔龙残躯中剥落的魔核碎片，蕴含精纯魔气"},
        2: {"name": "魔王遗宝", "exp": 80_000, "gold": 50_000, "desc": "远古天魔陨落时遗落的至宝，灵光冲天，价值连城"},
    }

    def __init__(self, db: DataBase):
        self.db = db

    # ---------- 状态读写（system_config JSON） ----------

    async def _load_state(self) -> dict:
        raw = await self.db.ext.get_system_config(self.STATE_KEY)
        return self._parse_state(raw)

    @staticmethod
    def _parse_state(raw) -> dict:
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    async def _save_state(self, state: dict):
        await self.db.ext.set_system_config(self.STATE_KEY, json.dumps(state, ensure_ascii=False))

    @staticmethod
    def _top_bid(state: dict) -> Tuple[str, int]:
        """返回当前最高价出价者 (uid, amount)，无人出价返回 ("", 0)"""
        bids = state.get("bids") or {}
        top_uid, top_amt = "", 0
        for uid, info in bids.items():
            amt = int(info.get("amount", 0))
            if amt > top_amt:
                top_uid, top_amt = uid, amt
        return top_uid, top_amt

    @staticmethod
    def _ranking(bids: dict) -> list:
        """按出价从高到低排序 [(uid, amount, name), ...]"""
        items = [(uid, int(info.get("amount", 0)), info.get("name", "?")) for uid, info in (bids or {}).items()]
        items.sort(key=lambda x: -x[1])
        return items

    # ---------- 核心玩法 ----------

    async def open_auction(self, boss_name: str, tier: int) -> Tuple[bool, str]:
        """世界Boss击杀时主控调用：开启全服拍卖（拍期 30 分钟）
        v3.23.0：旧拍卖若尚有未退托管款（结算延迟窗口），先退款再开新拍
        v3.52.7 修复(双退)：旧实现"读快照→退全部托管款→无 CAS 覆写"，两协程并发开拍
        或结算崩溃重开拍时会对同一批托管款退两次。现改为 CAS 独占接管：待退款随状态
        一并写入 pending_refunds，只有接管成功的一方退款；结算进行中拒绝开拍。"""
        now = int(time.time())
        # v3.56.0 修复：检查/接管旧拍、退还旧托管款、写入新拍状态放进同一事务
        # （原实现 CAS 写入 pending_refunds 先提交，再单独退款并二次 CAS 清除标记：
        #  退款中途失败后 pending_refunds 仍含已退款者，下次开拍会重复退款）
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw = await self.db.ext.get_system_config(self.STATE_KEY)
            state = self._parse_state(raw)
            if state.get("open") and now < state.get("end_ts", 0):
                await self.db.conn.rollback()
                return False, "❌ 当前已有一场拍卖正在进行，无法重复开拍。"
            has_unsettled = bool(state.get("bids") or state.get("pending_refunds"))
            # 结算中（open 已关但 bids/pending 未清）不许开拍；超过 1 小时视为结算崩溃，允许接管续退
            if not state.get("open") and has_unsettled and now <= state.get("end_ts", 0) + 3600:
                await self.db.conn.rollback()
                return False, "⏰ 上一场拍卖正在结算，请稍后再开拍。"

            old_bids = dict(state.get("bids") or {})
            pending = dict(state.get("pending_refunds") or {})
            to_refund = {**pending, **old_bids}
            loot = dict(self.LOOT_TABLE.get(tier, self.LOOT_TABLE[1]))
            new_state = {
                "open": True,
                "boss_name": boss_name,
                "tier": tier,
                "loot": loot,
                "end_ts": now + self.DURATION_SECONDS,
                "bids": {},   # uid -> {amount, name}
                "pending_refunds": {},  # 旧托管款在本事务内一次性退还
            }
            await self.db.ext.set_system_config(
                self.STATE_KEY, json.dumps(new_state, ensure_ascii=False), commit=False
            )
            for uid, info in to_refund.items():
                amt = int(info.get("amount", 0)) if isinstance(info, dict) else int(info or 0)
                if amt > 0:
                    await self.db.add_player_gold(uid, amt, commit=False)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        if to_refund:
            logger.info(f"[loot_auction] 开拍时退还旧托管款 {len(to_refund)} 笔")

        est_value = loot["exp"] + loot["gold"] * 5  # 价值量级参考（修为按灵石 1:5 估算）
        msg = (
            f"🔨【天机阁拍卖会】开拍！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"👹 来源：世界Boss【{boss_name}】战利品\n"
            f"✨ 拍品：【{loot['name']}】\n"
            f"📜 「{loot['desc']}」\n"
            f"💎 落槌可得：修为 {loot['exp']:,} + 灵石 {loot['gold']:,}（价值约 {est_value // 10000} 万灵石当量）\n"
            f"⏳ 拍期：30 分钟（发送 /拍卖行 查看战况）\n"
            f"💰 出价即托管灵石，被超越自动退还！\n"
            f"💡 /竞拍 <金额> 参与竞价（{self.MIN_BID:,} - {self.MAX_BID:,}，价高者得）"
        )
        return True, msg

    async def _clear_pending_refunds(self):
        """退款完成后清除 pending_refunds 标记（尽力而为，失败由下次开拍兜底）"""
        raw = await self.db.ext.get_system_config(self.STATE_KEY)
        state = self._parse_state(raw)
        if state.get("pending_refunds"):
            await self.db.ext.syscfg_cas(
                self.STATE_KEY,
                json.dumps({**state, "pending_refunds": {}}, ensure_ascii=False),
                raw or None,
            )

    async def bid(self, player: Player, amount: int) -> Tuple[bool, str]:
        """/竞拍 <金额>：出价即托管，被超越自动退款，可多次加价
        v3.23.0：余额取数据库实时值（不信命令快照）
        v3.25.5：出价记录改 CAS 抢占落库（原"读快照→扣款→整体覆写"在并发下
        会覆盖他人出价，被覆盖者钱已扣、注单消失，托管款蒸发）"""
        amount = int(amount)
        if not (self.MIN_BID <= amount <= self.MAX_BID):
            return False, f"❌ 出价需在 {self.MIN_BID:,} - {self.MAX_BID:,} 灵石之间。"

        # v3.56.0 修复：重读拍卖状态、校验、净额扣款、写入出价放进同一事务
        # （原实现扣款先执行、CAS 写回再单独提交，失败再单独退款：进程中断/退款失败
        #  则托管款无注单丢失；且 CAS 重试期间会反复扣款退款）
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh_player = await self.db.get_player_by_id(player.user_id)
            if fresh_player is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            bidder_name = fresh_player.user_name or player.user_id[:8]
            raw = await self.db.ext.get_system_config(self.STATE_KEY)
            state = self._parse_state(raw)
            now = int(time.time())
            if not state.get("open"):
                await self.db.conn.rollback()
                return False, "❌ 当前没有进行中的拍卖。\n💡 世界Boss被击杀后战利品将开拍，留意全服播报。"
            if now >= state.get("end_ts", 0):
                await self.db.conn.rollback()
                return False, "⏰ 本场拍卖已截止，等待结算中…\n💡 发送 /拍卖行 查看结果。"

            top_uid, top_amt = self._top_bid(state)
            if top_uid and amount < top_amt + self.MIN_INCREMENT:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 出价太低！当前最高价 {top_amt:,} 灵石"
                    f"（需至少 {top_amt + self.MIN_INCREMENT:,}）。\n💡 /竞拍 <金额> 加价至少 {self.MIN_INCREMENT:,} 灵石"
                )

            bids = dict(state.get("bids") or {})
            my_bid = bids.get(player.user_id)
            # 我旧出价的托管款不在当前余额中：加价按"退旧扣新"净额结算
            refund = int(my_bid.get("amount", 0)) if my_bid else 0
            net = amount - refund  # 竞价规则保证 amount ≥ 旧价+加价幅度，净额始终为正

            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (net, player.user_id, net),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 灵石不足！出价 {amount:,} 需全额托管"
                    + (f"（退回旧出价 {refund:,} 后需再扣 {net:,}）。" if refund else "。")
                )

            bids[player.user_id] = {"amount": amount, "name": bidder_name}
            new_state = {**state, "bids": bids}
            await self.db.ext.set_system_config(
                self.STATE_KEY, json.dumps(new_state, ensure_ascii=False), commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        fresh_after = await self.db.get_player_by_id(player.user_id)
        if fresh_after:
            player.gold = fresh_after.gold
        else:
            player.gold = max(0, int(getattr(player, "gold", 0) or 0) - net)

        remain = max(0, state["end_ts"] - now)
        rank = 1 + sum(1 for u, i in bids.items() if u != player.user_id and i.get("amount", 0) > amount)
        lines = [
            f"🔨 竞价成功！【{bidder_name}】出价 {amount:,} 灵石"
            f"（已托管{'，退回旧出价 ' + format(refund, ',') + ' 灵石' if refund else ''}）",
            f"📊 当前排名：第 {rank} 名 · 剩余 {remain // 60} 分 {remain % 60} 秒",
        ]
        if top_uid and top_uid != player.user_id:
            lines.append(f"⚠️ 你已超越前最高价（{top_amt:,}），若被再次超越将自动退款，可继续加价。")
        return True, "\n".join(lines)

    async def _refund_bids(self, bids: dict):
        """退还全部托管出价款（旧拍卖兜底/结算共用）"""
        for uid, info in (bids or {}).items():
            try:
                amt = int(info.get("amount", 0)) if isinstance(info, dict) else int(info or 0)
                if amt > 0:
                    await self.db.add_player_gold(uid, amt)
            except Exception as e:
                logger.warning(f"[loot_auction] 退款失败 uid={uid}: {e}")

    async def settle(self) -> str:
        """定时调用（主控 300 秒循环）：到期则落槌结算，返回结算广播文本（空=未到期/未开拍）
        v3.23.0：先退款/发奖，全部完成后才清 bids——中途异常不丢托管款"""
        # v3.56.0 修复：抢占结算权、发放拍品奖励、退还落选者、清空拍卖状态放进同一事务
        # （原实现 CAS 关闭先提交，随后逐人发奖/退款/多次落盘各自提交：中途失败/崩溃
        #  则拍品与托管款都可能只处理一半，需靠 pending_refunds 跨场次兜底；且期望值"
        #  来自事务外旧快照，并发下易失配。现单事务原子完成，消除半结算状态）
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw = await self.db.ext.get_system_config(self.STATE_KEY)
            state = self._parse_state(raw)
            if not state.get("open"):
                await self.db.conn.rollback()
                return ""
            now = int(time.time())
            if now < state.get("end_ts", 0):
                await self.db.conn.rollback()
                return ""

            # 抢占结算权（把 open 置 False，基于事务内读到的原文）
            settled_state = {**state, "open": False}
            cur = await self.db.conn.execute(
                "UPDATE system_config SET value = ?, updated_at = ? WHERE key = ? AND value = ?",
                (json.dumps(settled_state, ensure_ascii=False), now, self.STATE_KEY, raw)
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return ""

            loot = state.get("loot", {})
            loot_name = loot.get("name", "神秘宝物")
            bids = state.get("bids") or {}
            ranking = self._ranking(bids)

            if not ranking:
                # 流拍：无人出价即无托管款；清 bids 收尾
                settled_state["bids"] = {}
                await self.db.ext.set_system_config(
                    self.STATE_KEY, json.dumps(settled_state, ensure_ascii=False), commit=False
                )
                await self.db.conn.commit()
                return (
                    f"🔇【天机阁拍卖会】流拍！\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"拍品【{loot_name}】30 分钟内无人出价，已被天机阁收回封存。"
                )

            win_uid, win_amt, win_name = ranking[0]
            # 发拍品奖励：修为 + 灵石（事务内挂账）
            winner = await self.db.get_player_by_id(win_uid)
            if winner:
                await self.db.add_player_exp(win_uid, int(loot.get("exp", 0)), commit=False)
                await self.db.add_player_gold(win_uid, int(loot.get("gold", 0)), commit=False)
                winner_line = f"👑 得主：【{win_name}】"
                reward_line = (
                    f"💎 获得拍品奖励：修为 {loot.get('exp', 0):,} + "
                    f"灵石 {loot.get('gold', 0):,}（已发放）"
                )
            else:
                logger.warning(f"拍卖落槌：赢家 {win_uid} 不存在，拍品奖励未发放（托管款 {win_amt:,} 已收取）")
                winner_line = f"👑 得主：【{win_name}】（已不存在）"
                reward_line = (
                    f"💎 拍品奖励：修为 {loot.get('exp', 0):,} + "
                    f"灵石 {loot.get('gold', 0):,}（得主已不存在，未发放）"
                )

            lines = [
                "🔔【天机阁拍卖会】落槌！\n━━━━━━━━━━━━━━━",
                f"✨ 拍品：【{loot_name}】以 {win_amt:,} 灵石成交！",
                winner_line,
                reward_line,
                f"💸 托管竞价款 {win_amt:,} 灵石已被天机阁收讫（不退还）",
            ]
            if len(ranking) > 1:
                lines.append("━━━━━━━━━━━━━━━")
                lines.append("📉 以下是落选者的托管退款记录：")
                for uid, amt, name in ranking[1:]:
                    await self.db.add_player_gold(uid, amt, commit=False)
                    lines.append(f"   ↩️ {name}：退回 {amt:,} 灵石（已到账）")

            # 全部退款完成后清 bids 与 pending 标记
            settled_state["bids"] = {}
            settled_state["pending_refunds"] = {}
            await self.db.ext.set_system_config(
                self.STATE_KEY, json.dumps(settled_state, ensure_ascii=False), commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return "\n".join(lines)

    async def handle_board(self, event) -> str:
        """/拍卖行 查看当前拍品、最高价、剩余时间"""
        state = await self._load_state()
        now = int(time.time())
        if not state.get("open") or now >= state.get("end_ts", 0):
            return (
                "🔨【天机阁拍卖行】\n━━━━━━━━━━━━━━━\n"
                "📭 当前没有进行中的拍卖。\n"
                "💡 世界Boss被击杀后，其战利品将在此开拍，留意全服播报！"
            )

        loot = state.get("loot", {})
        bids = state.get("bids") or {}
        ranking = self._ranking(bids)
        remain = max(0, state["end_ts"] - now)
        top_uid, top_amt = self._top_bid(state)

        lines = [
            "🔨【天机阁拍卖行】",
            "━━━━━━━━━━━━━━━",
            f"✨ 拍品：【{loot.get('name', '?')}】（来自世界Boss【{state.get('boss_name', '?')}】）",
            f"📜 「{loot.get('desc', '')}」",
            f"💎 落槌可得：修为 {loot.get('exp', 0):,} + 灵石 {loot.get('gold', 0):,}",
            f"⏳ 剩余时间：{remain // 60} 分 {remain % 60} 秒",
        ]
        if ranking:
            lines.append(f"💰 当前最高价：{top_amt:,} 灵石（{ranking[0][2]}）")
            lines.append("━━━━━━━━━━━━━━━")
            lines.append("📋 出价榜：")
            for i, (_uid, amt, name) in enumerate(ranking[:5], start=1):
                medal = ["🥇", "🥈", "🥉"][i - 1] if i <= 3 else f"{i}."
                lines.append(f"   {medal} {name} - {amt:,} 灵石")
        else:
            lines.append("💰 暂无人出价，抢先出手！")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append(f"💡 /竞拍 <金额> 参与竞价（{self.MIN_BID:,} - {self.MAX_BID:,}，出价即托管）")
        return "\n".join(lines)
