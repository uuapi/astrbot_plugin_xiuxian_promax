# handlers/storage_ring_handler.py

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger
from astrbot.api.all import Plain
from ..data import DataBase
from ..core import StorageRingManager
from ..config_manager import ConfigManager
from ..models import Player
from .utils import player_required, extract_at_target, extract_command_args

CMD_STORAGE_RING = "储物戒"
CMD_STORE_ITEM = "存入"
CMD_RETRIEVE_ITEM = "取出"
CMD_UPGRADE_RING = "更换储物戒"
CMD_DISCARD_ITEM = "丢弃"
CMD_GIFT_ITEM = "赠予"
CMD_ACCEPT_GIFT = "接收"
CMD_REJECT_GIFT = "拒绝"
CMD_STORE_ALL = "存入所有"
CMD_RETRIEVE_ALL = "取出所有"
CMD_SEARCH_ITEM = "搜索物品"
CMD_VIEW_CATEGORY = "查看分类"

# 物品分类定义
ITEM_CATEGORIES = {
    "材料": ["灵草", "精铁", "玄铁", "星辰石", "灵石碎片", "灵兽毛皮", "灵兽内丹",
             "妖兽精血", "功法残页", "秘境精华", "天材地宝"],
    "装备": ["武器", "防具", "法器"],
    "功法": ["心法", "技能"],
    "其他": []
}

__all__ = ["StorageRingHandler"]


