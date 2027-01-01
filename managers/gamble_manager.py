# managers/gamble_manager.py
import random
import time
from typing import Tuple
from astrbot.api import logger
from ..data import DataBase
from ..models import Player

__all__ = ["GambleManager"]

# 黑市商品池（v3.52.7 修复幽灵物品：原先"天阶·混元道果/地阶·洗髓丹/天阶·诛仙剑"
# 均不在任何物品配置中，花大钱买到无法使用的幽灵字符串）。
# - 诛仙剑改为真实配置武器"诛仙仙剑"（weapons.json 仙品，可装备）
# - 两类即食丹药改为 effect 交付：购买时直接生效，不再入包
# - 其余为真实配置物品（引雷符/空间石/化身傀儡/护府令）
_BLACK_MARKET_POOL = [
    {"name": "天阶·混元道果", "price": 100000, "desc": "吃了直接修为暴增（购买即服）。", "fake": False, "effect": "exp_burst"},
    {"name": "地阶·洗髓丹", "price": 1000, "desc": "永久加属性（购买即服）。", "fake": False, "effect": "perm_attrs"},
    {"name": "神秘的葫芦", "price": 5000, "desc": "不知道装了什么。", "fake": True},
    {"name": "诛仙仙剑", "price": 50000, "desc": "绝世神兵（仙品真剑，可装备）。", "fake": False},
    {"name": "劣质回气散", "price": 200, "desc": "闻起来有点刺鼻。", "fake": True},
    {"name": "引雷符", "price": 1500, "desc": "雷纹隐现，炼丹保命必备。", "fake": False},
    {"name": "空间石", "price": 4200, "desc": "触手冰凉，蕴着空间之力。", "fake": False},
    {"name": "化身傀儡", "price": 180000, "desc": "眉心有一道灵光缓缓流转。", "fake": False},
    {"name": "护府令", "price": 30000, "desc": "真正的护府大阵符令。", "fake": False},
    {"name": "来路不明的傀儡", "price": 20000, "desc": "看起来像化身傀儡……真的吗？", "fake": True}
]

