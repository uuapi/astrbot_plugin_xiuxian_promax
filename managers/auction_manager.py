# managers/auction_manager.py
import time
from typing import Tuple
from astrbot.api import logger
from ..data import DataBase
from ..models import Player

__all__ = ["AuctionManager"]

class AuctionManager:
    """玩家交易坊市管理器"""
    
    TAX_RATE = 0.05 # 系统收取 5% 的交易税，用于回收灵石

    def __init__(self, db: DataBase, storage_ring_mgr, config_manager=None):
        self.db = db
        self.storage_ring_mgr = storage_ring_mgr
        self.config_manager = config_manager  # v3.24.2：供坊市列表解析物品功效

    async def list_item(self, player: Player, item_name: str, count: int, price: int) -> Tuple[bool, str]:
        """上架物品"""
        if count <= 0:
            return False, "❌ 上架数量必须大于 0。"
        if price <= 0:
            return False, "❌ 单价必须大于 0。"
        if price > 1_000_000_000 or price * count > 1_000_000_000_000:
            return False, "❌ 上架单价/总价过高（单价上限 10 亿灵石）。"
            
        # v3.56.0 修复：扣物与写坊市表放进同一事务（原实现先独立提交扣物再 INSERT，
        # 中途异常/并发会丢物或凭空多出上架记录）
        await self.db.begin_immediate()
        try:
            seller_fresh = await self.db.get_player_by_id(player.user_id)
            if not seller_fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家不存在或已被删除。"
            # 事务内按最新储物戒校验绑定与数量，避免过期快照误拒/误放行
            items_data = seller_fresh.get_storage_ring_items()
            item_info = items_data.get(item_name)
            if isinstance(item_info, dict) and item_info.get("bound"):
                await self.db.conn.rollback()
                return False, f"❌【{item_name}】是角色绑定物品，无法上架坊市交易！"
            if not self.storage_ring_mgr.has_item(seller_fresh, item_name, count):
                await self.db.conn.rollback()
                return False, f"❌ 你的储物戒中没有足够的【{item_name}】。"
            # 从储物戒扣除物品（事务内挂账，不单独提交）
            success, msg = await self.storage_ring_mgr.retrieve_item(
                seller_fresh, item_name, count, external_transaction=True
            )
            if not success:
                await self.db.conn.rollback()
                return False, f"❌ 扣除物品失败：{msg}"
            await self.db.update_player_fields(
                seller_fresh.user_id,
                storage_ring_items=seller_fresh.storage_ring_items,
                commit=False
            )
            # 写入坊市表
            now = int(time.time())
            await self.db.conn.execute(
                "INSERT INTO auction_items (seller_id, item_name, count, price, create_time) VALUES (?, ?, ?, ?, ?)",
                (player.user_id, item_name, count, price, now)
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"坊市上架异常: {e}")
            return False, "❌ 上架异常，已取消（物品未扣除），请稍后再试。"

        # 同步调用方快照（供后续飘字/日志使用）
        try:
            player.set_storage_ring_items(seller_fresh.get_storage_ring_items())
        except Exception:
            pass

        title_msg = ""
        try:
            from .title_hooks import TitleHooks
            title_msg = await TitleHooks(self.db).bump(player, "market_sell")
        except Exception:
            pass
        total = price * count
        return True, f"✅ 上架成功！\n物品：【{item_name}】x{count}\n单价：{price:,} 灵石\n总价：{total:,} 灵石{title_msg}"

    async def get_market_list(self) -> str:
        """查看坊市列表"""
        # 按最新上架的排在前面
        async with self.db.conn.execute("SELECT * FROM auction_items ORDER BY id DESC LIMIT 30") as cursor:
            items = [dict(r) for r in await cursor.fetchall()]

        if not items:
            return "🕊️ 坊市目前空空如也，快去上架第一件商品吧！"

        msg = ["🏪 玩家交易坊市 (最近30条)", "━━━━━━━━━━━━━━━"]
        for item in items:
            # 查询卖家名字
            seller = await self.db.get_player_by_id(item["seller_id"])
            seller_name = seller.user_name if seller and seller.user_name else item["seller_id"][:6]
            if seller and seller.title:
                seller_name = f"【{seller.title}】{seller_name}"

            total_price = item["price"] * item["count"]

            # 截断过长的物品名，防止群聊刷屏
            display_name = item['item_name'] if len(item['item_name']) <= 12 else item['item_name'][:12] + "..."

            msg.append(f"[{item['id']}] {display_name} x{item['count']}")
            # v3.24.2 补功效简述（按名查配置；查不到的物品不显示功效行）
            effect = ""
            if self.config_manager:
                try:
                    from ..core.shop_manager import ShopManager
                    helper = ShopManager(None, self.config_manager)
                    effect = helper.describe_item_by_name(item['item_name'])
                except Exception:
                    effect = ""
            if effect:
                msg.append(f"  └ 功效: {effect[:40]}")
            msg.append(f"  └ 总价: {total_price:,} 灵石 | 卖家: {seller_name}")

        msg.append("━━━━━━━━━━━━━━━")
        msg.append(f"💡 购买：/坊市购买 <编号> (系统收取 {self.TAX_RATE:.0%} 交易税)")
        msg.append("💡 上架：/坊市上架 <物品名> <数量> <单价>")
        msg.append("💡 下架：/坊市下架 <编号>")
        return "\n".join(msg)

    async def get_market_items(self, limit: int = 10) -> list:
        """获取最近上架的坊市条目（供图片卡片使用）"""
        async with self.db.conn.execute(
            "SELECT * FROM auction_items ORDER BY id DESC LIMIT ?", (limit,)
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def buy_item(self, buyer: Player, auction_id: int) -> Tuple[bool, str]:
        """购买物品（带事务与防并发处理）"""
        await self.db.begin_immediate()
        try:
            # 1. 检查商品是否存在
            async with self.db.conn.execute("SELECT * FROM auction_items WHERE id = ?", (auction_id,)) as cursor:
                row = await cursor.fetchone()
                if not row:
                    await self.db.conn.rollback()
                    return False, "❌ 该商品不存在或已被其他玩家买走。"
                item_data = dict(row)

            if item_data["seller_id"] == buyer.user_id:
                await self.db.conn.rollback()
                return False, "❌ 不能购买自己上架的物品，如需撤回请使用下架功能。"

            total_price = item_data["price"] * item_data["count"]

            # 卖家已删号时不得成交：否则买家扣款、商品删除却无人收款
            seller = await self.db.get_player_by_id(item_data["seller_id"])
            if not seller:
                await self.db.conn.rollback()
                return False, "❌ 卖家已不存在，交易已取消（灵石未扣除）。"

            # 2. 尝试存入买家储物戒（事务内重取买家：命令快照可能过期）
            buyer_fresh = await self.db.get_player_by_id(buyer.user_id)
            if not buyer_fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家不存在或已被删除。"
            if buyer_fresh.gold < total_price:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！\n需要 {total_price:,} 灵石，你只有 {buyer_fresh.gold:,} 灵石。"

            success, store_msg = await self.storage_ring_mgr.store_item(
                buyer_fresh, item_data["item_name"], item_data["count"],
                external_transaction=True, silent=True
            )
            if not success:
                await self.db.conn.rollback()
                return False, "❌ 购买失败：你的储物戒空间不足，请先清理背包。"

            # 3. 扣除买家灵石（v3.25.5：条件原子扣款，原快照整行回写并发下可双花/覆盖）
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (total_price, buyer.user_id, total_price)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 灵石不足！"

            # 4. 给卖家打款（扣除 5% 交易税；v3.25.5：原子加款，不再整行覆写）
            seller_income = int(total_price * (1 - self.TAX_RATE))
            await self.db.conn.execute(
                "UPDATE players SET gold = gold + ? WHERE user_id = ?",
                (seller_income, item_data["seller_id"])
            )

            # v3.52.7 修复(物品蒸发)：store_item(external_transaction=True) 只改内存对象，
            # 必须在同一事务内把买家背包写回数据库，否则扣款成交后物品凭空消失
            await self.db.update_player_fields(
                buyer.user_id, storage_ring_items=buyer_fresh.storage_ring_items, commit=False)

            # 5. 从坊市删除该记录
            await self.db.conn.execute("DELETE FROM auction_items WHERE id = ?", (auction_id,))
            await self.db.conn.commit()

            fresh_buyer = await self.db.get_player_by_id(buyer.user_id)
            if fresh_buyer:
                buyer.gold = fresh_buyer.gold
                buyer.storage_ring_items = fresh_buyer.storage_ring_items
            return True, f"✅ 购买成功！\n花费：{total_price:,} 灵石\n获得：【{item_data['item_name']}】x{item_data['count']}（已存入储物戒）"

        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"坊市购买异常: {e}")
            return False, "❌ 交易异常，已取消购买，请联系管理员。"

    async def cancel_item(self, player: Player, auction_id: int) -> Tuple[bool, str]:
        """下架物品"""
        await self.db.begin_immediate()
        try:
            async with self.db.conn.execute("SELECT * FROM auction_items WHERE id = ?", (auction_id,)) as cursor:
                row = await cursor.fetchone()
                if not row:
                    await self.db.conn.rollback()
                    return False, "❌ 该商品不存在或已被买走。"
                item_data = dict(row)

            if item_data["seller_id"] != player.user_id:
                await self.db.conn.rollback()
                return False, "❌ 只能下架自己上架的物品。"

            # v3.56.0 修复：事务内重取卖家，避免用装饰器旧快照整列写回储物戒（并发上架/收货会互相覆盖）
            seller_fresh = await self.db.get_player_by_id(player.user_id)
            if not seller_fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家不存在或已被删除。"

            # 退回储物戒
            success, msg = await self.storage_ring_mgr.store_item(
                seller_fresh, item_data["item_name"], item_data["count"], 
                external_transaction=True, silent=True
            )
            if not success:
                await self.db.conn.rollback()
                return False, "❌ 储物戒已满，无法下架退回物品。请清理背包后再试。"

            # v3.52.7 修复(下架蒸发)：同 buy_item，返还物品必须在本事务内落库
            await self.db.update_player_fields(
                seller_fresh.user_id, storage_ring_items=seller_fresh.storage_ring_items, commit=False)

            await self.db.conn.execute("DELETE FROM auction_items WHERE id = ?", (auction_id,))
            await self.db.conn.commit()
            try:
                player.set_storage_ring_items(seller_fresh.get_storage_ring_items())
            except Exception:
                pass
            
            return True, f"✅ 下架成功！\n【{item_data['item_name']}】x{item_data['count']} 已退回到你的储物戒。"
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"坊市下架异常: {e}")
            return False, "❌ 下架异常，请稍后再试。"