class StorageRingHandler:
    """储物戒系统处理器"""

    def __init__(self, db: DataBase, config_manager: ConfigManager):
        self.db = db
        self.config_manager = config_manager
        self.storage_ring_manager = StorageRingManager(db, config_manager)

    @player_required
    async def handle_storage_ring(self, player: Player, event: AstrMessageEvent):
        """显示储物戒信息"""
        display_name = event.get_sender_name()

        # 获取储物戒信息
        ring_info = self.storage_ring_manager.get_storage_ring_info(player)

        lines = [
            f"=== {display_name} 的储物戒 ===\n",
            f"【{ring_info['name']}】（{ring_info['rank']}）\n",
            f"{ring_info['description']}\n",
            f"\n容量：{ring_info['used']}/{ring_info['capacity']}格\n",
            "━━━━━━━━━━━━━━━\n",
        ]

        # 按分类显示存储的物品
        items = ring_info['items']
        if items:
            categorized = self._categorize_items(items)
            for category, cat_items in categorized.items():
                if cat_items:
                    lines.append(f"【{category}】\n")
                    for item_name, count in cat_items:
                        if count > 1:
                            lines.append(f"  · {item_name}×{count}\n")
                        else:
                            lines.append(f"  · {item_name}\n")
        else:
            lines.append("【存储物品】空\n")

        # 空间警告
        warning = self.storage_ring_manager.get_space_warning(player)
        if warning:
            lines.append(f"\n{warning}\n")

        lines.append(f"\n{'=' * 28}\n")
        lines.append(f"取出：{CMD_RETRIEVE_ITEM} 物品名 [数量]\n")
        lines.append(f"搜索：{CMD_SEARCH_ITEM} 关键词\n")
        lines.append(f"升级：{CMD_UPGRADE_RING} 储物戒名")

        text_msg = "".join(lines)

        # ===== 图片卡片：成功只发图，失败/关闭降级为纯文本 =====
        try:
            from ..utils.image_generator import render_card_async, card_enabled
            card_path = None
            if card_enabled("CARD_BAG"):
                enchant = ring_info.get("enchant", 0)
                rows = []
                for item_name, count in list(items.items())[:14]:
                    rows.append((item_name[:12], f"x{count}"))
                if not rows:
                    rows.append(("空空如也", "—"))
                card_path = await render_card_async(
                    "bag",
                    f"{display_name} 的储物戒",
                    f"【{ring_info['name']}】({ring_info['rank']})",
                    sections=[
                        {"name": "容量", "rows": [
                            ("容量", f"{ring_info['used']}/{ring_info['capacity']}"),
                            ("空间附魔", f"+{enchant}" if enchant else "无"),
                            ("剩余空间", f"{ring_info['available']}"),
                        ]},
                        {"name": "物品清单", "rows": rows},
                    ],
                    footer=f"共 {len(items)} 种物品 · /取出 物品名 [数量]",
                )
            if card_path:
                yield event.image_result(card_path)
            else:
                yield event.plain_result(text_msg)
        except Exception:
            yield event.plain_result(text_msg)

    @player_required
    async def handle_store_item(self, player: Player, event: AstrMessageEvent, args: str):
        """存入物品到储物戒 - 已禁用手动存入"""
        yield event.plain_result(
            "📦 储物戒说明：\n"
            "物品会在以下情况自动存入储物戒：\n"
            "  · 商店购买物品\n"
            "  · 历练/秘境获得物品\n"
            "  · Boss击杀掉落\n"
            "  · 悬赏任务奖励\n"
            "  · 卸下装备\n"
            "\n⚠️ 不支持手动存入物品"
        )

    @player_required
    async def handle_retrieve_item(self, player: Player, event: AstrMessageEvent, args: str):
        """从储物戒取出物品"""
        if not args or args.strip() == "":
            yield event.plain_result(
                f"请指定要取出的物品\n"
                f"用法：{CMD_RETRIEVE_ITEM} 物品名 [数量]\n"
                f"示例：{CMD_RETRIEVE_ITEM} 精铁 5"
            )
            return

        args = args.strip()
        parts = args.rsplit(" ", 1)

        # 解析物品名和数量
        if len(parts) == 2 and parts[1].isdigit():
            item_name = parts[0]
            count = int(parts[1])
        else:
            item_name = args
            count = 1

        if count <= 0:
            yield event.plain_result("数量必须大于0")
            return

        # 取出物品
        success, message = await self.storage_ring_manager.retrieve_item(player, item_name, count)

        if success:
            yield event.plain_result(f"✅ {message}")
        else:
            yield event.plain_result(f"❌ {message}")

    @player_required
    async def handle_discard_item(self, player: Player, event: AstrMessageEvent, args: str):
        """丢弃储物戒中的物品"""
        if not args or args.strip() == "":
            yield event.plain_result(
                f"请指定要丢弃的物品\n"
                f"用法：{CMD_DISCARD_ITEM} 物品名 [数量]\n"
                f"示例：{CMD_DISCARD_ITEM} 精铁 5\n"
                f"⚠️ 丢弃的物品将永久销毁！"
            )
            return

        args = args.strip()
        parts = args.rsplit(" ", 1)

        # 解析物品名和数量
        if len(parts) == 2 and parts[1].isdigit():
            item_name = parts[0]
            count = int(parts[1])
        else:
            item_name = args
            count = 1

        if count <= 0:
            yield event.plain_result("数量必须大于0")
            return

        # 丢弃物品
        success, message = await self.storage_ring_manager.discard_item(player, item_name, count)

        if success:
            yield event.plain_result(f"🗑️ {message}")
        else:
            yield event.plain_result(f"❌ {message}")

    @player_required
    async def handle_gift_item(self, player: Player, event: AstrMessageEvent, args: str):
        """赠予物品给其他玩家"""
        target_id = None
        item_name = None
        count = 1

        # 从消息链中提取 At 组件和 Plain 文本（跳过机器人与发送者自身）
        target_id = extract_at_target(event, args) or None
        text_parts = []
        message_chain = event.message_obj.message if hasattr(event, 'message_obj') and event.message_obj else []
        for comp in message_chain:
            if isinstance(comp, Plain):
                text_parts.append(comp.text)

        # 合并文本内容并移除命令前缀（若消息链无完整文本则回退到事件原始参数）
        text_content = "".join(text_parts).strip()
        if not text_content:
            text_content = extract_command_args(event, args, "赠予")
        for prefix in ["#赠予", "/赠予", "赠予"]:
            if text_content.startswith(prefix):
                text_content = text_content[len(prefix):].strip()
                break
        
        # 如果没有从At组件获取到target_id，尝试从文本解析纯数字QQ号
        if not target_id and text_content:
            parts = text_content.split(None, 1)
            if len(parts) >= 1:
                potential_id = parts[0].lstrip('@')
                if potential_id.isdigit() and len(potential_id) >= 5:
                    target_id = potential_id
                    text_content = parts[1].strip() if len(parts) > 1 else ""

        # 解析物品名和数量
        if text_content:
            parts = text_content.rsplit(" ", 1)
            if len(parts) == 2 and parts[1].isdigit():
                item_name = parts[0].strip()
                count = int(parts[1])
            else:
                item_name = text_content.strip()

        # 验证必要参数
        if not target_id:
            yield event.plain_result(
                f"请指定赠予对象\n"
                f"用法：{CMD_GIFT_ITEM} @某人 物品名 [数量]\n"
                f"或：{CMD_GIFT_ITEM} QQ号 物品名 [数量]\n"
                f"示例：{CMD_GIFT_ITEM} 123456789 精铁 5"
            )
            return

        if not item_name:
            yield event.plain_result("请指定要赠予的物品名称")
            return

        if count <= 0:
            yield event.plain_result("数量必须大于0")
            return

        # 检查物品是否在储物戒中
        if not self.storage_ring_manager.has_item(player, item_name, count):
            current = self.storage_ring_manager.get_item_count(player, item_name)
            if current == 0:
                yield event.plain_result(f"储物戒中没有【{item_name}】")
            else:
                yield event.plain_result(f"储物戒中【{item_name}】数量不足（当前：{current}个）")
            return

        target_player = await self.db.get_player_by_id(target_id)
        if not target_player:
            yield event.plain_result(f"目标玩家（QQ:{target_id}）尚未开始修仙")
            return

        if target_id == player.user_id:
            yield event.plain_result("不能赠予物品给自己")
            return

        # v3.52.8 修复(两步蒸发窗口)：扣物与建赠予单原子化——原实现 retrieve_item
        # 独立提交后，若建单前异常/崩溃，物品已扣但无赠予记录，永久蒸发。
        await self.db.begin_immediate()
        try:
            # 事务内重取最新数据（装饰器快照可能过期，整包写回会覆盖并发变更）
            fresh = await self.db.get_player_by_id(player.user_id)
            if fresh:
                player = fresh
            success, _ = await self.storage_ring_manager.retrieve_item(
                player, item_name, count, external_transaction=True)
            if not success:
                await self.db.conn.rollback()
                yield event.plain_result("赠予失败：无法取出物品")
                return

            # 存储待处理的赠予请求到数据库（commit=False：与扣物同事务）
            sender_name = event.get_sender_name()
            await self.db.ext.create_pending_gift(
                receiver_id=target_id,
                sender_id=player.user_id,
                sender_name=sender_name,
                item_name=item_name,
                count=count,
                expires_hours=24,  # 24小时后过期
                commit=False,
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        yield event.plain_result(
            f"📦 赠予请求已发送！\n"
            f"【{item_name}】x{count} → @{target_id}\n"
            f"等待对方确认...（24小时内有效）\n"
            f"对方可使用 {CMD_ACCEPT_GIFT} 接收或 {CMD_REJECT_GIFT} 拒绝"
        )

    @player_required
    async def handle_accept_gift(self, player: Player, event: AstrMessageEvent):
        """接收赠予的物品（带事务防并发）"""
        user_id = player.user_id

        # v3.25.5 修复：过期清理必须放在 BEGIN 之前（其内部 commit 会击穿外层事务，
        # 之后 DELETE 立即生效而 rollback 失效——store_item 失败时赠予物品蒸发）
        await self.db.ext.cleanup_expired_gifts()

        await self.db.begin_immediate()
        try:
            # 事务内重新获取请求（cleanup=False：清理已在事务外完成）
            gift = await self.db.ext.get_pending_gift(user_id, cleanup=False)
            if not gift:
                await self.db.conn.rollback()
                yield event.plain_result("你没有待接收的赠予物品")
                return

            item_name = gift["item_name"]
            count = gift["count"]
            sender_name = gift["sender_name"]
            gift_id = gift["id"]

            # 先删除请求记录，防止并发卡出多份
            cursor = await self.db.conn.execute("DELETE FROM pending_gifts WHERE id = ?", (gift_id,))
            if cursor.rowcount != 1:
                # 并发接收/拒绝下只有抢占到行的一方继续（v3.52.7：防物品复制）
                await self.db.conn.rollback()
                yield event.plain_result("该赠予请求已被处理")
                return

            # v3.52.7：事务内重取最新玩家数据——装饰器快照可能过期，
            # 旧快照整包写回会覆盖并发期间的其他背包变更
            player = await self.db.get_player_by_id(user_id) or player

            # 尝试存入
            success, message = await self.storage_ring_manager.store_item(player, item_name, count, external_transaction=True, silent=True)

            if success:
                # store_item(external_transaction=True) 只改内存，必须在事务内落库，否则物品只存在到下次重启
                await self.db.update_player_fields(
                    player.user_id, storage_ring_items=player.storage_ring_items, commit=False
                )
                await self.db.conn.commit()
                yield event.plain_result(
                    f"✅ 已接收来自【{sender_name}】的赠予！\n"
                    f"获得：【{item_name}】x{count}"
                )
            else:
                # 存入失败，回滚事务（这样 pending_gift 不会被删，物品还在）
                await self.db.conn.rollback()
                yield event.plain_result(f"❌ 接收失败：{message}\n请清理储物戒空间后再接收。")
                
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"接收赠予异常: {e}")
            yield event.plain_result("❌ 接收异常，请稍后再试。")

    @player_required
    async def handle_reject_gift(self, player: Player, event: AstrMessageEvent):
        """拒绝赠予的物品

        v3.52.7 修复(物品复制)：与接收相同的"先占行后返还"事务模式。
        原实现无事务无占行：读 gift → 返还 sender（独立提交）→ 删行，
        与 /接收 并发时同一赠予双方到账；返还后删行前崩溃则物品复制。
        """
        user_id = player.user_id

        # 过期清理放在 BEGIN 之前（内部 commit 会击穿外层事务）
        await self.db.ext.cleanup_expired_gifts()

        await self.db.begin_immediate()
        try:
            gift = await self.db.ext.get_pending_gift(user_id, cleanup=False)
            if not gift:
                await self.db.conn.rollback()
                yield event.plain_result("你没有待处理的赠予请求")
                return

            item_name = gift["item_name"]
            count = gift["count"]
            sender_id = gift["sender_id"]
            sender_name = gift["sender_name"]
            gift_id = gift["id"]

            # 先占行：并发接收/拒绝只有 rowcount=1 的一方继续
            cursor = await self.db.conn.execute("DELETE FROM pending_gifts WHERE id = ?", (gift_id,))
            if cursor.rowcount != 1:
                await self.db.conn.rollback()
                yield event.plain_result("该赠予请求已被处理")
                return

            sender_player = await self.db.get_player_by_id(sender_id)
            if sender_player:
                # 返还物品：挂在外层事务统一提交，失败即整体回滚（赠予仍在，可重试）
                ok, message = await self.storage_ring_manager.store_item(
                    sender_player, item_name, count, external_transaction=True, silent=True)
                if not ok:
                    await self.db.conn.rollback()
                    yield event.plain_result(f"❌ 返还失败：{message}\n请稍后再试")
                    return
                await self.db.update_player_fields(
                    sender_player.user_id,
                    storage_ring_items=sender_player.storage_ring_items,
                    commit=False
                )
            # 发送者已注销时物品随赠予销毁（与原实现语义一致）

            await self.db.conn.commit()
            yield event.plain_result(
                f"已拒绝来自【{sender_name}】的赠予\n"
                f"【{item_name}】x{count} 已返还"
            )
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"拒绝赠予异常: {e}")
            yield event.plain_result("❌ 拒绝异常，请稍后再试。")

    @player_required
    async def handle_upgrade_ring(self, player: Player, event: AstrMessageEvent, ring_name: str):
        """升级/更换储物戒"""
        if not ring_name or ring_name.strip() == "":
            # 显示可用的储物戒列表
            rings = self.storage_ring_manager.get_all_storage_rings()
            current_capacity = self.storage_ring_manager.get_ring_capacity(player.storage_ring)

            lines = [
                "=== 储物戒列表 ===\n",
                f"当前：【{player.storage_ring}】({current_capacity}格)\n",
                "━━━━━━━━━━━━━━━\n",
            ]

            for ring in rings:
                # 标记当前装备
                if ring["name"] == player.storage_ring:
                    marker = "✓ "
                elif ring["capacity"] <= current_capacity:
                    marker = "✗ "  # 容量不高于当前的
                else:
                    marker = "  "

                level_name = self.storage_ring_manager._format_required_level(ring["required_level_index"])
                lines.append(
                    f"{marker}【{ring['name']}】({ring['rank']})\n"
                    f"    容量：{ring['capacity']}格 | 需求：{level_name}\n"
                )

            lines.append(f"\n用法：{CMD_UPGRADE_RING} 储物戒名")
            lines.append("\n注：储物戒只能升级，不能卸下")

            yield event.plain_result("".join(lines))
            return

        ring_name = ring_name.strip()

        # 检查是否为储物戒类型
        ring_config = self.storage_ring_manager.get_storage_ring_config(ring_name)
        if not ring_config:
            yield event.plain_result(f"未找到储物戒：{ring_name}")
            return

        # 升级储物戒
        success, message = await self.storage_ring_manager.upgrade_ring(player, ring_name)

        if success:
            yield event.plain_result(f"✅ {message}")
        else:
            yield event.plain_result(f"❌ {message}")

    def _categorize_items(self, items: dict) -> dict:
        """将物品按分类整理
        v3.96.0：优先按配置类型归类（法器/武器/防具→装备，功法→功法，材料→材料，
        符箓/丹药→其他），未命中配置时再按关键词兜底，避免名称含材料词被误分。"""
        result = {cat: [] for cat in ITEM_CATEGORIES.keys()}
        type_to_category = {
            "weapon": "装备", "武器": "装备",
            "armor": "装备", "防具": "装备",
            "法器": "装备", "饰品": "装备",
            "technique": "功法", "功法": "功法", "心法": "功法", "main_technique": "功法",
            "material": "材料", "材料": "材料",
            "符箓": "其他", "talisman": "其他",
            "consumable": "其他", "丹药": "其他",
        }
        cm = getattr(self, "config_manager", None)

        for item_name, count in items.items():
            categorized = False
            item_config = {}
            if cm:
                item_config = (
                    cm.items_data.get(item_name)
                    or cm.weapons_data.get(item_name)
                    or cm.techniques_data.get(item_name)
                    or {}
                )
            if isinstance(item_config, dict):
                item_type = item_config.get("type", "")
                item_subtype = item_config.get("subtype", "")
                target_cat = type_to_category.get(item_type) or type_to_category.get(item_subtype)
                if target_cat:
                    result[target_cat].append((item_name, count))
                    categorized = True

            # 未命中配置类型时，按名称关键词兜底（兼容未收录/旧数据物品）
            if not categorized:
                for category, keywords in ITEM_CATEGORIES.items():
                    if category == "其他":
                        continue
                    for keyword in keywords:
                        if keyword in item_name or item_name in keyword:
                            result[category].append((item_name, count))
                            categorized = True
                            break
                    if categorized:
                        break

            if not categorized:
                result["其他"].append((item_name, count))

        # 移除空分类
        return {k: v for k, v in result.items() if v}

    @player_required
    async def handle_search_item(self, player: Player, event: AstrMessageEvent, keyword: str):
        """搜索储物戒中的物品"""
        if not keyword or keyword.strip() == "":
            yield event.plain_result(
                f"请指定搜索关键词\n"
                f"用法：{CMD_SEARCH_ITEM} 关键词\n"
                f"示例：{CMD_SEARCH_ITEM} 灵草"
            )
            return

        keyword = keyword.strip().lower()
        items = player.get_storage_ring_items()
        
        # 模糊搜索
        matched = []
        for item_name, count in items.items():
            if keyword in item_name.lower():
                matched.append((item_name, count))
        
        if not matched:
            yield event.plain_result(f"未找到包含「{keyword}」的物品")
            return
        
        lines = [f"=== 搜索结果：{keyword} ===\n"]
        for item_name, count in matched:
            lines.append(f"  · {item_name}×{count}\n")
        lines.append(f"\n共找到 {len(matched)} 种物品")
        
        yield event.plain_result("".join(lines))

    @player_required
    async def handle_store_all(self, player: Player, event: AstrMessageEvent, category: str = None):
        """批量存入物品（预留接口，实际物品来源需要其他系统配合）"""
        yield event.plain_result(
            "📦 批量存入功能说明：\n"
            "当前物品会在以下情况自动存入储物戒：\n"
            "  · 商店购买物品\n"
            "  · 历练/秘境获得物品\n"
            "  · Boss击杀掉落\n"
            "  · 悬赏任务奖励\n"
            "  · 卸下装备\n"
            "\n所有物品获取后会自动存入储物戒"
        )

    @player_required
    async def handle_retrieve_all(self, player: Player, event: AstrMessageEvent, category: str = None):
        """批量取出指定分类的物品
        v3.96.0：事务内重读最新储物戒并整批原子取出，任一步失败整体回滚。"""
        if not category or category.strip() == "":
            yield event.plain_result(
                f"请指定要取出的分类\n"
                f"用法：{CMD_RETRIEVE_ALL} 分类名\n"
                f"可用分类：材料、装备、功法、其他\n"
                f"示例：{CMD_RETRIEVE_ALL} 材料"
            )
            return
        
        category = category.strip()
        if category not in ITEM_CATEGORIES:
            yield event.plain_result(f"未知分类：{category}\n可用分类：材料、装备、功法、其他")
            return

        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                yield event.plain_result("❌ 玩家数据不存在，请重新踏入仙途。")
                return
            items = fresh.get_storage_ring_items()
            categorized = self._categorize_items(items)
            cat_items = categorized.get(category, [])
            if not cat_items:
                await self.db.conn.rollback()
                yield event.plain_result(f"储物戒中没有【{category}】类物品")
                return

            retrieved = []
            for item_name, count in cat_items:
                success, msg = await self.storage_ring_manager.retrieve_item(
                    fresh, item_name, count, external_transaction=True
                )
                if not success:
                    await self.db.conn.rollback()
                    yield event.plain_result(f"❌ 批量取出失败：{item_name}：{msg}")
                    return
                retrieved.append(f"{item_name}×{count}")
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        try:
            latest = await self.db.get_player_by_id(player.user_id) or fresh
            player.set_storage_ring_items(latest.get_storage_ring_items())
        except Exception:
            pass

        lines = [f"=== 批量取出【{category}】 ===\n", "✅ 已取出：\n"]
        for item in retrieved:
            lines.append(f"  · {item}\n")
        yield event.plain_result("".join(lines))
