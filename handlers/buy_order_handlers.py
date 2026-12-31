# handlers/buy_order_handlers.py
from astrbot.api.event import AstrMessageEvent

from ..data import DataBase
from ..managers.buy_order_manager import BuyOrderManager
from ..models import Player
from .utils import player_required

__all__ = ["BuyOrderHandlers"]


class BuyOrderHandlers:
    """玩家求购订单簿指令处理器（单指令 /求购 多子命令）"""

    USAGE = (
        "📜 玩家求购订单簿用法\n"
        "━━━━━━━━━━━━━━━\n"
        "/求购 [物品名]（查看进行中的求购订单）\n"
        "/求购 发布 <物品名> <数量> <单价>（预扣灵石托管）\n"
        "/求购 接单 <编号> [数量]（出售储物戒物品，扣 5% 税）\n"
        "/求购 取消 <编号>（退还剩余托管灵石）\n"
        "/求购 我的（查看我发布的订单）\n"
        "💡 示例：/求购 发布 洗练石 5 1000"
    )

    def __init__(self, db: DataBase, buy_order_mgr: BuyOrderManager):
        self.db = db
        self.buy_order_mgr = buy_order_mgr

    @player_required
    async def handle_order(self, player: Player, event: AstrMessageEvent, args: str = ""):
        args = (args or "").strip()
        if not args or args in ("查看", "列表"):
            yield event.plain_result(await self.buy_order_mgr.get_board_text())
            return

        parts = args.split(maxsplit=1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub == "查看":
            yield event.plain_result(await self.buy_order_mgr.get_board_text(rest or None))
            return

        if sub == "发布":
            if not rest:
                yield event.plain_result("❌ 参数不足！用法：/求购 发布 <物品名> <数量> <单价>\n示例：/求购 发布 洗练石 5 1000")
                return
            seg = rest.rsplit(None, 2)
            if len(seg) < 3:
                yield event.plain_result("❌ 参数不足！请确保包含：物品名、数量、单价。\n示例：/求购 发布 洗练石 5 1000")
                return
            item_name = seg[0].strip()
            try:
                quantity = int(seg[1])
                unit_price = int(seg[2])
            except ValueError:
                yield event.plain_result("❌ 数量和单价必须是纯数字！\n示例：/求购 发布 洗练石 5 1000")
                return
            _ok, msg = await self.buy_order_mgr.create_order(player, item_name, quantity, unit_price)
            yield event.plain_result(msg)
            return

        if sub == "接单":
            if not rest:
                yield event.plain_result("❌ 请指定订单编号。用法：/求购 接单 <编号> [数量]")
                return
            seg = rest.split()
            if not seg[0].isdigit():
                yield event.plain_result("❌ 订单编号必须是纯数字。用法：/求购 接单 <编号> [数量]")
                return
            order_id = int(seg[0])
            quantity = None
            if len(seg) > 1:
                if not seg[1].isdigit():
                    yield event.plain_result("❌ 成交数量必须是纯数字。用法：/求购 接单 <编号> [数量]")
                    return
                quantity = int(seg[1])
            _ok, msg = await self.buy_order_mgr.fill_order(player, order_id, quantity)
            yield event.plain_result(msg)
            return

        if sub == "取消":
            if not rest or not rest.strip().isdigit():
                yield event.plain_result("❌ 请指定正确的订单编号。用法：/求购 取消 <编号>")
                return
            _ok, msg = await self.buy_order_mgr.cancel_order(player, int(rest.strip()))
            yield event.plain_result(msg)
            return

        if sub == "我的":
            yield event.plain_result(await self.buy_order_mgr.get_my_orders_text(player))
            return

        yield event.plain_result(await self.buy_order_mgr.get_board_text(args))
