# managers/buy_order_manager.py
"""玩家求购订单簿 v3.58.0

玩法：
- /求购 [物品名]：查看进行中的求购订单
- /求购 发布 <物品名> <数量> <单价>：发布求购，预扣「单价×数量」灵石托管
- /求购 接单 <编号> [数量]：出售储物戒物品给求购者（可部分成交），系统扣 5% 交易税
- /求购 取消 <编号>：取消自己的求购订单，退还剩余托管灵石
- /求购 我的：查看我发布的订单

资金安全：
- 发布：条件原子扣款（gold >= total）与 INSERT 同事务
- 接单：事务内重读订单/卖家，扣物（external_transaction）与给卖家打款同事务，
  订单 filled/escrow/status 以 filled 旧值做条件更新，防并发重复成交
- 取消：仅买家可取消进行中订单，退还剩余 escrow，状态与退款同事务
"""

import time
from typing import Optional, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["BuyOrderManager"]


class BuyOrderManager:
    """玩家求购订单簿管理器"""

    TAX_RATE = 0.05
    MAX_PRICE = 1_000_000_000
    MAX_TOTAL = 1_000_000_000_000
    MAX_QUANTITY = 1_000_000
    MAX_ITEM_NAME_LEN = 30

    def __init__(self, db: DataBase, storage_ring_mgr, config_manager=None):
        self.db = db
        self.storage_ring_mgr = storage_ring_mgr
        self.config_manager = config_manager

    # ===== 校验与展示工具 =====

    def _is_known_item(self, item_name: str) -> bool:
        if not self.config_manager:
            return True
        known = set()
        for attr in ("items_data", "weapons_data", "techniques_data"):
            data = getattr(self.config_manager, attr, None)
            if isinstance(data, dict):
                known.update(data.keys())
        return not known or item_name in known

    @staticmethod
    def _status_label(status: str) -> str:
        return {"open": "进行中", "filled": "已完成", "cancelled": "已取消"}.get(status, status or "未知")

    # ===== 发布 =====

    async def create_order(
        self, player: Player, item_name: str, quantity: int, unit_price: int
    ) -> Tuple[bool, str]:
        item_name = (item_name or "").strip()
        try:
            quantity = int(quantity)
            unit_price = int(unit_price)
        except (TypeError, ValueError):
            return False, "❌ 数量和单价必须是纯数字。"
        if not item_name:
            return False, "❌ 请填写求购物品名。"
        if len(item_name) > self.MAX_ITEM_NAME_LEN or any(ch.isspace() for ch in item_name):
            return False, f"❌ 物品名不能超过 {self.MAX_ITEM_NAME_LEN} 个字符且不能含空格。"
        if quantity <= 0 or unit_price <= 0:
            return False, "❌ 求购数量和单价必须大于 0。"
        if quantity > self.MAX_QUANTITY:
            return False, f"❌ 单笔求购数量上限为 {self.MAX_QUANTITY:,}。"
        if unit_price > self.MAX_PRICE or unit_price * quantity > self.MAX_TOTAL:
            return False, "❌ 求购单价/总价过高（单价上限 10 亿灵石）。"

        if self.storage_ring_mgr is not None:
            can_store, reason = self.storage_ring_mgr.can_store_item(item_name)
            if not can_store:
                return False, f"❌ {reason}，无法发布求购订单。"
        if not self._is_known_item(item_name):
            return False, f"❌ 未知物品【{item_name}】，请确认物品名（可用 /物品信息 <名> 查询）。"

        total = unit_price * quantity
        uid = player.user_id
        await self.db.begin_immediate()
        try:
            buyer = await self.db.get_player_by_id(uid)
            if not buyer:
                await self.db.conn.rollback()
                return False, "❌ 玩家不存在或已被删除。"
            if int(buyer.gold or 0) < total:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 灵石不足！发布求购需托管 {total:,} 灵石，"
                    f"你当前只有 {int(buyer.gold or 0):,} 灵石。"
                )
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (total, uid, total),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 灵石不足，发布失败。"
            now = int(time.time())
            cursor = await self.db.conn.execute(
                "INSERT INTO market_buy_orders "
                "(buyer_id, item_name, unit_price, quantity, filled, escrow, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 0, ?, 'open', ?, ?)",
                (uid, item_name, unit_price, quantity, total, now, now),
            )
            order_id = cursor.lastrowid
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[求购] 发布订单异常: {e}")
            return False, "❌ 发布求购订单失败，已取消（灵石未扣除），请稍后再试。"

        player.gold = max(0, int(buyer.gold or 0) - total)
        return True, (
            f"📜 求购订单 #{order_id} 发布成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"求购物品：【{item_name}】x{quantity}\n"
            f"单价：{unit_price:,} 灵石 · 总价：{total:,} 灵石\n"
            f"已托管灵石：{total:,}（成交后按单价结算给卖家，未成交部分可取消退回）\n"
            f"💡 其他玩家可发送：/求购 接单 {order_id} [数量]"
        )

    # ===== 查看 =====

    async def get_board_text(self, item_name: Optional[str] = None) -> str:
        item_name = (item_name or "").strip()
        params = []
        where = "o.status = 'open' AND (o.quantity - o.filled) > 0"
        if item_name:
            where += " AND o.item_name = ?"
            params.append(item_name)
        params.append(30)
        try:
            async with self.db.conn.execute(
                "SELECT o.*, p.user_name AS buyer_name FROM market_buy_orders o "
                "LEFT JOIN players p ON p.user_id = o.buyer_id "
                f"WHERE {where} ORDER BY o.unit_price DESC, o.id ASC LIMIT ?",
                tuple(params),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
        except Exception as e:
            logger.error(f"[求购] 查询订单异常: {e}")
            return "❌ 求购订单簿暂时无法读取，请稍后再试。"

        if not rows:
            prefix = f"【{item_name}】" if item_name else ""
            return (
                f"🕊️ 当前没有{prefix}进行中的求购订单。\n"
                "━━━━━━━━━━━━━━━\n"
                "💡 发布求购：/求购 发布 <物品名> <数量> <单价>\n"
                "💡 接单赚灵石：/求购 接单 <编号> [数量]"
            )

        title = f"📜 玩家求购订单簿（{item_name}）" if item_name else "📜 玩家求购订单簿"
        lines = [f"{title} · 最近 {len(rows)} 条", "━━━━━━━━━━━━━━━"]
        for r in rows:
            remaining = max(0, int(r["quantity"]) - int(r["filled"]))
            buyer_name = r.get("buyer_name") or str(r["buyer_id"])[:8]
            total = int(r["unit_price"]) * remaining
            lines.append(f"[#{r['id']}] 求购【{r['item_name']}】x{remaining}（原需 {r['quantity']}）")
            lines.append(
                f"  └ 单价 {int(r['unit_price']):,} 灵石 · 剩余总价 {total:,} 灵石 · 买家 {buyer_name}"
            )
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 发布：/求购 发布 <物品名> <数量> <单价>（预扣灵石托管）")
        lines.append("💡 接单：/求购 接单 <编号> [数量]（系统扣 5% 交易税）")
        lines.append("💡 取消：/求购 取消 <编号> · 我的订单：/求购 我的")
        return "\n".join(lines)

    async def get_my_orders_text(self, player: Player) -> str:
        try:
            async with self.db.conn.execute(
                "SELECT * FROM market_buy_orders WHERE buyer_id = ? ORDER BY id DESC LIMIT 20",
                (player.user_id,),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
        except Exception as e:
            logger.error(f"[求购] 查询我的订单异常: {e}")
            return "❌ 查询我的求购订单失败，请稍后再试。"

        if not rows:
            return (
                "📭 你还没有发布过求购订单。\n"
                "💡 发布：/求购 发布 <物品名> <数量> <单价>"
            )

        lines = ["📋 我的求购订单（最近 20 条）", "━━━━━━━━━━━━━━━"]
        for r in rows:
            remaining = max(0, int(r["quantity"]) - int(r["filled"]))
            lines.append(
                f"[#{r['id']}] 【{r['item_name']}】 {int(r['filled'])}/{int(r['quantity'])} 已成交"
                f" · 剩余 {remaining} · 单价 {int(r['unit_price']):,}"
            )
            lines.append(
                f"  └ 状态：{self._status_label(r['status'])} · 剩余托管 {int(r['escrow']):,} 灵石"
            )
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 进行中的订单可 /求购 取消 <编号> 退回剩余托管灵石")
        return "\n".join(lines)

    # ===== 接单 =====

    async def fill_order(
        self, player: Player, order_id: int, quantity: Optional[int] = None
    ) -> Tuple[bool, str]:
        try:
            order_id = int(order_id)
        except (TypeError, ValueError):
            return False, "❌ 请输入正确的订单编号。"
        if order_id <= 0:
            return False, "❌ 订单编号必须大于 0。"
        if quantity is not None:
            try:
                quantity = int(quantity)
            except (TypeError, ValueError):
                return False, "❌ 成交数量必须是整数。"
            if quantity <= 0:
                return False, "❌ 成交数量必须大于 0。"

        uid = player.user_id
        await self.db.begin_immediate()
        try:
            async with self.db.conn.execute(
                "SELECT * FROM market_buy_orders WHERE id = ?", (order_id,)
            ) as cur:
                row = await cur.fetchone()
            if not row:
                await self.db.conn.rollback()
                return False, "❌ 该求购订单不存在。"
            order = dict(row)
            if order["status"] != "open":
                await self.db.conn.rollback()
                return False, f"❌ 该求购订单已{self._status_label(order['status'])}，无法接单。"
            if order["buyer_id"] == uid:
                await self.db.conn.rollback()
                return False, "❌ 不能接取自己发布的求购订单。"

            total_qty = int(order["quantity"])
            filled = int(order["filled"])
            remaining = total_qty - filled
            if remaining <= 0:
                await self.db.conn.rollback()
                return False, "❌ 该求购订单已全部成交。"

            seller = await self.db.get_player_by_id(uid)
            if not seller:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            items = seller.get_storage_ring_items()
            if not isinstance(items, dict):
                items = {}
            item_name = order["item_name"]
            item_info = items.get(item_name)
            if isinstance(item_info, dict) and item_info.get("bound"):
                await self.db.conn.rollback()
                return False, f"❌【{item_name}】是角色绑定物品，无法出售。"
            have = int(item_info or 0) if not isinstance(item_info, dict) else int(item_info.get("count", 0) or 0)
            if have <= 0:
                await self.db.conn.rollback()
                return False, f"❌ 你的储物戒中没有【{item_name}】。"

            if quantity is None:
                fill_qty = min(remaining, have)
            else:
                if quantity > remaining:
                    await self.db.conn.rollback()
                    return False, f"❌ 该订单仅剩 {remaining} 件，无法成交 {quantity} 件。"
                if quantity > have:
                    await self.db.conn.rollback()
                    return False, f"❌ 你的【{item_name}】不足（拥有 {have} 件，需要 {quantity} 件）。"
                fill_qty = quantity
            if fill_qty <= 0:
                await self.db.conn.rollback()
                return False, f"❌ 你的【{item_name}】不足，无法成交。"

            success, msg = await self.storage_ring_mgr.retrieve_item(
                seller, item_name, fill_qty, external_transaction=True
            )
            if not success:
                await self.db.conn.rollback()
                return False, f"❌ 扣除物品失败：{msg}"

            unit_price = int(order["unit_price"])
            gross = unit_price * fill_qty
            tax = int(gross * self.TAX_RATE)
            net = gross - tax
            await self.db.conn.execute(
                "UPDATE players SET gold = gold + ? WHERE user_id = ?", (net, uid)
            )

            new_filled = filled + fill_qty
            new_escrow = max(0, int(order["escrow"]) - gross)
            new_status = "filled" if new_filled >= total_qty else "open"
            now = int(time.time())
            cursor = await self.db.conn.execute(
                "UPDATE market_buy_orders SET filled = ?, escrow = ?, status = ?, updated_at = ? "
                "WHERE id = ? AND status = 'open' AND filled = ?",
                (new_filled, new_escrow, new_status, now, order_id, filled),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 订单状态已变化，请刷新后重试。"
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[求购] 接单异常: {e}")
            return False, "❌ 接单失败，已取消（物品与灵石未变化），请稍后再试。"

        player.gold = max(0, int(seller.gold or 0) + net)
        try:
            player.set_storage_ring_items(seller.get_storage_ring_items())
        except Exception:
            pass
        remaining_after = total_qty - new_filled
        status_text = "订单已全部成交 ✅" if new_status == "filled" else f"订单剩余 {remaining_after} 件"
        return True, (
            f"✅ 接单成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"成交物品：【{item_name}】x{fill_qty}\n"
            f"成交总额：{gross:,} 灵石（交易税 {tax:,}，实得 {net:,} 灵石）\n"
            f"{status_text}"
        )

    # ===== 取消 =====

    async def cancel_order(self, player: Player, order_id: int) -> Tuple[bool, str]:
        try:
            order_id = int(order_id)
        except (TypeError, ValueError):
            return False, "❌ 请输入正确的订单编号。"
        if order_id <= 0:
            return False, "❌ 订单编号必须大于 0。"

        uid = player.user_id
        buyer = None
        await self.db.begin_immediate()
        try:
            async with self.db.conn.execute(
                "SELECT * FROM market_buy_orders WHERE id = ?", (order_id,)
            ) as cur:
                row = await cur.fetchone()
            if not row:
                await self.db.conn.rollback()
                return False, "❌ 该求购订单不存在。"
            order = dict(row)
            if order["buyer_id"] != uid:
                await self.db.conn.rollback()
                return False, "❌ 只能取消自己发布的求购订单。"
            buyer = await self.db.get_player_by_id(uid)
            if not buyer:
                await self.db.conn.rollback()
                return False, "❌ 买家角色不存在，无法退还托管灵石。"
            if order["status"] != "open":
                await self.db.conn.rollback()
                return False, f"❌ 该求购订单已{self._status_label(order['status'])}，无法取消。"

            refund = max(0, int(order["escrow"]))
            now = int(time.time())
            cursor = await self.db.conn.execute(
                "UPDATE market_buy_orders SET status = 'cancelled', escrow = 0, updated_at = ? "
                "WHERE id = ? AND status = 'open'",
                (now, order_id),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 订单状态已变化，请刷新后重试。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold + ? WHERE user_id = ?", (refund, uid)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 买家角色不存在，无法退还托管灵石。"
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[求购] 取消订单异常: {e}")
            return False, "❌ 取消求购订单失败，请稍后再试。"

        player.gold = max(0, int(buyer.gold or 0) + refund)
        return True, (
            f"✅ 求购订单 #{order_id} 已取消。\n"
            f"退还托管灵石：{refund:,}\n"
            f"（已成交部分不受影响，交易税不退还）"
        )
