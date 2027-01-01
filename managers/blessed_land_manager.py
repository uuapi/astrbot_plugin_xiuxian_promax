# managers/blessed_land_manager.py
"""洞天福地系统管理器"""
import time
import json
from typing import Tuple, Optional, Dict
from ..data import DataBase
from ..models import Player

__all__ = ["BlessedLandManager"]

# 洞天装修家具配置：效果分别为 闭关加成 / 喂养折扣 / 洞天产出加成
FURNITURES: Dict[str, dict] = {
    "聚灵蒲团": {"price": 20000, "desc": "打坐修炼效率+5%（闭关收益）", "effect": "cultivation"},
    "灵兽窝":   {"price": 30000, "desc": "喂养灵兽消耗-20%", "effect": "pet_feed"},
    "灵泉假山": {"price": 50000, "desc": "洞天灵石产出+10%", "effect": "income"},
}

# 洞天配置
BLESSED_LANDS = {
    1: {"name": "小洞天", "price": 10000, "exp_bonus": 0.05, "gold_per_hour": 100, "max_level": 5, "max_exp_per_hour": 5000},
    2: {"name": "中洞天", "price": 30000, "exp_bonus": 0.10, "gold_per_hour": 500, "max_level": 10, "max_exp_per_hour": 15000},
    3: {"name": "大洞天", "price": 80000, "exp_bonus": 0.20, "gold_per_hour": 2000, "max_level": 15, "max_exp_per_hour": 30000},
    4: {"name": "福地", "price": 200000, "exp_bonus": 0.30, "gold_per_hour": 5000, "max_level": 20, "max_exp_per_hour": 50000},
    5: {"name": "洞天福地", "price": 500000, "exp_bonus": 0.50, "gold_per_hour": 10000, "max_level": 30, "max_exp_per_hour": 100000},
}


