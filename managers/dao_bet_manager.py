# managers/dao_bet_manager.py
"""天道盘（v3.36.0 新玩法）：全服每日赌盘

- 每日开盘：押「赤」或「玄」，100 - 50000 灵石，每人每色可多押（累计）
- 当日 24 点（惰性触发：次日首次交互时结算）天道掷骰定胜负
- 赢方按注额比例瓜分总奖池的 90%（10% 天道抽成，灵石回收口）
- 池体 JSON 读-改-写全部走 syscfg_cas（同 tribbet 模式），扣款条件原子、CAS 失败退款
"""

import json
import random
import time
from typing import Tuple, Optional

from astrbot.api import logger

from ..data.data_manager import DataBase

__all__ = ["DaoBetManager"]


class DaoBetManager:
    """天道盘：孤注一掷，还是落袋为安？"""

    STATE_PREFIX = "daopan_"
    MIN_BET, MAX_BET = 100, 50000
    HOUSE_CUT = 0.10
    SIDES = {"红": "red", "赤": "red", "玄": "blue", "蓝": "blue"}

    def __init__(self, db: DataBase):
        self.db = db

    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d")

    def _key(self, date: str) -> str:
        return f"{self.STATE_PREFIX}{date}"

    async def _load_raw(self, date: str) -> str:
        return await self.db.ext.get_system_config(self._key(date)) or ""

    @staticmethod
    def _parse(raw: str) -> Optional[dict]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None

    async def _get_or_create(self) -> Tuple[str, dict]:
        date = self._today()
        raw = await self._load_raw(date)
        state = self._parse(raw)
        if not state:
            state = {"date": date, "red_pool": 0, "blue_pool": 0, "bets": {}, "settled": False}
        return date, state

    async def _settle_if_due(self) -> str:
        """次日惰性结算：天道掷骰定胜负，赢方按比例瓜分 90% 奖池

        v3.52.8 修复(奖金滞留)：原实现先 CAS 置 settled 再逐个发奖，中途崩溃
        则奖金永久滞留（settled 挡住一切重入）。现在结算时把待发清单与开奖
        参数写入状态（pending_payouts/win_side/win_pool/prize_pool），发放
        逐笔 CAS 落盘 paid 清单；已结算但 pending 未清的盘自动进入补发流程
        （sweep 标记 + 5 分钟过期防并发双发）。
        """
        yesterday = self._today()
        # 检查"昨天"及之前未结算的盘（含停服跨日）+ 已结算但未发完的盘
        try:
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key LIKE ?",
                (self.STATE_PREFIX + "%",)
            ) as cursor:
                rows = await cursor.fetchall()
        except Exception as e:
            logger.error(f"[天道盘] 扫描未结算盘失败: {e}")
            return ""

        results = []
        for key, raw in rows:
            state = self._parse(raw)
            if not state or state.get("date") >= yesterday:
                continue

            if not state.get("settled"):
                # v3.56.0 修复：把 pending_payouts / paid / sweep_ts 与 settled 一次性写入同一 CAS。
                # 原实现先 CAS settled=True 再单独写 pending，期间补发路径可介入并与首轮同时发奖。
                total = int(state.get("red_pool", 0)) + int(state.get("blue_pool", 0))
                win_side = "red" if random.random() < 0.5 else "blue"
                win_pool = int(state.get(f"{win_side}_pool", 0))
                prize_pool = int(total * (1 - self.HOUSE_CUT))
                pending = {
                    uid: {"amount": int(b.get("amount", 0)), "name": b.get("name", uid[:8])}
                    for uid, b in (state.get("bets") or {}).items()
                    if b.get("side") == win_side and int(b.get("amount", 0)) > 0
                } if total > 0 and win_pool > 0 else {}
                new_state = {
                    **state, "settled": True,
                    "pending_payouts": pending, "paid": {},
                    "win_side": win_side, "win_pool": win_pool, "prize_pool": prize_pool,
                    "sweep_ts": int(time.time()) if pending else 0,
                }
                # CAS 抢占结算权（new_state != state，满足 CAS 语义）
                claimed = await self.db.ext.syscfg_cas(
                    key, json.dumps(new_state, ensure_ascii=False), raw
                )
                if not claimed:
                    continue
                state = new_state
                if total <= 0:
                    continue
                date_str = state.get("date", "?")
                results.append(f"🎲【天道盘 · {date_str}】开盤！天意落在【{'赤龙' if win_side == 'red' else '玄虎'}】！")
                if win_pool <= 0:
                    results.append("💸 押中者：无。总奖池被天道收讫（全押错了……）")
                    continue
                results.append(f"💰 总奖池 {total:,} 灵石（天道抽成 {int(self.HOUSE_CUT * 100)}%）")
            else:
                # 补发路径：已结算但 pending 未清（上次发放中途崩溃）
                if not (state.get("pending_payouts") or {}):
                    continue
                # sweep 锁：5 分钟内他人正在补发则跳过，防并发双发
                sweep_ts = int(state.get("sweep_ts", 0) or 0)
                now = int(time.time())
                if sweep_ts and now - sweep_ts < 300:
                    continue
                if not await self.db.ext.syscfg_cas(
                    key, json.dumps({**state, "sweep_ts": now}, ensure_ascii=False), raw
                ):
                    continue
                results.append("🛠️【天道盘】检测到未完成的奖金发放，正在补发……")

            # ---- 发放（新结算与补发共用）----
            pending = state.get("pending_payouts") or {}
            paid = dict(state.get("paid") or {})
            win_pool = int(state.get("win_pool", 0) or 0)
            prize_pool = int(state.get("prize_pool", 0) or 0)
            for uid, info in list(pending.items()):
                if uid in paid:
                    continue
                amount = int(info.get("amount", 0))
                payout = int(prize_pool * amount / win_pool) if win_pool > 0 else 0
                # v3.80.0：奖金入账与 paid 落盘收进同一事务，避免"先发钱后记账"
                # 中途崩溃/记账失败导致补发重复发放。
                try:
                    await self.db.begin_immediate()
                except Exception as e:
                    logger.warning(f"[天道盘] 奖金发放事务开启失败，留待补发: {e}")
                    continue
                try:
                    cur_raw = await self.db.ext.get_system_config(key)
                    cur = self._parse(cur_raw)
                    if not cur or uid in (cur.get("paid") or {}):
                        await self.db.conn.rollback()
                        continue
                    if payout > 0:
                        await self.db.add_player_gold(uid, payout, commit=False)
                    new_paid = dict(cur.get("paid") or {})
                    new_paid[uid] = payout
                    await self.db.ext.set_system_config(
                        key, json.dumps({**cur, "paid": new_paid}, ensure_ascii=False), commit=False
                    )
                    await self.db.conn.commit()
                    paid = new_paid
                    if payout > 0:
                        results.append(
                            f"🎉 {info.get('name', uid[:8])} 押中 {amount:,} → 赢得 {payout:,} 灵石")
                except Exception as e:
                    try:
                        await self.db.conn.rollback()
                    except Exception:
                        pass
                    logger.warning(f"[天道盘] 奖金发放失败，留待补发（{uid}）: {e}")
                    continue
            # 全部发完：清 pending 与 sweep 标记（尽力而为）
            cur_raw = await self.db.ext.get_system_config(key)
            cur = self._parse(cur_raw)
            if cur and len(cur.get("paid") or {}) >= len(pending):
                await self.db.ext.syscfg_cas(
                    key,
                    json.dumps({**cur, "pending_payouts": {}, "sweep_ts": 0}, ensure_ascii=False),
                    cur_raw or None,
                )

        # v3.52.8：清理 3 天前已结清的旧盘键（daopan_YYYY-MM-DD 不匹配
        # purge_dated_config_keys 的 _YYYYMMDD 模式，此前会无限膨胀）。
        # 注意逐键重读最新值——本调用可能刚把某盘结清，扫描快照已过期。
        try:
            cutoff_ts = int(time.mktime(time.strptime(self._today(), "%Y-%m-%d"))) - 3 * 86400
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key LIKE ?",
                (self.STATE_PREFIX + "%",)
            ) as cursor:
                fresh_rows = await cursor.fetchall()
            for key, raw in fresh_rows:
                state = self._parse(raw)
                if not state or not state.get("settled") or (state.get("pending_payouts") or {}):
                    continue
                try:
                    ts = int(time.mktime(time.strptime(state.get("date", ""), "%Y-%m-%d")))
                except (ValueError, TypeError):
                    continue
                if ts < cutoff_ts:
                    await self.db.conn.execute("DELETE FROM system_config WHERE key = ?", (key,))
            await self.db.conn.commit()
        except Exception as e:
            logger.warning(f"[天道盘] 旧盘键清理失败（不影响玩法）: {e}")
        return "\n".join(results)

    async def bet(self, player, side_str: str, amount_str: str) -> Tuple[bool, str]:
        settle_msg = await self._settle_if_due()
        uid = player.user_id
        side = self.SIDES.get((side_str or "").strip())
        if not side:
            return False, (settle_msg + "\n❌ 用法：/天道盘押 <红|玄> <灵石>（100 - 50000）").strip()
        try:
            amount = int(str(amount_str).strip().translate(str.maketrans("０１２３４５６７８９", "0123456789")))
        except (TypeError, ValueError):
            return False, "❌ 押注金额须为整数。"
        if not (self.MIN_BET <= amount <= self.MAX_BET):
            return False, f"❌ 单注需在 {self.MIN_BET:,} - {self.MAX_BET:,} 灵石之间。"

        date = self._today()
        key = self._key(date)
        await self.db.ext.ensure_system_config_table()
        try:
            await self.db.begin_immediate()
        except Exception as e:
            logger.error(f"[天道盘] 开启押注事务失败: {e}")
            return False, "⚠️ 天道盘正忙，请稍后再试。"

        try:
            raw = await self.db.ext.get_system_config(key)
            cur = self._parse(raw)
            if not cur:
                cur = {"date": date, "red_pool": 0, "blue_pool": 0, "bets": {}, "settled": False}
            if cur.get("settled"):
                await self.db.conn.rollback()
                return False, "⏰ 本日天道盘已结算，押注资金已退还。明日请早！"
            new_bets = dict(cur.get("bets") or {})
            mine = new_bets.get(uid) or {}
            if mine.get("side") and mine.get("side") != side:
                await self.db.conn.rollback()
                return False, "❌ 本日你已押过另一边，天意不可三心二意（明日再来）。"

            # v3.80.0：池体复核、条件扣款、写盘同事务，失败整体回滚（不再先扣后退）
            if not await self.db.deduct_player_gold_if(uid, amount, commit=False):
                fresh = await self.db.get_player_by_id(uid)
                balance = fresh.gold if fresh else 0
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！你当前持有 {balance:,}。"

            new_bets[uid] = {
                "side": side,
                "amount": int(mine.get("amount", 0)) + amount,
                "name": player.user_name or uid[:8],
            }
            new_state = {**cur,
                         f"{side}_pool": int(cur.get(f"{side}_pool", 0)) + amount,
                         "bets": new_bets}
            await self.db.ext.set_system_config(key, json.dumps(new_state, ensure_ascii=False), commit=False)
            await self.db.conn.commit()
            state = new_state
        except Exception as e:
            try:
                await self.db.conn.rollback()
            except Exception:
                pass
            logger.error(f"[天道盘] 押注落盘失败: {e}")
            return False, "⚠️ 天道盘正忙，请稍后再试。"

        fresh = await self.db.get_player_by_id(uid)
        if fresh:
            player.gold = fresh.gold

        red, blue = int(state.get("red_pool", 0)), int(state.get("blue_pool", 0))
        my_amt = int((state.get("bets") or {}).get(uid, {}).get("amount", 0))
        odds = f"{red / max(1, blue):.2f}" if side == "red" else f"{blue / max(1, red):.2f}"
        lines = [
            "🎲【天道盘】押注成功！",
            "━━━━━━━━━━━━━━━",
            f"你押了【{'赤龙' if side == 'red' else '玄虎'}】{amount:,} 灵石（本日累计 {my_amt:,}）",
            f"📊 当前盘口：赤龙 {red:,} vs 玄虎 {blue:,}",
            f"⚖️ 若天意降临你方，预计赔率约 ×{odds}",
        ]
        if settle_msg:
            lines.insert(0, settle_msg)
            lines.insert(1, "━━━━━━━━━━━━━━━")
        return True, "\n".join(lines)

    async def get_board(self, player) -> str:
        settle_msg = await self._settle_if_due()
        date, state = await self._get_or_create()
        red, blue = int(state.get("red_pool", 0)), int(state.get("blue_pool", 0))
        uid = player.user_id
        my = (state.get("bets") or {}).get(uid) or {}
        lines = [
            "🎲【天道盘 · 今日】",
            "━━━━━━━━━━━━━━━",
            f"🐉 赤龙盘：{red:,} 灵石",
            f"🐅 玄虎盘：{blue:,} 灵石",
            "⚖️ 赔率随两盘比例浮动，赢方瓜分总奖池 90%",
        ]
        if my:
            lines.append(f"🪙 我的押注：{'赤龙' if my.get('side') == 'red' else '玄虎'} × {int(my.get('amount', 0)):,}")
        else:
            lines.append("🪙 我还未押注")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 /天道盘押 <红|玄> <灵石>（100-50000，当日 24 点开奖）")
        lines.append("💡 押中按注额比例瓜分奖池，押错血本无归——孤注一掷，还是落袋为安？")
        if settle_msg:
            lines.insert(0, settle_msg)
        return "\n".join(lines)
