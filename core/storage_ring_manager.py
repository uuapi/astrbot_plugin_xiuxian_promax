# core/storage_ring_manager.py

import json
from typing import TYPE_CHECKING, Optional, Tuple, List
from ..models import Player

__all__ = ["StorageRingManager"]

if TYPE_CHECKING:
    from ..data import DataBase
    from ..config_manager import ConfigManager


class StorageRingManager:
    """储物戒管理器 - 容量制（支持空间附魔扩容）"""

    PILL_TYPES = ["丹药"]

    ENCHANT_ITEM = "空间石"          # 附魔材料
    ENCHANT_BONUS_PER_STONE = 5      # 每颗空间石 +5 容量
    ENCHANT_MAX = 50                 # 附魔上限（+50 容量）

    def __init__(self, db: "DataBase", config_manager: "ConfigManager"):
        self.db = db
        self.config_manager = config_manager

    def get_storage_ring_config(self, ring_name: str) -> Optional[dict]:
        return self.config_manager.storage_rings_data.get(ring_name)

    def get_enchant_bonus(self, player: Player) -> int:
        """读取玩家的空间附魔加成容量（存于 permanent_bonus）"""
        try:
            data = json.loads(player.permanent_bonus) if player.permanent_bonus else {}
            return int(data.get("storage_enchant", 0))
        except Exception:
            return 0

    def get_total_capacity(self, player: Player) -> int:
        """戒指基础容量 + 空间附魔"""
        return self.get_ring_capacity(player.storage_ring) + self.get_enchant_bonus(player)

    async def enchant_ring(self, player: Player, stone_count: int = 1) -> Tuple[bool, str]:
        """空间附魔：消耗空间石永久扩充储物戒容量（事务化防并发双扣/覆盖）"""
        if stone_count <= 0:
            return False, "❌ 请输入有效的空间石数量。"
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            current_enchant = self.get_enchant_bonus(fresh)
            if current_enchant >= self.ENCHANT_MAX:
                await self.db.conn.rollback()
                return False, f"❌ 空间附魔已达上限（+{self.ENCHANT_MAX}容量）。"
            stones_usable = min(stone_count, (self.ENCHANT_MAX - current_enchant) // self.ENCHANT_BONUS_PER_STONE)
            if stones_usable <= 0:
                await self.db.conn.rollback()
                return False, f"❌ 剩余可附魔空间不足 {self.ENCHANT_BONUS_PER_STONE} 点，无法继续。"
            need = stones_usable
            if not self.has_item(fresh, self.ENCHANT_ITEM, need):
                have = self.get_item_count(fresh, self.ENCHANT_ITEM)
                await self.db.conn.rollback()
                return False, f"❌ 空间石不足（拥有 {have}，需要 {need}）。"
            success, msg = await self.retrieve_item(
                fresh, self.ENCHANT_ITEM, need, external_transaction=True
            )
            if not success:
                await self.db.conn.rollback()
                return False, f"❌ 扣除空间石失败：{msg}"
            try:
                data = json.loads(fresh.permanent_bonus) if fresh.permanent_bonus else {}
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            data["storage_enchant"] = current_enchant + need * self.ENCHANT_BONUS_PER_STONE
            fresh.permanent_bonus = json.dumps(data, ensure_ascii=False)
            await self.db.update_player_fields(
                player.user_id,
                permanent_bonus=fresh.permanent_bonus,
                storage_ring_items=fresh.storage_ring_items,
                commit=False,
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        player.permanent_bonus = fresh.permanent_bonus
        try:
            player.set_storage_ring_items(fresh.get_storage_ring_items())
        except Exception:
            pass
        return True, (
            f"✨ 空间附魔成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"消耗【{self.ENCHANT_ITEM}】x{need}\n"
            f"附魔容量：+{current_enchant} → +{data['storage_enchant']}\n"
            f"当前总容量：{self.get_total_capacity(player)} 格"
        )

    def get_ring_capacity(self, ring_name: str) -> int:
        config = self.get_storage_ring_config(ring_name)
        if config:
            return config.get("capacity", 20)
        return 20

    def _get_item_volume(self, item_name: str) -> int:
        """获取单个物品的容量体积（默认1）"""
        item_config = self.config_manager.items_data.get(item_name)
        if not item_config:
            item_config = self.config_manager.weapons_data.get(item_name)
            
        if item_config:
            vol = item_config.get("volume", item_config.get("weight", 1))
            return max(1, int(vol))
        return 1

    def get_used_slots(self, player: Player) -> int:
        """获取已使用的容量数"""
        items = player.get_storage_ring_items()
        used_volume = 0
        for item_name, count in items.items():
            used_volume += self._get_item_volume(item_name) * count
        return used_volume

    def get_available_slots(self, player: Player) -> int:
        """v6.20 储物戒改为无限空间（背包），容量仅作戒指品阶展示"""
        return 9999

    def get_space_warning(self, player: Player) -> Optional[str]:
        available = self.get_available_slots(player)
        capacity = self.get_total_capacity(player)
        used = self.get_used_slots(player)

        if available <= 0:
            return f"⚠️ 储物戒已满！({used}/{capacity}容量)"
        elif available <= capacity * 0.2:
            return f"⚠️ 储物戒空间不足！仅剩{available}容量({used}/{capacity}容量)"
        return None

    def is_pill(self, item_name: str) -> bool:
        return self.config_manager.is_pill(item_name)

    def can_store_item(self, item_name: str) -> Tuple[bool, str]:
        if self.is_pill(item_name):
            return False, f"【{item_name}】是丹药，不能存入储物戒（请使用丹药背包）"
        if item_name in self.config_manager.storage_rings_data:
            return False, f"【{item_name}】是储物戒，不能存入另一个储物戒"
        return True, ""

    async def store_item(self, player: Player, item_name: str, count: int = 1, silent: bool = False, external_transaction: bool = False) -> Tuple[bool, str]:
        # v3.52.7 纵深防御：manager 层拒绝非正数量（handler 层已钳制，此处兜底防内部调用方漏校验）
        try:
            count = int(count)
        except (TypeError, ValueError):
            return False, "物品数量必须是整数"
        if count <= 0:
            return False, "存入数量必须大于 0"

        can_store, reason = self.can_store_item(item_name)
        if not can_store:
            return False, reason

        orig_player = player  # 保留调用方对象引用，结束时同步物品，防止调用方后续用旧数据覆盖
        orig_items_json = getattr(orig_player, "storage_ring_items", None)
        if not external_transaction:
            await self.db.begin_immediate()
        try:
            if not external_transaction:
                fresh_player = await self.db.get_player_by_id(player.user_id)
                if not fresh_player:
                    await self.db.conn.rollback()
                    return False, "玩家不存在或已被删除"
                player = fresh_player

            items = player.get_storage_ring_items()
            if not isinstance(items, dict):
                items = {}

            # v6.20 无限空间：不再因容量拒绝入库（容量校验变量已随该改动废弃）

            items[item_name] = int(items.get(item_name, 0) or 0) + count
            player.set_storage_ring_items(items)

            capacity = self.get_total_capacity(player)
            used = self.get_used_slots(player)
            warning = None if silent else self.get_space_warning(player)

            if not external_transaction:
                # v3.98.0：先算完容量/警告再落库提交，避免提交后异常留下半完成状态
                await self.db.update_player_fields(
                    player.user_id, storage_ring_items=player.storage_ring_items, commit=False
                )
                await self.db.conn.commit()
            orig_player.set_storage_ring_items(items)  # 提交后（或外层事务内）同步调用方对象

            if silent:
                return True, ""

            msg = f"已将【{item_name}】x{count} 存入储物戒（{used}/{capacity}容量）"
            if warning:
                msg += f"\n{warning}"
            return True, msg
        except Exception:
            if not external_transaction:
                await self.db.conn.rollback()
            elif orig_items_json is not None:
                try:
                    orig_player.storage_ring_items = orig_items_json
                except Exception:
                    pass
            raise

    async def retrieve_item(self, player: Player, item_name: str, count: int = 1, external_transaction: bool = False) -> Tuple[bool, str]:
        # v3.52.7 纵深防御：负数/0 数量会"越取越多"（current - count 反向增加）
        try:
            count = int(count)
        except (TypeError, ValueError):
            return False, "物品数量必须是整数"
        if count <= 0:
            return False, "取出数量必须大于 0"

        orig_player = player  # 同步调用方对象，防止其后续 update_player 回滚本次取出
        orig_items_json = getattr(orig_player, "storage_ring_items", None)
        # v3.52.8：新增 external_transaction 模式（与 store_item 对齐）——调用方事务内
        # 挂账不提交，由调用方统一 commit/rollback；业务失败时也不回滚外层事务
        if not external_transaction:
            await self.db.begin_immediate()
        try:
            player = await self.db.get_player_by_id(player.user_id)
            if not player:
                if not external_transaction:
                    await self.db.conn.rollback()
                return False, "玩家数据不存在，请重新踏入仙途"
            items = player.get_storage_ring_items()
            if not isinstance(items, dict):
                items = {}

            if item_name not in items:
                if not external_transaction:
                    await self.db.conn.rollback()
                return False, f"储物戒中没有【{item_name}】"

            current_count = items[item_name]
            if count > current_count:
                if not external_transaction:
                    await self.db.conn.rollback()
                return False, f"储物戒中【{item_name}】数量不足（当前：{current_count}个）"

            if count >= current_count:
                del items[item_name]
            else:
                items[item_name] = current_count - count

            player.set_storage_ring_items(items)
            capacity = self.get_ring_capacity(player.storage_ring)
            used = self.get_used_slots(player)

            # v3.98.0：事务内单次提交，提交前异常可完整回滚且不污染调用方内存快照
            await self.db.update_player_fields(
                player.user_id, storage_ring_items=player.storage_ring_items, commit=False
            )
            if not external_transaction:
                await self.db.conn.commit()
            orig_player.set_storage_ring_items(items)

            return True, f"已从储物戒取出【{item_name}】x{count}（{used}/{capacity}容量）"
        except Exception:
            if not external_transaction:
                await self.db.conn.rollback()
            elif orig_items_json is not None:
                try:
                    orig_player.storage_ring_items = orig_items_json
                except Exception:
                    pass
            raise

    async def discard_item(self, player: Player, item_name: str, count: int = 1) -> Tuple[bool, str]:
        # v3.52.7 纵深防御：同 retrieve_item，拒绝非正数量
        try:
            count = int(count)
        except (TypeError, ValueError):
            return False, "物品数量必须是整数"
        if count <= 0:
            return False, "丢弃数量必须大于 0"

        orig_player = player  # 同步调用方对象，防止其后续 update_player 回滚本次丢弃
        await self.db.begin_immediate()
        try:
            player = await self.db.get_player_by_id(player.user_id)
            if not player:
                await self.db.conn.rollback()
                return False, "玩家数据不存在，请重新踏入仙途"
            items = player.get_storage_ring_items()
            if not isinstance(items, dict):
                items = {}

            if item_name not in items:
                await self.db.conn.rollback()
                return False, f"储物戒中没有【{item_name}】"

            current_count = items[item_name]
            if count > current_count:
                await self.db.conn.rollback()
                return False, f"储物戒中【{item_name}】数量不足（当前：{current_count}个）"

            if count >= current_count:
                del items[item_name]
                discard_count = current_count
            else:
                items[item_name] = current_count - count
                discard_count = count

            player.set_storage_ring_items(items)
            capacity = self.get_ring_capacity(player.storage_ring)
            used = self.get_used_slots(player)

            # v3.98.0：容量计算在提交前完成，异常整体回滚且不污染调用方
            await self.db.update_player_fields(
                player.user_id, storage_ring_items=player.storage_ring_items, commit=False
            )
            await self.db.conn.commit()
            orig_player.set_storage_ring_items(items)

            return True, f"已丢弃【{item_name}】x{discard_count}（{used}/{capacity}容量）"
        except Exception:
            await self.db.conn.rollback()
            raise

    def check_upgrade_requirement(self, player: Player, new_ring_name: str) -> Tuple[bool, str]:
        ring_config = self.get_storage_ring_config(new_ring_name)
        if not ring_config:
            return False, f"【{new_ring_name}】不是储物戒类型的物品"
        if ring_config.get("type") != "storage_ring":
            return False, f"【{new_ring_name}】不是储物戒类型的物品"

        required_level = ring_config.get("required_level_index", 0)
        if player.level_index < required_level:
            level_name = self._format_required_level(required_level)
            # 列出当前可更换的储物戒
            better = []
            for name, cfg in (self.config_manager.storage_rings_data or {}).items():
                c_req = cfg.get("required_level_index", 0)
                c_cap = cfg.get("capacity", 20)
                if player.level_index >= c_req and c_cap > self.get_ring_capacity(player.storage_ring):
                    better.append(f"【{name}】({cfg.get('rank', '')} · {c_cap}格)")
            better_text = "\n".join(f"  · {b}" for b in better[:6]) if better else "  · 暂无（先提升境界）"
            return False, (
                f"❌ 境界不足，无法更换！\n"
                f"━━━━━━━━━━━━━━━\n"
                f"【{new_ring_name}】（{ring_config.get('rank', '')}）需要达到【{level_name}】（境界等级 {required_level}）\n"
                f"你当前境界等级：{player.level_index}（还差 {required_level - player.level_index} 级）\n"
                f"━━━━━━━━━━━━━━━\n"
                f"✅ 你当前可更换的储物戒：\n{better_text}"
            )

        current_capacity = self.get_ring_capacity(player.storage_ring)
        new_capacity = ring_config.get("capacity", 20)
        if new_capacity <= current_capacity:
            return False, f"【{new_ring_name}】容量（{new_capacity}）不高于当前储物戒（{current_capacity}），无法替换"
        return True, ""

    def _format_required_level(self, level_index: int) -> str:
        names = []
        if 0 <= level_index < len(self.config_manager.level_data):
            name = self.config_manager.level_data[level_index].get("level_name", "")
            if name:
                names.append(name)
        if 0 <= level_index < len(self.config_manager.body_level_data):
            name = self.config_manager.body_level_data[level_index].get("level_name", "")
            if name and name not in names:
                names.append(name)
        if not names:
            return f"境界{level_index}"
        return " / ".join(names)

    async def upgrade_ring(self, player: Player, new_ring_name: str) -> Tuple[bool, str]:
        # v3.98.0：事务内重读最新玩家并复核境界/容量，防止并发重复扣款升级同一戒指
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"

            can_upgrade, error_msg = self.check_upgrade_requirement(fresh, new_ring_name)
            if not can_upgrade:
                await self.db.conn.rollback()
                return False, error_msg

            ring_config = self.get_storage_ring_config(new_ring_name)
            old_ring = fresh.storage_ring
            old_capacity = self.get_ring_capacity(old_ring)
            new_capacity = ring_config.get("capacity", 20)

            price = int(ring_config.get("price", 0) or 0)
            # 条件原子扣款并写字段（单语句）：余额不足时安全失败
            spent = await self.db.spend_player_gold_for_fields(
                player.user_id, price, commit=False, storage_ring=new_ring_name
            )
            if not spent:
                await self.db.conn.rollback()
                if price > 0:
                    return False, f"❌ 灵石不足！\n【{new_ring_name}】需要 {price:,} 灵石"
                return False, "储物戒升级失败，请稍后再试。"

            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        latest = await self.db.get_player_by_id(player.user_id) or fresh
        player.gold = int(latest.gold or 0)
        player.storage_ring = latest.storage_ring

        cost_msg = f"\n消耗灵石：{price:,}" if price > 0 else ""
        return True, (
            f"储物戒升级成功！\n"
            f"【{old_ring}】({old_capacity}容量) → 【{new_ring_name}】({new_capacity}容量)\n"
            f"品级：{ring_config.get('rank', '未知')}{cost_msg}"
        )

    def get_storage_ring_info(self, player: Player) -> dict:
        ring_config = self.get_storage_ring_config(player.storage_ring) or {}
        items = player.get_storage_ring_items()
        enchant = self.get_enchant_bonus(player)
        capacity = self.get_ring_capacity(player.storage_ring) + enchant
        used = self.get_used_slots(player)

        return {
            "name": player.storage_ring,
            "rank": ring_config.get("rank", "未知"),
            "description": ring_config.get("description", ""),
            "capacity": capacity,
            "used": used,
            "available": capacity - used,
            "enchant": enchant,
            "items": items
        }

    def get_all_storage_rings(self) -> List[dict]:
        rings = []
        for name, config in self.config_manager.storage_rings_data.items():
            rings.append({
                "name": name,
                "rank": config.get("rank", ""),
                "capacity": config.get("capacity", 20),
                "required_level_index": config.get("required_level_index", 0),
                "price": config.get("price", 0),
                "description": config.get("description", "")
            })
        rings.sort(key=lambda x: x["capacity"])
        return rings

    def get_item_count(self, player: Player, item_name: str) -> int:
        items = player.get_storage_ring_items()
        return items.get(item_name, 0)

    def has_item(self, player: Player, item_name: str, count: int = 1) -> bool:
        return self.get_item_count(player, item_name) >= count