class GambleManager:
    """赌石与黑市管理器"""
    def __init__(self, db: DataBase, config_manager, storage_ring_mgr):
        self.db = db
        self.config_manager = config_manager
        self.storage_ring_mgr = storage_ring_mgr

    async def _sync_caller(self, player: Player) -> None:
        """把事务实际落库结果同步回调用方快照（余额/气血/修为/五维/储物戒）"""
        fresh = await self.db.get_player_by_id(player.user_id)
        if not fresh:
            return
        for field in (
            "gold", "hp", "experience", "physical_damage", "magic_damage",
            "physical_defense", "magic_defense", "mental_power",
            "storage_ring_items",
        ):
            if hasattr(fresh, field):
                setattr(player, field, getattr(fresh, field))

    async def cut_stone(self, player: Player, count: int) -> Tuple[bool, str]:
        """切原石"""
        if count <= 0 or count > 10:
            return False, "❌ 一次最多切 10 块原石。"
            
        total_cost = 10000 * count

        # ===== 修复点：动态获取可用物品池，防止出现配置里没有的“幽灵物品” =====
        # v3.57.2：过滤不可入储物戒的条目（丹药/储物戒），避免切出即被 store_item 拒绝
        all_items = []
        for _it in self.config_manager.items_data.values():
            _name = _it.get("name")
            if not _name:
                continue
            try:
                _can, _ = self.storage_ring_mgr.can_store_item(_name)
            except Exception:
                _can = _it.get("type") != "丹药"
            if _can:
                all_items.append(_it)

        def get_random_by_rank(rank):
            pool = [i for i in all_items if i.get("rank") == rank]
            return random.choice(pool)["name"] if pool else "精铁"

        # v3.56.0 修复：扣款、随机产出与逐件入库放进同一事务
        # （原实现扣款先提交、逐件入库各自提交且忽略失败结果：中途异常或入库失败
        #  会白扣灵石或吞掉切出的物品）
        await self.db.begin_immediate()
        try:
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (total_cost, player.user_id, total_cost)
            )
            if cursor.rowcount == 0:
                fail_player = await self.db.get_player_by_id(player.user_id)
                await self.db.conn.rollback()
                if fail_player:
                    return False, f"❌ 灵石不足！切 {count} 块原石需要 {total_cost:,} 灵石（当前 {int(fail_player.gold or 0):,}）。"
                return False, f"❌ 灵石不足！切 {count} 块原石需要 {total_cost:,} 灵石。"

            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 未找到你的修仙档案。"

            results = []
            for _ in range(count):
                roll = random.random()
                if roll < 0.80:
                    # 80% 废料 (黄阶)
                    item_name = get_random_by_rank("黄阶")
                    ok_s, smsg = await self.storage_ring_mgr.store_item(fresh, item_name, 5, silent=True, external_transaction=True)
                    if ok_s:
                        results.append(f"切出了【{item_name}】（废料）")
                    else:
                        results.append(f"切出了一块废料（【{item_name}】无法存入储物戒：{smsg}）")
                elif roll < 0.95:
                    # 15% 稀有材料 (玄阶)
                    item_name = get_random_by_rank("玄阶")
                    ok_s, smsg = await self.storage_ring_mgr.store_item(fresh, item_name, 1, silent=True, external_transaction=True)
                    if ok_s:
                        results.append(f"✨ 切出了【{item_name}】！")
                    else:
                        results.append(f"✨ 切出了【{item_name}】，但无法存入储物戒（{smsg}）")
                elif roll < 0.999:
                    # 4.9% 地阶/天阶法宝
                    rank_pool = "天阶" if random.random() < 0.2 else "地阶"
                    item_name = get_random_by_rank(rank_pool)
                    ok_s, smsg = await self.storage_ring_mgr.store_item(fresh, item_name, 1, silent=True, external_transaction=True)
                    if ok_s:
                        results.append(f"🎉 金光四射！切出了【{item_name}】！")
                    else:
                        results.append(f"🎉 金光四射！切出了【{item_name}】，但无法存入储物戒（{smsg}）")
                else:
                    # 0.1% 极其稀有的彩蛋
                    ok_s, smsg = await self.storage_ring_mgr.store_item(fresh, "护府令", 3, silent=True, external_transaction=True)
                    if ok_s:
                        results.append("🌌 天地异象！你切出了传说中的【护府令】x3！")
                    else:
                        results.append(f"🌌 天地异象！但【护府令】无法存入储物戒（{smsg}）")

            await self.db.update_player_fields(
                fresh.user_id, storage_ring_items=fresh.storage_ring_items, commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        await self._sync_caller(player)

        msg = [
            f"⛏️ 你花费了 {total_cost:,} 灵石，切开了 {count} 块原石：",
            "━━━━━━━━━━━━━━━",
            "\n".join(results),
            "━━━━━━━━━━━━━━━",
            f"💰 剩余灵石：{player.gold:,}"
        ]
        return True, "\n".join(msg)

    def get_black_market(self) -> Tuple[bool, str]:
        """获取今日黑市"""
        today_seed = int(time.strftime("%Y%m%d"))
        rng = random.Random(today_seed)

        items = rng.sample(_BLACK_MARKET_POOL, 3)
        
        msg = ["🕶️ 今日黑市（每天0点刷新）", "━━━━━━━━━━━━━━━"]
        for i, item in enumerate(items, 1):
            msg.append(f"[{i}] {item['name']} - {item['price']:,} 灵石")
            msg.append(f"    {item['desc']}")
        
        msg.append("━━━━━━━━━━━━━━━")
        msg.append("💡 使用 `/黑市购买 <编号>` 盲盒交易，一经售出概不负责！")
        return True, "\n".join(msg)

    async def buy_black_market(self, player: Player, index: int) -> Tuple[bool, str]:
        """购买黑市商品
        v3.52.7：即食类商品（effect）购买时直接以原子增量生效；
        入包类商品 store_item 失败即退款，不再静默吞钱。"""
        today_seed = int(time.strftime("%Y%m%d"))
        rng = random.Random(today_seed)

        items = rng.sample(_BLACK_MARKET_POOL, 3)

        if index < 1 or index > len(items):
            return False, "❌ 无效的商品编号。"

        target = items[index - 1]

        # v3.56.0 修复：扣款与交付放进同一事务（原实现先扣款提交，假货惩罚/属性增量/
        # 入库各自提交，入库失败再单独退款：中途失败或并发下可能吞钱，退款也可能丢失）
        await self.db.begin_immediate()
        try:
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (target["price"], player.user_id, target["price"])
            )
            if cursor.rowcount == 0:
                fail_player = await self.db.get_player_by_id(player.user_id)
                await self.db.conn.rollback()
                if fail_player:
                    return False, f"❌ 灵石不足！需要 {target['price']:,}（当前 {int(fail_player.gold or 0):,}）。"
                return False, f"❌ 灵石不足！需要 {target['price']}。"
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 未找到你的修仙档案。"

            if target["fake"]:
                penalty_hp = int(fresh.hp * 0.2) if fresh.hp > 0 else 0
                await self.db.conn.execute(
                    "UPDATE players SET hp = MAX(1, hp - ?) WHERE user_id = ?",
                    (penalty_hp, player.user_id)
                )
                await self.db.conn.commit()
                await self._sync_caller(player)
                return True, f"🤢 你买下了【{target['name']}】，结果发现是个假货！你被毒气所伤，损失了 {penalty_hp} 点气血。"

            effect = target.get("effect")
            if effect == "exp_burst":
                # 混元道果：购买即服，修为暴涨（事务内原子增量）
                gain = 80000
                await self.db.add_player_exp(player.user_id, gain, commit=False)
                await self.db.conn.commit()
                await self._sync_caller(player)
                return True, (
                    f"✅ 交易成功！你当场吞下【{target['name']}】——\n"
                    f"🌌 修为暴涨 +{gain:,}！（当前累计修为 {int(fresh.experience or 0) + gain:,}）"
                )
            if effect == "perm_attrs":
                # 洗髓丹：购买即服，永久小幅强化五维（SQL 原子增量，免快照覆盖）
                await self.db.conn.execute(
                    "UPDATE players SET physical_damage = physical_damage + 2, magic_damage = magic_damage + 2, "
                    "physical_defense = physical_defense + 2, magic_defense = magic_defense + 2, "
                    "mental_power = mental_power + 5 WHERE user_id = ?",
                    (player.user_id,)
                )
                await self.db.conn.commit()
                await self._sync_caller(player)
                return True, (
                    f"✅ 交易成功！你当场服下【{target['name']}】——\n"
                    f"💪 洗髓换骨：物伤+2 法伤+2 物防+2 法防+2 精神力+5（永久生效）"
                )

            ok, smsg = await self.storage_ring_mgr.store_item(
                fresh, target["name"], 1, silent=True, external_transaction=True
            )
            if not ok:
                # 事务回滚，扣款一并撤销（原实现靠事后 add_player_gold 退款）
                await self.db.conn.rollback()
                logger.warning(f"[black_market] 入库失败已回滚扣款 uid={player.user_id} item={target['name']}: {smsg}")
                return False, f"❌ 无法将【{target['name']}】存入储物戒（{smsg}），灵石已退回。"
            await self.db.update_player_fields(
                fresh.user_id, storage_ring_items=fresh.storage_ring_items, commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        await self._sync_caller(player)
        return True, f"✅ 交易成功！你获得了【{target['name']}】，已存入储物戒。"