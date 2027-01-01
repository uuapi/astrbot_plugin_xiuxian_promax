# managers/pet_manager.py
import random
import time
from typing import Tuple, Dict, Optional
from astrbot.api import logger
from ..data import DataBase
from ..models import Player

__all__ = ["PetManager"]

class PetManager:
    """灵兽管理器"""
    
    # 灵兽种类库
    PET_TYPES = {
        "火灵狐": {"desc": "攻击时附带灼烧，增加主人暴击率", "attr": "crit_rate", "val": 10},
        "冰晶兽": {"desc": "拥有极寒护盾，增加主人防御力", "attr": "defense", "val": 50},
        "噬金鼠": {"desc": "嗅觉敏锐，增加日常灵石掉落", "attr": "gold_bonus", "val": 0.1},
        "青龙幼崽": {"desc": "神兽血脉，全面增加主人属性", "attr": "all", "val": 20}
    }

    # ===== v3.58.0 灵兽血脉觉醒 =====
    AWAKEN_KEY = "pet_awaken_{uid}"
    MAX_AWAKEN = 5
    AWAKEN_BONUS_PER_LEVEL = 0.1
    AWAKEN_COSTS = [
        {"gold": 20000, "items": {"洗练石": 2}},
        {"gold": 40000, "items": {"洗练石": 4, "强化石": 3}},
        {"gold": 80000, "items": {"洗练石": 6, "空间石": 1}},
        {"gold": 150000, "items": {"空间石": 2, "护府令": 1}},
        {"gold": 300000, "items": {"空间石": 3, "护体符": 1}},
    ]

    # ===== v3.60.0 灵兽繁育资质 =====
    BREED_KEY = "pet_breed_{uid}"
    MAX_BREED = 5
    BREED_BONUS_PER_LEVEL = 0.05

    def __init__(self, db: DataBase, storage_ring_mgr=None):
        self.db = db
        # v3.40.2 修复：探险收取的掉落发放需要储物戒（此前未注入，命中掉落概率即 AttributeError，
        # 导致 8 小时探险成果丢失）
        self.storage_ring_mgr = storage_ring_mgr

    async def get_pet(self, user_id: str) -> Optional[Dict]:
        """获取玩家灵兽信息（附带血脉觉醒阶数 awaken 与繁育资质 breed）"""
        async with self.db.conn.execute("SELECT * FROM player_pets WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
            if row:
                pet = dict(row)
                pet["awaken"] = await self.get_awaken_level(user_id)
                pet["breed"] = await self.get_breed_level(user_id)
                return pet
            return None

    async def adopt_pet(self, player: Player, pet_name: str) -> Tuple[bool, str]:
        """孵化/捕捉灵兽（单事务完成占坑与条件扣款，并同步调用方余额）"""
        if pet_name not in self.PET_TYPES:
            return False, f"❌ 未知的灵兽种类！可用灵兽：{', '.join(self.PET_TYPES.keys())}"

        cost = 100000
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            async with self.db.conn.execute(
                "SELECT 1 FROM player_pets WHERE user_id = ?", (player.user_id,)
            ) as cur:
                if await cur.fetchone():
                    await self.db.conn.rollback()
                    return False, "❌ 你已经契约了灵兽，无法携带第二只。\n💡 如果需要更换，请先使用 /放生灵兽 或 /吞噬灵兽。"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (cost, player.user_id, cost),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！捕捉【{pet_name}】需要 {cost:,} 灵石（当前持有 {int(fresh.gold or 0):,}）。"
            await self.db.conn.execute(
                "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, 1, 0)",
                (player.user_id, pet_name, pet_name),
            )
            await self._clear_pet_keys_in_tx(player.user_id)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        latest = await self.db.get_player_by_id(player.user_id)
        if latest:
            player.gold = latest.gold
        else:
            player.gold = max(0, int(fresh.gold or 0) - cost)
        pet_info = self.PET_TYPES[pet_name]
        return True, f"🎉 恭喜！你成功契约了【{pet_name}】！\n特性：{pet_info['desc']}"

    async def _clear_pet_keys_in_tx(self, user_id: str):
        """事务内清理出战位/觉醒/繁育资质状态键（不提交，由调用方统一提交）"""
        for key in (
            f"battle_pet_{user_id}",
            self.AWAKEN_KEY.format(uid=user_id),
            self.BREED_KEY.format(uid=user_id),
        ):
            await self.db.conn.execute("DELETE FROM system_config WHERE key = ?", (key,))

    async def release_pet(self, player: Player) -> Tuple[bool, str]:
        """放生灵兽（v3.79.0：删除灵兽与清理出战/觉醒/繁育键单事务完成）"""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            pet = await self.get_pet(player.user_id)
            if not pet:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有携带灵兽。"

            pet_name = pet["pet_name"]
            cursor = await self.db.conn.execute(
                "DELETE FROM player_pets WHERE user_id = ? AND pet_name = ? AND level = ?",
                (player.user_id, pet_name, pet["level"])
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有携带灵兽。"
            await self._clear_pet_keys_in_tx(player.user_id)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, f"🕊️ 你已解开契约，将【{pet_name}】放归山林。\n当前灵兽栏已空，可以契约新灵兽了。"

    async def devour_pet(self, player: Player) -> Tuple[bool, str]:
        """吞噬灵兽（返还少量资源；v3.79.0：删除/清理状态/返还奖励单事务并同步调用方）"""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            pet = await self.get_pet(player.user_id)
            if not pet:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有携带灵兽。"

            pet_name = pet["pet_name"]
            level = pet["level"]

            # 返还公式：每级返还 500 灵石，250 修为（相比10万的契约费，吞噬是巨亏的，防止刷资源）
            refund_gold = level * 500
            refund_exp = level * 250

            cursor = await self.db.conn.execute(
                "DELETE FROM player_pets WHERE user_id = ? AND pet_name = ? AND level = ?",
                (player.user_id, pet_name, level)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有携带灵兽（可能已被吞噬或放生）。"
            await self._clear_pet_keys_in_tx(player.user_id)
            await self.db.add_player_gold(player.user_id, refund_gold, commit=False)
            await self.db.add_player_exp(player.user_id, refund_exp, commit=False)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        latest = await self.db.get_player_by_id(player.user_id)
        if latest:
            player.gold = latest.gold
            player.experience = latest.experience
        return True, f"🩸 你运转魔功，强行吞噬了【{pet_name}】！\n炼化获得：{refund_gold:,} 灵石，{refund_exp:,} 修为。\n（灵兽栏已空，可契约新灵兽）"

    async def feed_pet(self, player: Player, cost_mult: float = 1.0) -> Tuple[bool, str]:
        """喂养灵兽（消耗灵石和修为；cost_mult 为外部加成折扣）
        v3.56.0：事务内重读灵兽当前等级/经验并条件扣款，防并发丢更新（付费两次只加一次经验）"""
        pet = await self.get_pet(player.user_id)
        if not pet:
            return False, "❌ 你还没有灵兽，请先捕捉。"

        if pet["level"] >= 50:
            return False, "❌ 你的灵兽已经满级（Lv.50）。"

        fresh_player = None
        await self.db.begin_immediate()
        try:
            cur_pet = await self.get_pet(player.user_id)
            if not cur_pet:
                await self.db.conn.rollback()
                return False, "❌ 你还没有灵兽，请先捕捉。"
            if cur_pet["level"] >= 50:
                await self.db.conn.rollback()
                return False, "❌ 你的灵兽已经满级（Lv.50）。"
            fresh_player = await self.db.get_player_by_id(player.user_id)
            if not fresh_player:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            cost_gold = int(cur_pet["level"] * 1000 * cost_mult)
            cost_exp = int(cur_pet["level"] * 500 * cost_mult)
            # 条件原子扣款：灵石与修为同时足额才扣
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ?, experience = MAX(0, experience - ?) "
                "WHERE user_id = ? AND gold >= ? AND experience >= ?",
                (cost_gold, cost_exp, player.user_id, cost_gold, cost_exp)
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石或修为不足（喂养需要 {cost_gold:,} 灵石 + {cost_exp:,} 修为）。"

            # 增加经验，每100经验升1级（基于事务内最新值）
            new_exp = cur_pet["exp"] + 100
            new_level = cur_pet["level"]
            if new_exp >= new_level * 500:  # 升级所需经验
                new_level += 1
                new_exp = 0

            await self.db.conn.execute(
                "UPDATE player_pets SET level = ?, exp = ? WHERE user_id = ?",
                (new_level, new_exp, player.user_id)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        latest = await self.db.get_player_by_id(player.user_id)
        if latest is not None:
            player.gold = latest.gold
            player.experience = latest.experience
        elif fresh_player is not None:
            player.gold = max(0, int(fresh_player.gold or 0) - cost_gold)
            player.experience = max(0, int(fresh_player.experience or 0) - cost_exp)
        else:
            player.gold = max(0, int(player.gold or 0) - cost_gold)
            player.experience = max(0, int(player.experience or 0) - cost_exp)
        return True, f"✨ 喂养成功！灵兽当前等级：Lv.{new_level} (经验：{new_exp}/{new_level*500})"

    # ===== v3.26.0 灵兽探险 =====

    EXPEDITION_HOURS = 8       # 探险时长
    EXP_KEY = "petexp_{uid}"   # 探险状态键（JSON）

    # 探险地点：收益侧重不同（gold/exp/item 概率）
    EXP_DESTS = {
        "万妖山脉": {"gold": (2000, 6000), "exp": (3000, 9000), "item": ("洗练石", 0.10)},
        "灵矿深处": {"gold": (6000, 15000), "exp": (1500, 4000), "item": ("强化石", 0.15)},
        "古修洞府": {"gold": (3000, 8000), "exp": (3000, 8000), "item": ("空间石", 0.08)},
        "灵草谷": {"gold": (2500, 7000), "exp": (2500, 7000), "item": ("引雷符", 0.12)},
        "天外陨星": {"gold": (1000, 4000), "exp": (2000, 6000), "item": ("护府令", 0.05)},
    }

    def _exp_key(self, uid: str) -> str:
        return self.EXP_KEY.format(uid=uid)

    async def get_expedition(self, uid: str) -> Optional[Dict]:
        """获取进行中/待收取的探险状态"""
        import json as _json
        raw = await self.db.ext.get_system_config(self._exp_key(uid))
        if not raw:
            return None
        try:
            data = _json.loads(raw)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    async def start_expedition(self, player: Player, dest: str = "") -> Tuple[bool, str]:
        """派遣灵兽外出探险（8小时，随机或指定地点；事务内占位防并发覆盖）"""
        import json as _json
        import random as _random

        if dest and dest not in self.EXP_DESTS:
            return False, "❌ 未知探险地点。可选：" + " / ".join(self.EXP_DESTS.keys())

        await self.db.ext.ensure_system_config_table()
        exp_key = self._exp_key(player.user_id)
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            pet = await self.get_pet(player.user_id)
            if not pet:
                await self.db.conn.rollback()
                return False, "❌ 你还没有灵兽，先 /孵化灵兽 <名> 契约一只。"

            raw = await self.db.ext.get_system_config(exp_key)
            existing = None
            if raw:
                try:
                    existing = _json.loads(raw)
                except Exception:
                    existing = None
            if isinstance(existing, dict):
                if now < int(existing.get("end_ts", 0) or 0):
                    remain = int(existing["end_ts"]) - now
                    await self.db.conn.rollback()
                    return False, (
                        f"❌ 【{existing['pet_name']}】正在【{existing['dest']}】探险，"
                        f"还需 {remain // 3600} 小时 {(remain % 3600) // 60} 分钟。\n💡 /灵兽归来 到期收取"
                    )
                await self.db.conn.rollback()
                return False, "⚠️ 上一次探险已结束，先 /灵兽归来 收取成果再派遣！"

            chosen = dest or _random.choice(list(self.EXP_DESTS.keys()))
            state = {
                "pet_name": pet["pet_name"],
                "pet_type": pet["pet_type"],
                "pet_level": pet["level"],
                "dest": chosen,
                "start_ts": now,
                "end_ts": now + self.EXPEDITION_HOURS * 3600,
            }
            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (exp_key, _json.dumps(state, ensure_ascii=False), now),
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, (
            f"🐾【灵兽探险】出发！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"灵兽：【{pet['pet_name']}】(Lv.{pet['level']})\n"
            f"目的地：【{chosen}】\n"
            f"时长：{self.EXPEDITION_HOURS} 小时\n"
            f"━━━━━━━━━━━━━━━\n"
            f"💡 到期后发送 /灵兽归来 收取收获（不同地点收益侧重不同）"
        )

    async def collect_expedition(self, player: Player) -> Tuple[bool, str]:
        """收取探险成果：单事务内消费状态并发放灵石/修为/灵兽经验，并同步调用方"""
        import json as _json
        import random as _random

        exp_key = self._exp_key(player.user_id)
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(player.user_id)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            raw_state = await self.db.ext.get_system_config(exp_key)
            state = None
            if raw_state:
                try:
                    state = _json.loads(raw_state)
                except Exception:
                    state = None
            if not isinstance(state, dict):
                await self.db.conn.rollback()
                return False, "❌ 你的灵兽没有在外探险。先 /灵兽派遣 出发！"
            if now < int(state.get("end_ts", 0) or 0):
                remain = int(state["end_ts"]) - now
                await self.db.conn.rollback()
                return False, f"⏳ 【{state['pet_name']}】还在【{state['dest']}】游历，还需 {remain // 3600} 小时 {(remain % 3600) // 60} 分钟。"

            # 事务内消费探险状态（并发第二次进入会读不到状态）
            await self.db.conn.execute(
                "DELETE FROM system_config WHERE key = ?", (exp_key,)
            )
            dest_cfg = self.EXP_DESTS.get(state.get("dest"), self.EXP_DESTS["万妖山脉"])
            level = int(state.get("pet_level", 1) or 1)
            lv_mult = 1.0 + (level - 1) * 0.15
            gold = int(_random.randint(*dest_cfg["gold"]) * lv_mult)
            exp = int(_random.randint(*dest_cfg["exp"]) * lv_mult)
            await self.db.add_player_gold(player.user_id, gold, commit=False)
            await self.db.add_player_exp(player.user_id, exp, commit=False)

            pet_note = ""
            pet = await self.get_pet(player.user_id)
            if pet and pet["pet_name"] == state.get("pet_name"):
                new_exp = int(pet["exp"] or 0) + 100
                new_level = int(pet["level"] or 1)
                if new_exp >= new_level * 500:
                    new_level += 1
                    new_exp = 0
                await self.db.conn.execute(
                    "UPDATE player_pets SET level = ?, exp = ? WHERE user_id = ?",
                    (new_level, new_exp, player.user_id),
                )
                if new_level > int(pet["level"] or 1):
                    pet_note = f"🎉 灵兽历练有成，升级至 Lv.{new_level}！"
                else:
                    pet_note = f"🐾 灵兽经验 +100（{new_exp}/{new_level*500}）"
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        fresh = await self.db.get_player_by_id(player.user_id)
        if fresh:
            player.gold = fresh.gold
            player.experience = fresh.experience

        # v3.49.0 周报记录
        try:
            await self.db.ext.syscfg_adjust_number(
                f"weekly_expedition_{player.user_id}_{time.strftime('%G-W%V')}", 1
            )
        except Exception:
            pass

        lines = [
            f"🐾【灵兽归来】{state['pet_name']} 自【{state['dest']}】满载而归！",
            "━━━━━━━━━━━━━━━",
            f"💰 灵石：+{gold:,}",
            f"📈 修为：+{exp:,}",
        ]
        if pet_note:
            lines.append(pet_note)
        item_name, chance = dest_cfg["item"]
        ring = getattr(self, "storage_ring_mgr", None)
        if _random.random() < chance and ring:
            ok, _ = await ring.store_item(player, item_name, 1, silent=True)
            if ok:
                lines.append(f"🎁 意外收获：【{item_name}】x1（已存入储物戒）")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 /灵兽派遣 可再次出发")
        return True, "\n".join(lines)

    # ===== v3.58.0 灵兽血脉觉醒 =====

    async def get_awaken_level(self, user_id: str) -> int:
        """读取灵兽血脉觉醒阶数（0~5；异常/无记录返回 0，不触发隐式提交）"""
        try:
            async with self.db.conn.execute(
                "SELECT value FROM system_config WHERE key = ?",
                (self.AWAKEN_KEY.format(uid=user_id),),
            ) as cursor:
                row = await cursor.fetchone()
            if not row or row[0] is None:
                return 0
            raw = str(row[0]).strip()
            if not raw.isdigit():
                return 0
            return max(0, min(self.MAX_AWAKEN, int(raw)))
        except Exception:
            return 0

    def get_awaken_cost(self, level: int) -> Optional[Dict]:
        """获取当前觉醒阶数突破到下一阶的消耗"""
        try:
            lv = int(level)
        except (TypeError, ValueError):
            return None
        if lv < 0 or lv >= self.MAX_AWAKEN:
            return None
        return self.AWAKEN_COSTS[lv]

    async def _clear_awaken(self, user_id: str):
        try:
            await self.db.ext.delete_system_config(self.AWAKEN_KEY.format(uid=user_id))
        except Exception:
            pass

    async def get_breed_level(self, user_id: str) -> int:
        """读取灵兽繁育资质阶数（0~5；异常/无记录返回 0，不触发隐式提交）"""
        try:
            async with self.db.conn.execute(
                "SELECT value FROM system_config WHERE key = ?",
                (self.BREED_KEY.format(uid=user_id),),
            ) as cursor:
                row = await cursor.fetchone()
            if not row or row[0] is None:
                return 0
            raw = str(row[0]).strip()
            if not raw.isdigit():
                return 0
            return max(0, min(self.MAX_BREED, int(raw)))
        except Exception:
            return 0

    async def _clear_breed(self, user_id: str):
        try:
            await self.db.ext.delete_system_config(self.BREED_KEY.format(uid=user_id))
        except Exception:
            pass

    async def get_awaken_text(self, player: Player) -> str:
        pet = await self.get_pet(player.user_id)
        if not pet:
            return "❌ 你还没有契约灵兽，无法觉醒血脉。\n💡 先 /孵化灵兽 <名> 契约一只。"
        level = int(pet.get("awaken", 0) or 0)
        bonus_pct = int(level * self.AWAKEN_BONUS_PER_LEVEL * 100)
        try:
            breed = max(0, min(self.MAX_BREED, int(pet.get("breed", 0) or 0)))
        except (TypeError, ValueError):
            breed = 0
        breed_pct = int(breed * self.BREED_BONUS_PER_LEVEL * 100)
        lines = [
            f"🐾【灵兽血脉觉醒】{pet['pet_name']}",
            "━━━━━━━━━━━━━━━",
            f"当前觉醒：{level}/{self.MAX_AWAKEN} 阶（全属性 +{bonus_pct}%）",
            f"繁育资质：{breed}/{self.MAX_BREED} 阶（全属性 +{breed_pct}%） · 觉醒+繁育合计 +{bonus_pct + breed_pct}%",
        ]
        if level >= self.MAX_AWAKEN:
            lines.append("✨ 已觉醒至最高阶，血脉之力圆满！")
        else:
            cost = self.get_awaken_cost(level) or {"gold": 0, "items": {}}
            item_text = "、".join(f"{k}x{v}" for k, v in cost["items"].items())
            lines.append(f"下一阶消耗：{cost['gold']:,} 灵石 + {item_text}")
            lines.append(f"下一阶加成：全属性 +{int((level + 1) * self.AWAKEN_BONUS_PER_LEVEL * 100)}%")
            lines.append("💡 /灵兽觉醒 突破 消耗材料觉醒（材料存于储物戒）")
        return "\n".join(lines)

    async def awaken_pet(self, player: Player) -> Tuple[bool, str]:
        """灵兽血脉觉醒：事务内校验灵兽/材料/灵石，扣除材料与灵石并提升 1 阶"""
        uid = player.user_id
        if not await self.get_pet(uid):
            return False, "❌ 你还没有灵兽，请先 /孵化灵兽 <名> 契约一只。"
        fresh = None
        pet = None
        cost = None
        new_level = 0
        try:
            await self.db.ext.ensure_system_config_table()
            await self.db.begin_immediate()
            try:
                async with self.db.conn.execute(
                    "SELECT * FROM player_pets WHERE user_id = ?", (uid,)
                ) as cur:
                    pet_row = await cur.fetchone()
                if not pet_row:
                    await self.db.conn.rollback()
                    return False, "❌ 你还没有灵兽，请先 /孵化灵兽 <名> 契约一只。"
                pet = dict(pet_row)
                async with self.db.conn.execute(
                    "SELECT value FROM system_config WHERE key = ?",
                    (self.AWAKEN_KEY.format(uid=uid),),
                ) as cur:
                    aw_row = await cur.fetchone()
                level = 0
                if aw_row and aw_row[0] is not None:
                    raw_aw = str(aw_row[0]).strip()
                    level = int(raw_aw) if raw_aw.isdigit() else 0
                level = max(0, min(self.MAX_AWAKEN, level))
                if level >= self.MAX_AWAKEN:
                    await self.db.conn.rollback()
                    return False, f"✨ 【{pet['pet_name']}】血脉已觉醒至最高 {self.MAX_AWAKEN} 阶，无需继续突破。"
                cost = self.AWAKEN_COSTS[level]

                fresh = await self.db.get_player_by_id(uid)
                if not fresh:
                    await self.db.conn.rollback()
                    return False, "❌ 玩家数据不存在，请重新踏入仙途。"
                if int(fresh.gold or 0) < int(cost["gold"]):
                    await self.db.conn.rollback()
                    return False, (
                        f"❌ 灵石不足！觉醒至 {level + 1} 阶需要 {cost['gold']:,} 灵石，"
                        f"你当前有 {int(fresh.gold or 0):,} 灵石。"
                    )
                items = fresh.get_storage_ring_items()
                if not isinstance(items, dict):
                    items = {}
                missing = []
                for item_name, need in cost["items"].items():
                    have = int(items.get(item_name, 0) or 0)
                    if have < need:
                        missing.append(f"{item_name} 需{need}/有{have}")
                if missing:
                    await self.db.conn.rollback()
                    return False, f"❌ 觉醒材料不足：{'、'.join(missing)}。"
                if not self.storage_ring_mgr:
                    await self.db.conn.rollback()
                    return False, "❌ 储物戒系统不可用，无法扣除觉醒材料。"
                for item_name, need in cost["items"].items():
                    ok, msg = await self.storage_ring_mgr.retrieve_item(
                        fresh, item_name, need, external_transaction=True
                    )
                    if not ok:
                        await self.db.conn.rollback()
                        return False, f"❌ 扣除【{item_name}】失败：{msg}"
                cursor = await self.db.conn.execute(
                    "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                    (int(cost["gold"]), uid, int(cost["gold"])),
                )
                if cursor.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, "❌ 灵石不足，觉醒失败。"
                new_level = level + 1
                now = int(time.time())
                await self.db.conn.execute(
                    "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (self.AWAKEN_KEY.format(uid=uid), str(new_level), now),
                )
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise
        except Exception as e:
            logger.error(f"[灵兽觉醒] 失败: {e}")
            return False, "❌ 灵兽觉醒失败，已取消（材料与灵石未扣除），请稍后再试。"

        latest = await self.db.get_player_by_id(uid)
        if latest is not None:
            try:
                player.set_storage_ring_items(latest.get_storage_ring_items())
            except Exception:
                pass
            player.gold = latest.gold
        elif fresh is not None:
            try:
                player.set_storage_ring_items(fresh.get_storage_ring_items())
            except Exception:
                pass
            if cost is not None:
                player.gold = max(0, int(fresh.gold or 0) - int(cost["gold"]))
        item_text = "、".join(f"{k}x{v}" for k, v in (cost or {}).get("items", {}).items())
        return True, (
            f"✨【灵兽血脉觉醒】成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"灵兽：【{(pet or {}).get('pet_name', '灵兽')}】觉醒至 {new_level}/{self.MAX_AWAKEN} 阶\n"
            f"全属性加成：+{int(new_level * self.AWAKEN_BONUS_PER_LEVEL * 100)}%\n"
            f"消耗：{int((cost or {}).get('gold', 0)):,} 灵石 + {item_text}\n"
            f"💡 觉醒提升灵兽特性、协战伤害与灵石加成；/灵兽觉醒 查看下一阶。"
        )

    def get_pet_combat_effects(self, pet: Optional[Dict]) -> dict:
        """获取灵兽提供的战斗特效（含血脉觉醒全属性加成）"""
        if not pet:
            return {}
            
        pet_info = self.PET_TYPES.get(pet["pet_type"])
        if not pet_info:
            return {}
            
        try:
            awaken = max(0, min(self.MAX_AWAKEN, int(pet.get("awaken", 0) or 0)))
        except (TypeError, ValueError):
            awaken = 0
        try:
            breed = max(0, min(self.MAX_BREED, int(pet.get("breed", 0) or 0)))
        except (TypeError, ValueError):
            breed = 0
        awaken_mult = 1.0 + self.AWAKEN_BONUS_PER_LEVEL * awaken
        breed_mult = 1.0 + self.BREED_BONUS_PER_LEVEL * breed
        level_mult = pet["level"] * 0.1
        base_val = pet_info["val"] * level_mult * awaken_mult * breed_mult
        
        effects = {}
        if pet_info["attr"] == "crit_rate":
            effects["crit_rate"] = base_val
        elif pet_info["attr"] == "defense":
            effects["counter_damage"] = base_val / 5  # 转化为反伤
        elif pet_info["attr"] == "all":
            effects["crit_rate"] = base_val
            effects["lifesteal"] = base_val / 2
        elif pet_info["attr"] == "gold_bonus":
            # v3.57.2：噬金鼠「日常灵石掉落」特性此前无任何消费方
            effects["gold_bonus"] = base_val
            
        return effects

    async def get_gold_bonus(self, user_id: str) -> float:
        """灵兽提供的灵石收益加成（噬金鼠等），异常安全返回 0"""
        try:
            pet = await self.get_pet(user_id)
            if not pet:
                return 0.0
            return max(0.0, float(self.get_pet_combat_effects(pet).get("gold_bonus", 0) or 0))
        except Exception:
            return 0.0

    async def get_coop_profile(self, pet: Optional[Dict], user_id: str = None) -> Tuple[float, float]:
        """返回 (每回合协战触发概率, 伤害倍率)；灵汐仙灵直接加算触发概率；血脉觉醒全属性加成"""
        if not pet:
            return 0.0, 0.0
        awaken = pet.get("awaken")
        if awaken is None:
            awaken_uid = user_id or pet.get("user_id")
            awaken = await self.get_awaken_level(awaken_uid) if awaken_uid else 0
        try:
            awaken = max(0, min(self.MAX_AWAKEN, int(awaken or 0)))
        except (TypeError, ValueError):
            awaken = 0
        breed = pet.get("breed")
        if breed is None:
            breed_uid = user_id or pet.get("user_id")
            breed = await self.get_breed_level(breed_uid) if breed_uid else 0
        try:
            breed = max(0, min(self.MAX_BREED, int(breed or 0)))
        except (TypeError, ValueError):
            breed = 0
        awaken_mult = 1.0 + self.AWAKEN_BONUS_PER_LEVEL * awaken
        breed_mult = 1.0 + self.BREED_BONUS_PER_LEVEL * breed
        total_mult = awaken_mult * breed_mult
        level = int(pet.get("level", 1) or 1)
        trigger_rate = (0.2 + level * 0.01) * total_mult
        if user_id:
            try:
                from .social_manager import SocialManager
                comp_bonus = await SocialManager(self.db).companion_bonus_async(user_id, "pet")
                if comp_bonus > 0:
                    trigger_rate += comp_bonus
            except Exception:
                pass
        trigger_rate = max(0.0, min(1.0, trigger_rate))
        # v3.57.2：原 level*0.5（Lv50 每次追加 25 倍攻击）严重失衡，改为每级 +2% 攻击、上限 1.5 倍
        damage_mult = min(1.5, 0.02 * level) * total_mult
        return trigger_rate, damage_mult

    async def pet_coop_attack(self, pet: Optional[Dict], user_id: str = None) -> Tuple[bool, str, int]:
        """灵兽协战判定（每回合触发）；灵汐仙灵加成协战概率"""
        if not pet:
            return False, "", 0
        trigger_rate, damage_mult = await self.get_coop_profile(pet, user_id=user_id)
        if random.random() < trigger_rate:
            return True, f"🐾 【{pet['pet_name']}】扑向敌人，发起协同攻击！", damage_mult
        return False, "", 0