class BlessedLandManager:
    """洞天福地管理器"""
    
    def __init__(self, db: DataBase):
        self.db = db
    
    async def get_user_blessed_land(self, user_id: str) -> Optional[Dict]:
        """获取用户洞天信息"""
        async with self.db.conn.execute(
            "SELECT * FROM blessed_lands WHERE user_id = ?",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                data = dict(row)
                try:
                    data["furniture_list"] = json.loads(data.get("furniture") or "[]")
                except Exception:
                    data["furniture_list"] = []
                return data
            return None

    def has_furniture(self, land: Optional[Dict], name: str) -> bool:
        """判断洞天是否已放置某家具"""
        return bool(land) and name in (land.get("furniture_list") or [])

    async def buy_furniture(self, player: Player, name: str) -> Tuple[bool, str]:
        """购买并放置洞天家具"""
        config = FURNITURES.get(name)
        if not config:
            available = "\n".join(f"  · {n}（{c['price']:,}灵石）：{c['desc']}" for n, c in FURNITURES.items())
            return False, (
                "🛋️ 洞天装修\n"
                "━━━━━━━━━━━━━━━\n"
                f"{available}\n"
                "━━━━━━━━━━━━━━━\n"
                "💡 用法：/洞天装修 <家具名>"
            )

        land = await self.get_user_blessed_land(player.user_id)
        if not land:
            return False, "❌ 你还没有洞天！先使用 /购买洞天 1。"

        if self.has_furniture(land, name):
            return False, f"❌ 你的洞天已经放置了【{name}】。"

        price = config["price"]

        # 扣款与写家具放进同一事务并在事务内重读最新家具列表
        # （原实现先扣款、后整段覆写家具列表，并发可重复购买同一家具或丢失对方的购买）
        fresh = None
        await self.db.begin_immediate()
        try:
            land = await self.get_user_blessed_land(player.user_id)
            if not land:
                await self.db.conn.rollback()
                return False, "❌ 你还没有洞天！先使用 /购买洞天 1。"
            if self.has_furniture(land, name):
                await self.db.conn.rollback()
                return False, f"❌ 你的洞天已经放置了【{name}】。"
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (price, player.user_id, price)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！【{name}】需要 {price:,} 灵石。"
            furniture = land.get("furniture_list") or []
            furniture.append(name)
            await self.db.conn.execute(
                "UPDATE blessed_lands SET furniture = ? WHERE user_id = ?",
                (json.dumps(furniture, ensure_ascii=False), player.user_id)
            )
            await self.db.conn.commit()
            player.gold = max(0, int(fresh.gold or 0) - price)
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, (
            f"🛋️ 装修成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"【{name}】已放置于你的洞天\n"
            f"效果：{config['desc']}\n"
            f"花费：{price:,} 灵石"
        )
    
    async def purchase_blessed_land(self, player: Player, land_type: int) -> Tuple[bool, str]:
        """购买洞天"""
        # 限制只能购买小洞天
        if land_type != 1:
            return False, "❌ 初始只能购买小洞天，通过进阶系统提升洞天品质。"
        
        if land_type not in BLESSED_LANDS:
            return False, "❌ 无效的洞天类型。"
        
        # 检查是否已有洞天
        existing = await self.get_user_blessed_land(player.user_id)
        if existing:
            return False, f"❌ 你已拥有【{existing['land_name']}】，请先升级而非重新购买。"
        
        land_config = BLESSED_LANDS[land_type]
        price = land_config["price"]

        # 扣款与 INSERT 放进同一事务（原实现先占坑提交再扣款，且失败回滚依赖
        # 后续 DELETE；并发购买/中途异常都可能留下无主洞天或白扣灵石）
        fresh = None
        await self.db.begin_immediate()
        try:
            if await self.get_user_blessed_land(player.user_id):
                await self.db.conn.rollback()
                return False, "❌ 你已拥有洞天，请先升级而非重新购买。"
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (price, player.user_id, price)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！购买{land_config['name']}需要 {price:,} 灵石。"
            try:
                await self.db.conn.execute(
                    """
                    INSERT INTO blessed_lands (user_id, land_type, land_name, level, exp_bonus,
                                               gold_per_hour, last_collect_time)
                    VALUES (?, ?, ?, 1, ?, ?, ?)
                    """,
                    (player.user_id, land_type, land_config["name"], land_config["exp_bonus"],
                     land_config["gold_per_hour"], int(time.time()))
                )
            except Exception as e:
                await self.db.conn.rollback()
                if "UNIQUE" in str(e):
                    return False, "❌ 你已拥有洞天，请先升级而非重新购买。"
                raise
            await self.db.conn.commit()
            player.gold = max(0, int(fresh.gold or 0) - price)
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, (
            f"✨ 恭喜获得【{land_config['name']}】！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"修炼加成：+{land_config['exp_bonus']:.0%}\n"
            f"每小时产出：{land_config['gold_per_hour']} 灵石\n"
            f"━━━━━━━━━━━━━━━\n"
            f"使用 /洞天收取 领取产出\n"
            f"💡 当小洞天达到5级时，可使用 /进阶洞天 2 提升到中洞天"
        )
    
    async def upgrade_blessed_land(self, player: Player) -> Tuple[bool, str]:
        """升级洞天"""
        land = await self.get_user_blessed_land(player.user_id)
        if not land:
            return False, "❌ 你还没有洞天！使用 /购买洞天 <类型> 获取。"
        
        land_type = land["land_type"]
        current_level = land["level"]
        config = BLESSED_LANDS.get(land_type, BLESSED_LANDS[1])
        
        if current_level >= config["max_level"]:
            return False, f"❌ 你的{land['land_name']}已达最高等级 {config['max_level']}！"
        
        # 升级费用：使用固定每级费用，更线性增长
        # 小洞天：每级 1000，中洞天：每级 2000，大洞天：每级 3000，福地：每级 4000，洞天福地：每级 3000
        level_cost_map = {
            1: 1000,  # 小洞天
            2: 2000,  # 中洞天
            3: 3000,  # 大洞天
            4: 5000,  # 福地
            5: 10000   # 洞天福地
        }
        upgrade_cost = level_cost_map.get(land_type, 1000)

        # 事务内重读洞天等级并条件扣款 + 按旧等级更新
        # （原实现扣款与更新分离，并发升级会重复扣款只升一级或整行覆盖）
        await self.db.begin_immediate()
        try:
            land = await self.get_user_blessed_land(player.user_id)
            if not land:
                await self.db.conn.rollback()
                return False, "❌ 你还没有洞天！使用 /购买洞天 <类型> 获取。"
            land_type = land["land_type"]
            current_level = land["level"]
            config = BLESSED_LANDS.get(land_type, BLESSED_LANDS[1])
            if current_level >= config["max_level"]:
                await self.db.conn.rollback()
                return False, f"❌ 你的{land['land_name']}已达最高等级 {config['max_level']}！"
            upgrade_cost = level_cost_map.get(land_type, 1000)
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (upgrade_cost, player.user_id, upgrade_cost)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！升级需要 {upgrade_cost:,} 灵石（当前持有 {fresh.gold:,}）。"

            new_level = current_level + 1
            new_exp_bonus = config["exp_bonus"] * (1 + new_level * 0.1)
            new_gold_per_hour = int(config["gold_per_hour"] * (1 + new_level * 0.15))
            upd = await self.db.conn.execute(
                """
                UPDATE blessed_lands SET level = ?, exp_bonus = ?, gold_per_hour = ?
                WHERE user_id = ? AND level = ?
                """,
                (new_level, new_exp_bonus, new_gold_per_hour, player.user_id, current_level)
            )
            if upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 洞天升级冲突，请重试。"
            await self.db.conn.commit()
            player.gold = max(0, int(fresh.gold or 0) - upgrade_cost)
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, (
            f"🎉 {land['land_name']}升级到 Lv.{new_level}！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"修炼加成：+{new_exp_bonus:.1%}\n"
            f"每小时产出：{new_gold_per_hour} 灵石\n"
            f"花费：{upgrade_cost:,} 灵石"
        )
    
    async def collect_income(self, player: Player) -> Tuple[bool, str]:
        """收取洞天产出（事务内重读洞天/玩家最新修为与护盾状态，防过期快照）"""
        caller = player
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            land = await self.get_user_blessed_land(caller.user_id)
            if not land:
                await self.db.conn.rollback()
                return False, "❌ 你还没有洞天！"

            last_collect = int(land["last_collect_time"] or 0)
            hours_passed = (now - last_collect) / 3600
            if hours_passed < 1:
                remaining = max(0, int(3600 - (now - last_collect)))
                minutes = max(1, (remaining + 59) // 60)
                await self.db.conn.rollback()
                return False, f"❌ 收取冷却中，还需 {minutes} 分钟。"

            fresh = await self.db.get_player_by_id(caller.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"

            # 计算产出（最多24小时；灵泉假山使灵石产出+10%）
            hours = min(24, int(hours_passed))
            gold_income = int(land["gold_per_hour"]) * hours
            if self.has_furniture(land, "灵泉假山"):
                gold_income = int(gold_income * 1.10)

            # 计算修为收益：使用事务内最新修为并限制每小时上限
            land_type = land["land_type"]
            config = BLESSED_LANDS.get(land_type, BLESSED_LANDS[1])
            max_exp_per_hour = config.get("max_exp_per_hour", 5000)
            exp_income = int(int(fresh.experience or 0) * float(land["exp_bonus"]) * hours)
            exp_income = min(exp_income, max_exp_per_hour * hours)

            shield_active = int(getattr(fresh, "shield_expire_time", 0) or 0) > now
            if shield_active:
                gold_income = int(gold_income * 0.8)
                exp_income = int(exp_income * 0.8)

            cursor = await self.db.conn.execute(
                "UPDATE blessed_lands SET last_collect_time = ? WHERE user_id = ? AND last_collect_time = ?",
                (now, caller.user_id, last_collect)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 收取失败：产出可能刚被领取过，请稍后再试。"
            await self.db.add_player_gold(caller.user_id, gold_income, commit=False)
            await self.db.add_player_exp(caller.user_id, exp_income, commit=False)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        fresh_after = await self.db.get_player_by_id(caller.user_id)
        if fresh_after:
            caller.gold = fresh_after.gold
            caller.experience = fresh_after.experience

        return True, (
            f"✅ 洞天收取成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"累计时长：{hours} 小时\n"
            f"获得灵石：+{gold_income:,}\n"
            f"获得修为：+{exp_income:,}\n"
            + ("🛡️ 护府大阵生效：洞天与灵田产出降低 20%\n" if shield_active else "")
            + f"━━━━━━━━━━━━━━━\n"
            f"当前灵石：{caller.gold:,}"
        )
    
    async def advance_blessed_land(self, player: Player, target_type: int) -> Tuple[bool, str]:
        """进阶洞天"""
        # 检查是否有洞天
        existing = await self.get_user_blessed_land(player.user_id)
        if not existing:
            return False, "❌ 你还没有洞天！"
        
        # 检查目标类型是否有效
        if target_type not in BLESSED_LANDS:
            return False, "❌ 无效的洞天类型。"
        
        # 检查是否是下一级类型（只能层层进阶）
        current_type = existing["land_type"]
        if target_type != current_type + 1:
            next_type = current_type + 1
            if next_type in BLESSED_LANDS:
                next_name = BLESSED_LANDS[next_type]["name"]
                return False, f"❌ 只能层层进阶！当前只能进阶到{next_name}。"
            else:
                return False, "❌ 你的洞天已达最高等级，无法继续进阶。"
        
        # 检查现有洞天是否满级
        current_config = BLESSED_LANDS[current_type]
        if existing["level"] < current_config["max_level"]:
            return False, f"❌ 你的{existing['land_name']}需要达到满级 {current_config['max_level']} 才能进阶。"
        
        # 计算进阶成本：新洞天价格 × 0.3（v3.25.5 修复：原代码实收全价，与注释设计意图不符）
        target_config = BLESSED_LANDS[target_type]
        advance_cost = int(target_config["price"] * 0.3)

        # 取消等级保留，每次进阶后从1级开始
        initial_level = 1

        # v3.56.0 修复：扣款 + 删除旧洞天 + 插入新洞天放进同一事务并复核旧类型/等级
        # （原实现扣款先提交，后续写库失败则灵石白扣；并发进阶还可能重复扣款）
        fresh = None
        await self.db.begin_immediate()
        try:
            existing = await self.get_user_blessed_land(player.user_id)
            if not existing:
                await self.db.conn.rollback()
                return False, "❌ 你还没有洞天！"
            if existing["land_type"] != current_type or existing["level"] < current_config["max_level"]:
                await self.db.conn.rollback()
                return False, "❌ 洞天状态已变化，请重试。"
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (advance_cost, player.user_id, advance_cost)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！进阶需要 {advance_cost:,} 灵石。"

            # v3.25.5 修复：进阶保留已购家具（原 DELETE 整行重建，2-10 万灵石/件的家具静默蒸发）
            furniture_json = existing.get("furniture") or "[]"

            upd = await self.db.conn.execute(
                "UPDATE blessed_lands SET land_type = ?, land_name = ?, level = ?, exp_bonus = ?, "
                "gold_per_hour = ?, last_collect_time = ?, furniture = ? "
                "WHERE user_id = ? AND land_type = ? AND level >= ?",
                (target_type, target_config["name"], initial_level,
                 target_config["exp_bonus"], target_config["gold_per_hour"], int(time.time()),
                 furniture_json, player.user_id, current_type, current_config["max_level"])
            )
            if upd.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 洞天状态已变化，请重试。"
            await self.db.conn.commit()
            player.gold = max(0, int(fresh.gold or 0) - advance_cost)
        except Exception:
            await self.db.conn.rollback()
            raise

        # 家具保留提示
        try:
            kept_furniture = json.loads(furniture_json)
        except Exception:
            kept_furniture = []
        furniture_note = (
            f"\n🛋️ 已购家具已保留：{'、'.join(kept_furniture)}" if kept_furniture else ""
        )

        return True, (
            f"✨ 恭喜进阶到【{target_config['name']}】！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"初始等级：Lv.{initial_level}\n"
            f"修炼加成：+{target_config['exp_bonus']:.0%}\n"
            f"每小时产出：{target_config['gold_per_hour']} 灵石\n"
            f"━━━━━━━━━━━━━━━\n"
            f"花费：{advance_cost:,} 灵石（新洞天价格 × 0.3）{furniture_note}"
        )
    
    async def get_blessed_land_info(self, user_id: str) -> str:
        """获取洞天信息展示"""
        land = await self.get_user_blessed_land(user_id)
        if not land:
            return (
                "🏔️ 洞天福地\n"
                "━━━━━━━━━━━━━━━\n"
                "你还没有洞天！\n\n"
                # v3.25.5 修复：价格表与 BLESSED_LANDS 配置对齐（原展示为过期数值）
                "可购买的洞天：\n"
                "  1. 小洞天 - 10,000灵石\n"
                "  2. 中洞天 - 30,000灵石\n"
                "  3. 大洞天 - 80,000灵石\n"
                "  4. 福地 - 200,000灵石\n"
                "  5. 洞天福地 - 500,000灵石\n\n"
                "💡 使用 /购买洞天 <编号>"
            )
        
        now = int(time.time())
        fresh = await self.db.get_player_by_id(user_id)
        hours_since = max(0.0, (now - land["last_collect_time"]) / 3600)
        hours = min(24, int(hours_since))
        pending_gold = int(land["gold_per_hour"]) * hours
        if self.has_furniture(land, "灵泉假山"):
            pending_gold = int(pending_gold * 1.10)
        current_config = BLESSED_LANDS.get(land["land_type"], BLESSED_LANDS[1])
        max_exp_per_hour = current_config.get("max_exp_per_hour", 5000)
        pending_exp = 0
        if fresh:
            pending_exp = int(int(fresh.experience or 0) * float(land["exp_bonus"]) * hours)
            pending_exp = min(pending_exp, max_exp_per_hour * hours)
        shield_active = bool(fresh and int(getattr(fresh, "shield_expire_time", 0) or 0) > now)
        if shield_active:
            pending_gold = int(pending_gold * 0.8)
            pending_exp = int(pending_exp * 0.8)
        furniture = land.get("furniture_list") or []

        # 检查是否可以进阶
        can_advance = land["level"] >= current_config["max_level"] and land["land_type"] < 5
        advance_hint = "\n💡 已达满级，可使用 /进阶洞天 <类型> 提升洞天品质" if can_advance else ""

        furniture_lines = ""
        if furniture:
            furniture_lines = "\n已布置：" + "、".join(furniture)

        return (
            f"🏔️ {land['land_name']} (Lv.{land['level']})\n"
            f"━━━━━━━━━━━━━━━\n"
            f"修炼加成：+{land['exp_bonus']:.1%}\n"
            f"每小时产出：{land['gold_per_hour']} 灵石\n"
            f"━━━━━━━━━━━━━━━\n"
            f"待收取（{hours}小时）：约 {pending_gold:,} 灵石 + {pending_exp:,} 修为"
            + ("\n🛡️ 护府大阵生效：产出降低 20%" if shield_active else "")
            + f"{furniture_lines}\n"
            f"━━━━━━━━━━━━━━━\n"
            f"💡 /升级洞天 | /洞天收取 | /洞天装修 <家具名>{advance_hint}"
        )
