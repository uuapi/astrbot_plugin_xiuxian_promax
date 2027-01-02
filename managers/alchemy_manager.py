# managers/alchemy_manager.py
"""
炼丹系统管理器 - 处理炼丹、配方等逻辑（加入事务防并发）
"""

import json
import random
import time
from typing import Tuple, Dict, Optional, TYPE_CHECKING
from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["AlchemyManager"]

if TYPE_CHECKING:
    from ..config_manager import ConfigManager
    from ..core import StorageRingManager


class AlchemyManager:
    """炼丹系统管理器（防并发版）"""
    
    def __init__(self, db: DataBase, config_manager: "ConfigManager" = None, storage_ring_manager: "StorageRingManager" = None):
        self.db = db
        self.config_manager = config_manager
        self._social = None  # 懒加载 SocialManager（仙灵加成）
        self.storage_ring_manager = storage_ring_manager
        self.config = config_manager.alchemy_config if config_manager else {}
        
        raw_recipes = {}
        if config_manager and hasattr(config_manager, 'alchemy_recipes') and config_manager.alchemy_recipes:
            raw_recipes = config_manager.alchemy_recipes
        
        self.recipes = {}
        for recipe in raw_recipes.values():
            if isinstance(recipe, dict) and recipe.get("id"):
                recipe_id = int(recipe["id"])
                self.recipes[recipe_id] = self._normalize_recipe(recipe_id, recipe)
    
    def _normalize_recipe(self, recipe_id: int, recipe: Dict) -> Dict:
        """标准化配方字段，兼容不同格式的配置"""
        name = recipe.get("name", f"丹药{recipe_id}")
        
        desc = recipe.get("desc", None)
        if not desc and self.config_manager:
            pill_config = self._get_pill_config_by_name(name)
            if pill_config:
                desc = self._generate_pill_desc(pill_config)
        if not desc:
            desc = "丹药效果"
        
        return {
            "id": recipe.get("id", recipe_id),
            "name": name,
            "level_required": recipe.get("level_required", recipe.get("level", 0)),
            "materials": recipe.get("materials", recipe.get("cost", {})),
            "success_rate": recipe.get("success_rate", recipe.get("success", 50)),
            "desc": desc
        }
    
    def _generate_pill_desc(self, pill_config: Dict) -> str:
        """根据丹药配置生成描述"""
        rank = pill_config.get("rank", "")
        
        if pill_config.get("exp_gain"):
            return f"增加{pill_config['exp_gain']}修为（{rank}修为丹）"
        
        if pill_config.get("breakthrough_bonus"):
            bonus = int(pill_config["breakthrough_bonus"] * 100)
            return f"提升{bonus}%突破成功率（{rank}破境丹）"
        
        if pill_config.get("description"):
            return pill_config["description"]
        
        return f"{rank}丹药"
    
    def _get_pill_config_by_name(self, name: str) -> Optional[Dict]:
        """根据丹药名称获取配置"""
        if not self.config_manager:
            return None
        if hasattr(self.config_manager, 'exp_pills_data') and name in self.config_manager.exp_pills_data:
            return self.config_manager.exp_pills_data[name]
        if hasattr(self.config_manager, 'utility_pills_data') and name in self.config_manager.utility_pills_data:
            return self.config_manager.utility_pills_data[name]
        if hasattr(self.config_manager, 'pills_data') and name in self.config_manager.pills_data:
            return self.config_manager.pills_data[name]
        return None
    
    def _get_bonus_data(self, player: Player) -> dict:
        """安全读取玩家永久加成数据"""
        try:
            data = json.loads(player.permanent_bonus) if player.permanent_bonus else {}
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_furnace_level(self, player: Player) -> int:
        """丹炉等级（0-5），每级炼丹成功率 +3%"""
        return int(self._get_bonus_data(player).get("alchemy_furnace", 0))

    def get_furnace_bonus_rate(self, player: Player) -> int:
        """丹炉带来的成功率加成（百分点）"""
        return self.get_furnace_level(player) * 3

    async def get_available_recipes(self, user_id: str) -> Tuple[bool, str]:
        """列出丹药配方（v3.25.5 修复：原 handler 调用了不存在的方法，/丹药配方 必崩）"""
        player = await self.db.get_player_by_id(user_id)
        if not player:
            return False, "❌ 你还未踏入修仙之路！"

        if not self.recipes:
            return False, "❌ 暂无丹药配方，请联系管理员检查炼丹配置。"

        lines = ["📜【丹药配方】", "━━━━━━━━━━━━━━━"]
        usable, locked = [], []
        for recipe_id in sorted(self.recipes.keys()):
            r = self.recipes[recipe_id]
            (usable if player.level_index >= r["level_required"] else locked).append(r)

        if not usable:
            lines.append("（暂无当前境界可炼的丹药）")
        for r in usable:
            mats = "、".join(f"{m}×{c}" for m, c in r["materials"].items()) or "无"
            lines.append(
                f"[{r['id']}] {r['name']}（成功率{r['success_rate']}%）\n"
                f"  材料：{mats}\n"
                f"  效果：{r['desc']}"
            )
        if locked:
            names = "、".join(f"{r['name']}(需境界{r['level_required']})" for r in locked[:6])
            more = f" 等{len(locked)}种" if len(locked) > 6 else ""
            lines.append("━━━━━━━━━━━━━━━")
            lines.append(f"🔒 未解锁：{names}{more}")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 发送 /炼制丹药 <ID> 投料，/火候 <1-3> 掌控丹炉，再次 /炼制丹药 <ID> 开炉")
        return True, "\n".join(lines)

    async def upgrade_furnace(self, player: Player) -> Tuple[bool, str]:
        """升级丹炉（消耗灵石，等级越高越贵）—— 事务化防并发重复扣费/覆盖"""
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 未找到你的修仙档案。"
            level = self.get_furnace_level(fresh)
            if level >= 5:
                await self.db.conn.rollback()
                return False, "❌ 你的丹炉已达最高等级【五品玄天炉】。"
            cost = 20000 * (level + 1)
            if fresh.gold < cost:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！升级丹炉到 {level + 1} 级需要 {cost:,} 灵石。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (cost, player.user_id, cost)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！升级丹炉到 {level + 1} 级需要 {cost:,} 灵石。"
            data = self._get_bonus_data(fresh)
            data["alchemy_furnace"] = level + 1
            fresh.permanent_bonus = json.dumps(data, ensure_ascii=False)
            await self.db.update_player_fields(
                player.user_id, permanent_bonus=fresh.permanent_bonus, commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        fresh_after = await self.db.get_player_by_id(player.user_id)
        if fresh_after:
            player.gold = fresh_after.gold
            player.permanent_bonus = fresh_after.permanent_bonus
        else:
            player.gold = max(0, int(fresh.gold or 0) - cost)
            player.permanent_bonus = fresh.permanent_bonus

        furnace_names = ["凡铁炉", "青石炉", "紫金炉", "灵纹炉", "八卦炉", "五品玄天炉"]
        return True, (
            f"🔥 丹炉升级成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"{furnace_names[level]} → 【{furnace_names[level + 1]}】\n"
            f"炼丹成功率加成：+{level * 3}% → +{(level + 1) * 3}%\n"
            f"花费：{cost:,} 灵石"
        )

    # ===== 火候小游戏（v6.16）：投料后 3 分钟内选火候，影响成功率与极品概率 =====
    FIRE_STATE_PREFIX = "firecontrol_"
    FIRE_OPTIONS = {
        "1": {"label": "猛火急攻", "rate_bonus": -8, "perfect_bonus": 8,
              "desc": "孤注一掷！成功率-8%，但极品概率大增"},
        "2": {"label": "文火慢煨", "rate_bonus": 6, "perfect_bonus": -6,
              "desc": "稳中求进！成功率+6%，难出极品"},
        "3": {"label": "控火守中", "rate_bonus": 0, "perfect_bonus": 0,
              "desc": "不偏不倚，一切如常"},
    }

    async def start_fire_control(self, user_id: str, pill_id: int, recipe_name: str) -> Tuple[bool, str]:
        """投料后进入火候选择（3分钟内 /火候 <1-3>）"""
        import json as _json
        state = {
            "pill_id": pill_id,
            "recipe": recipe_name,
            "expire": int(time.time()) + 180,
        }
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            await self.db.ext.set_system_config(
                self.FIRE_STATE_PREFIX + user_id,
                _json.dumps(state, ensure_ascii=False),
                commit=False,
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        opts = "\n".join(
            f"  [{k}] {v['label']} —— {v['desc']}" for k, v in self.FIRE_OPTIONS.items()
        )
        return True, (
            f"🔥 药材入炉，丹火升腾！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"正在炼制【{recipe_name}】，请选择火候：\n"
            f"{opts}\n"
            f"━━━━━━━━━━━━━━━\n"
            f"💡 3分钟内发送 /火候 <编号> 掌控丹炉（超时按控火守中处理）"
        )

    async def pop_fire_state(self, user_id: str) -> Tuple[Optional[int], Optional[str]]:
        """取出火候状态（一次性），返回 (pill_id, choice)。无状态返回 (None, None)"""
        import json as _json
        key = self.FIRE_STATE_PREFIX + user_id
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return None, None
            raw = await self.db.ext.get_system_config(key)
            if not raw:
                await self.db.conn.rollback()
                return None, None
            await self.db.conn.execute(
                "UPDATE system_config SET value = '', updated_at = ? WHERE key = ?",
                (int(time.time()), key),
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        try:
            state = _json.loads(raw)
        except Exception:
            return None, None
        if not isinstance(state, dict):
            return None, None
        if int(time.time()) > int(state.get("expire", 0)):
            return state.get("pill_id"), "3"  # 超时视为守中
        return state.get("pill_id"), state.get("choice", "3")

    async def set_fire_choice(self, user_id: str, choice: str) -> Tuple[bool, str]:
        """玩家选择火候（事务内读改写，避免与开炉互相覆盖）"""
        import json as _json
        if choice not in self.FIRE_OPTIONS:
            return False, "❌ 请输入 1-3 的编号选择火候。"
        key = self.FIRE_STATE_PREFIX + user_id
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            raw = await self.db.ext.get_system_config(key)
            if not raw:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有正在炼制的丹药。先发送 /炼制丹药 <ID>。"
            try:
                state = _json.loads(raw)
            except Exception:
                await self.db.conn.rollback()
                return False, "❌ 火候数据异常，请重新 /炼制丹药 <ID>。"
            if not isinstance(state, dict):
                await self.db.conn.rollback()
                return False, "❌ 火候数据异常，请重新 /炼制丹药 <ID>。"
            now = int(time.time())
            if now > int(state.get("expire", 0)):
                await self.db.conn.execute(
                    "UPDATE system_config SET value = '', updated_at = ? WHERE key = ?",
                    (now, key),
                )
                await self.db.conn.commit()
                return False, "⌛ 炉火已熄（超时），请重新 /炼制丹药 <ID>。"
            state["choice"] = choice
            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, _json.dumps(state, ensure_ascii=False), now),
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        opt = self.FIRE_OPTIONS[choice]
        return True, f"🔥 你以「{opt['label']}」掌控丹炉！（{opt['desc']}）\n💡 现在发送 /炼制丹药 <同一ID> 开炉成丹！"

    async def peek_fire_state(self, user_id: str) -> Optional[Dict]:
        """查看当前火候状态（不消费），过期/不存在返回 None"""
        import json as _json
        raw = await self.db.ext.get_system_config(self.FIRE_STATE_PREFIX + user_id)
        if not raw:
            return None
        try:
            state = _json.loads(raw)
        except Exception:
            return None
        if not isinstance(state, dict) or int(time.time()) > int(state.get("expire", 0)):
            return None
        return state

    async def precheck_craft(self, user_id: str, pill_id: int) -> Tuple[bool, str]:
        """投料前校验（不消耗材料）：配方/境界/材料是否满足"""
        if pill_id not in self.recipes:
            return False, "❌ 无效的丹药ID！"
        player = await self.db.get_player_by_id(user_id)
        if not player:
            return False, "❌ 你还未踏入修仙之路！"
        recipe = self.recipes[pill_id]
        if player.level_index < recipe["level_required"]:
            return False, f"❌ 炼制{recipe['name']}需要达到境界等级 {recipe['level_required']}！"
        materials = recipe["materials"]
        missing = []
        required_gold = materials.get("灵石", 0)
        if player.gold < required_gold:
            missing.append(f"灵石（需要{required_gold}，拥有{player.gold}）")
        if self.storage_ring_manager:
            for material_name, required_count in materials.items():
                if material_name == "灵石":
                    continue
                have = self.storage_ring_manager.get_item_count(player, material_name)
                if have < required_count:
                    missing.append(f"{material_name}（需要{required_count}，拥有{have}）")
        if missing:
            return False, "❌ 材料不足！\n" + "\n".join(f"  · {m}" for m in missing)
        return True, recipe["name"]

    async def craft_pill(self, user_id: str, pill_id: int) -> Tuple[bool, str, Optional[Dict]]:
        """炼制丹药（加入事务防并发；含火候加成与极品判定）"""
        fire_key = self.FIRE_STATE_PREFIX + user_id
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            # 事务内重新获取玩家对象，确保数据是最新的
            player = await self.db.get_player_by_id(user_id)
            if not player:
                await self.db.conn.rollback()
                return False, "❌ 你还未踏入修仙之路！", None
            
            if pill_id not in self.recipes:
                await self.db.conn.rollback()
                return False, "❌ 无效的丹药ID！", None
            
            recipe = self.recipes[pill_id]
            
            if player.level_index < recipe["level_required"]:
                await self.db.conn.rollback()
                return False, f"❌ 炼制{recipe['name']}需要达到境界等级 {recipe['level_required']}！", None
            
            # 检查所有材料
            materials = recipe["materials"]
            missing_materials = []
            
            required_gold = materials.get("灵石", 0)
            if player.gold < required_gold:
                missing_materials.append(f"灵石（需要{required_gold}，拥有{player.gold}）")
            
            if self.storage_ring_manager:
                for material_name, required_count in materials.items():
                    if material_name == "灵石":
                        continue
                    current_count = self.storage_ring_manager.get_item_count(player, material_name)
                    if current_count < required_count:
                        missing_materials.append(f"{material_name}（需要{required_count}，拥有{current_count}）")
            
            if missing_materials:
                await self.db.conn.rollback()
                return False, "❌ 材料不足！\n" + "\n".join(f"  · {m}" for m in missing_materials), None

            # 校验通过后再读取并消费火候状态（同事务提交；材料不足回滚时保留火候）
            raw_fire = await self.db.ext.get_system_config(fire_key)
            fire_choice = "3"
            fire_matched = False
            if raw_fire:
                try:
                    fire_state = json.loads(raw_fire)
                    if isinstance(fire_state, dict):
                        try:
                            fire_pill_id_int = int(fire_state.get("pill_id"))
                        except (TypeError, ValueError):
                            fire_pill_id_int = None
                        fire_matched = fire_pill_id_int == int(pill_id)
                        if int(time.time()) > int(fire_state.get("expire", 0)):
                            fire_choice = "3"
                        else:
                            choice_val = str(fire_state.get("choice", "3") or "3")
                            fire_choice = choice_val if choice_val in self.FIRE_OPTIONS else "3"
                except Exception:
                    fire_matched = False
                await self.db.conn.execute(
                    "INSERT INTO system_config (key, value, updated_at) VALUES (?, '', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = '', updated_at = excluded.updated_at",
                    (fire_key, int(time.time())),
                )
            fire_cfg = self.FIRE_OPTIONS.get(fire_choice, self.FIRE_OPTIONS["3"]) if fire_matched else self.FIRE_OPTIONS["3"]
            
            # 扣除材料（灵石和储物戒物品）
            player.gold -= required_gold
            consumed_materials = []
            
            if self.storage_ring_manager:
                items = player.get_storage_ring_items()
                for material_name, required_count in materials.items():
                    if material_name == "灵石":
                        continue
                    if material_name in items and items[material_name] >= required_count:
                        if items[material_name] == required_count:
                            del items[material_name]
                        else:
                            items[material_name] -= required_count
                        consumed_materials.append(f"{material_name}×{required_count}")
                player.set_storage_ring_items(items)
            
            # 判定成功率（丹炉等级每级+3%；宗门炼丹房每级+2%）
            success_rate = recipe["success_rate"]
            level_bonus = (player.level_index - recipe["level_required"]) * 2
            furnace_bonus = self.get_furnace_bonus_rate(player)
            sect_bonus = 0
            try:
                if player.sect_id:
                    sect = await self.db.ext.get_sect_by_id(player.sect_id)
                    if sect:
                        sect_bonus = int(json.loads(getattr(sect, "buildings", "{}") or "{}").get("炼丹房", 0)) * 2
            except Exception:
                sect_bonus = 0
            # 仙灵道侣加成（青璃：炼丹+5%起）
            comp_bonus_pct = 0
            try:
                if self._social is None:
                    from .social_manager import SocialManager
                    self._social = SocialManager(self.db)
                comp_bonus_pct = int(await self._social.companion_bonus_async(user_id, "alchemy") * 100)
            except Exception:
                comp_bonus_pct = 0
            final_success_rate = min(95, max(5, success_rate + level_bonus + furnace_bonus + sect_bonus + comp_bonus_pct + fire_cfg["rate_bonus"]))
            is_success = random.randint(1, 100) <= final_success_rate
            # 极品判定：火候影响极品概率，极品丹效果x1.5（v3.25.5 修复：原代码在 is_success 赋值前引用，必触发 UnboundLocalError）
            perfect = (random.randint(1, 100) <= max(2, 10 + fire_cfg["perfect_bonus"])) if is_success else False
            
            # 构建消耗描述
            cost_lines = []
            if required_gold > 0:
                cost_lines.append(f"灵石 -{required_gold}")
            cost_lines.extend(consumed_materials)
            cost_str = "、".join(cost_lines) if cost_lines else "无"
            
            if is_success:
                # ===== 丹劫机制：高阶丹药出炉引来雷劫，需消耗引雷符抵消 =====
                tribulation_msg = ""
                pill_ruined = False
                if recipe["level_required"] >= 6 and random.randint(1, 100) <= 25:
                    # 事务内直接操作储物戒 JSON（retrieve_item 内部会开新事务，不能在此调用）
                    ring_items = player.get_storage_ring_items()
                    if self.storage_ring_manager and ring_items.get("引雷符", 0) >= 1:
                        if ring_items["引雷符"] <= 1:
                            del ring_items["引雷符"]
                        else:
                            ring_items["引雷符"] -= 1
                        player.set_storage_ring_items(ring_items)
                        tribulation_msg = ("\n⚡ 天降丹劫！你祭出【引雷符】引雷入体，"
                                           "雷光淬丹，丹药品质得以保全！（消耗引雷符x1）")
                    else:
                        pill_ruined = True
                        tribulation_msg = ("\n💥 天降丹劫！你没有【引雷符】护身，"
                                           "雷火焚炉，丹药在最后一刻化为灰烬...")
                # ============================================================

                if not pill_ruined:
                    # 炼制成功 - 存入丹药背包
                    # v3.18.4 数值平衡：一炉产出 3 份（极品 5 份）。此前 1 份产出使原料成本高于
                    # 商店同款售价（如炼气丹原料 100 vs 售价 50），炼丹在经济上永远亏本
                    pill_name = recipe["name"]
                    inventory = player.get_pills_inventory()
                    inventory[pill_name] = inventory.get(pill_name, 0) + (5 if perfect else 3)
                    player.set_pills_inventory(inventory)
                else:
                    pill_name = recipe["name"]

                # 原子扣灵石 + 字段级写回储物戒/丹药背包（commit=False，由外层事务统一提交）
                await self.db.add_player_gold(player.user_id, -required_gold, commit=False)
                await self.db.update_player_fields(
                    player.user_id,
                    storage_ring_items=player.storage_ring_items,
                    pills_inventory=player.pills_inventory,
                    commit=False
                )

                if pill_ruined:
                    msg = f"""
💔 丹劫毁丹
━━━━━━━━━━━━━━━

炼制【{recipe['name']}】本已成功，却引来天雷降劫...

消耗：{cost_str}
成功率：{final_success_rate}%
{tribulation_msg}

💡 高阶丹药请随身携带【引雷符】（百宝阁有售）
                    """.strip()

                    result_data = {
                        "success": False,
                        "pill_name": recipe["name"],
                        "cost": required_gold,
                        "materials_consumed": consumed_materials,
                        "tribulation": True
                    }
                    await self.db.conn.commit()
                    return True, msg, result_data

                perfect_note = ""
                if perfect:
                    perfect_note = "\n🌟 天时地利！此丹竟是【极品】！一炉多得两枚同款丹药"
                try:
                    from ..managers.flavor import flavor
                    perfect_note += flavor("craft_ok")
                except Exception:
                    pass
                # v3.57.2 修复：极品提示与背包 key 不一致——背包/服用指令使用基础名
                display_name = f"{pill_name}（极品）" if perfect else pill_name
                msg = f"""
🎉 炼丹成功！
━━━━━━━━━━━━━━━

你成功炼制了【{display_name}】！{perfect_note}
丹药已存入丹药背包

消耗：{cost_str}
成功率：{final_success_rate}%
火候：{fire_cfg['label']}
{tribulation_msg}

💡 使用 /服用丹药 {pill_name} 可服用此丹药
💡 使用 /丹药背包 查看所有丹药
                """.strip()

                result_data = {
                    "success": True,
                    "pill_name": pill_name,
                    "cost": required_gold,
                    "materials_consumed": consumed_materials,
                    "perfect": perfect
                }
            else:
                # 炼制失败 - 扣除材料（原子扣灵石 + 字段级写回储物戒）
                await self.db.add_player_gold(player.user_id, -required_gold, commit=False)
                await self.db.update_player_fields(
                    player.user_id,
                    storage_ring_items=player.storage_ring_items,
                    pills_inventory=player.pills_inventory,
                    commit=False
                )
                
                msg = f"""
💔 炼丹失败
━━━━━━━━━━━━━━━

炼制【{recipe['name']}】失败了...

材料已消耗
消耗：{cost_str}
成功率：{final_success_rate}%

再接再厉！
                """.strip()
                
                result_data = {
                    "success": False,
                    "pill_name": recipe["name"],
                    "cost": required_gold,
                    "materials_consumed": consumed_materials
                }
            
            await self.db.conn.commit()
            return True, msg, result_data
            
        except Exception:
            await self.db.conn.rollback()
            raise