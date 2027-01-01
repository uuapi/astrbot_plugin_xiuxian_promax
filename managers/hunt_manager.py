# managers/hunt_manager.py
"""除妖系统（v3.27.0 新玩法）：野外随机战斗 PVE 日常

与镇妖塔的分工：塔是"固定阶梯的进度挑战"，除妖是"每日随机的刷怪产出"。
- /除妖 挑战一只按自身境界随机生成的妖兽（每日 5 次）
- 妖兽属性随境界缩放并带随机浮动，同境界收益期望稳定、个体有波动
- 胜：修为/灵石 + 20% 概率物品；败：气血大损 + 保底 10% 修为
- 状态存 system_config 数值键（hunt_cnt_* / hunt_total_*），无新表；奖励全走原子原语
"""

import json
import random
from typing import Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["HuntManager"]


class HuntManager:
    """除妖卫道：猎杀野外妖兽，换取修炼资粮"""

    DAILY_HUNTS = 5

    # 妖兽名池（随机组合前缀+本体，产出多样感）
    PREFIXES = ["残暴的", "嗜血的", "上古的", "变异的", "癫狂的", "藏锋的", "裹尸布下的"]
    BODIES = ["野猪妖", "黑风蟒", "赤炼蝎", "鬼面枭", "食气貘", "雷翼蝠", "腐骨蜈", "摄魂狸"]

    DROP_POOL = [("引雷符", 0.09), ("洗练石", 0.07), ("强化石", 0.06), ("空间石", 0.02)]

    def __init__(self, db: DataBase, config_manager=None, storage_ring_mgr=None, config=None):
        self.db = db
        self.config_manager = config_manager
        self.storage_ring_mgr = storage_ring_mgr
        # v3.57.1：接入 WebUI HUNT_CONFIG / BESTIARY_CONFIG（此前配置项从未被读取）
        hunt_cfg = config.get("HUNT_CONFIG", {}) if isinstance(config, dict) else {}
        if not isinstance(hunt_cfg, dict):
            hunt_cfg = {}
        try:
            self.DAILY_HUNTS = max(1, int(hunt_cfg.get("DAILY_HUNTS", self.DAILY_HUNTS)))
        except (TypeError, ValueError):
            pass
        try:
            drop = float(hunt_cfg.get("FRAG_DROP_HUNT", 0.15))
            self.FRAG_DROP_HUNT = max(0.0, min(1.0, drop))
        except (TypeError, ValueError):
            self.FRAG_DROP_HUNT = 0.15
        best_cfg = config.get("BESTIARY_CONFIG", {}) if isinstance(config, dict) else {}
        if not isinstance(best_cfg, dict):
            best_cfg = {}
        try:
            self.BESTIARY_REWARD = max(0, int(best_cfg.get("COMPLETION_REWARD", self.BESTIARY_REWARD)))
        except (TypeError, ValueError):
            pass

    @staticmethod
    def _cnt_key(uid: str) -> str:
        import time
        return f"hunt_cnt_{uid}_{time.strftime('%Y%m%d')}"

    @staticmethod
    def _total_key(uid: str) -> str:
        # v3.40.2 修复：原实现漏拼 uid，全玩家除妖总数互相污染（称号进度/排行错乱）
        return f"hunt_total_{uid}"

    async def get_total(self, uid: str) -> int:
        """累计除妖数（称号进度用）"""
        return await self.db.ext.syscfg_get_number(self._total_key(uid))

    async def _drop_map_fragment(self, uid: str) -> bool:
        """v3.45.0：藏宝图碎片掉落（默认 15%，可由 HUNT_CONFIG.FRAG_DROP_HUNT 配置）"""
        from .treasure_map_manager import TreasureMapManager
        if random.random() >= getattr(self, "FRAG_DROP_HUNT", TreasureMapManager.FRAG_DROP_HUNT):
            return False
        return await TreasureMapManager(self.db).drop_fragment(uid)

    # ===== v3.43.0 妖兽图鉴 =====

    BESTIARY_REWARD = 20000  # 集齐全图鉴一次性奖励

    @staticmethod
    def _bestiary_key(uid: str) -> str:
        return f"bestiary_{uid}"

    @staticmethod
    def _body_of(monster_name: str) -> str:
        """从'前缀+本体'全名中提取本体物种"""
        for body in HuntManager.BODIES:
            if body in monster_name:
                return body
        return monster_name

    async def record_species(self, uid: str, monster_name: str) -> Tuple[bool, str]:
        """记录遭遇的妖兽物种。返回 (是否新发现, 本体名)——CAS 读改写防并发丢记录"""
        body = self._body_of(monster_name)
        raw = await self.db.ext.get_system_config(self._bestiary_key(uid))
        try:
            seen = json.loads(raw) if raw else []
            if not isinstance(seen, list):
                seen = []
        except (json.JSONDecodeError, TypeError):
            seen = []
        if body in seen:
            return False, body
        seen.append(body)
        claimed = await self.db.ext.syscfg_cas(
            self._bestiary_key(uid), json.dumps(seen, ensure_ascii=False), raw or None
        )
        if not claimed:
            # 并发冲突：重读一次合并
            raw2 = await self.db.ext.get_system_config(self._bestiary_key(uid))
            try:
                seen2 = json.loads(raw2) if raw2 else []
            except (json.JSONDecodeError, TypeError):
                seen2 = []
            if body not in seen2:
                seen2.append(body)
            await self.db.ext.set_system_config(
                self._bestiary_key(uid), json.dumps(seen2, ensure_ascii=False)
            )
        return True, body

    async def _load_seen_bodies(self, uid: str) -> list:
        """读取已收录妖兽列表"""
        raw = await self.db.ext.get_system_config(self._bestiary_key(uid))
        try:
            seen = json.loads(raw) if raw else []
            if not isinstance(seen, list):
                seen = []
        except (json.JSONDecodeError, TypeError):
            seen = []
        return seen

    async def maybe_claim_bestiary(self, player: Player) -> str:
        """图鉴集齐时事务内认领并发奖；返回奖励提示（未集齐/已领取返回空串）"""
        uid = player.user_id
        seen = await self._load_seen_bodies(uid)
        if len(seen) < len(self.BODIES):
            return ""
        claim_key = f"bestiary_done_{uid}"
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            if await self.db.ext.get_system_config(claim_key):
                await self.db.conn.rollback()
                return "🎉 图鉴已集齐，奖励已领取"
            now = int(__import__("time").time())
            cur = await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, '1', ?) "
                "ON CONFLICT(key) DO NOTHING",
                (claim_key, now),
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return "🎉 图鉴已集齐，奖励已领取"
            updated = await self.db.conn.execute(
                "UPDATE players SET gold = gold + ? WHERE user_id = ?",
                (self.BESTIARY_REWARD, uid),
            )
            if updated.rowcount == 0:
                await self.db.conn.rollback()
                return ""
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        fresh = await self.db.get_player_by_id(uid)
        if fresh:
            player.gold = fresh.gold
        return f"🎉 图鉴集齐！天道嘉奖 {self.BESTIARY_REWARD:,} 灵石（已发放）"

    async def bestiary_items(self, player: Player) -> dict:
        """v3.52.6 妖兽图鉴结构化数据：供图片卡片网格渲染。"""
        seen = await self._load_seen_bodies(player.user_id)
        return {
            "total": len(self.BODIES),
            "collected": len(seen),
            "items": [{"t": b, "on": b in seen} for b in self.BODIES],
            "reward": self.BESTIARY_REWARD,
        }

    async def get_bestiary(self, player: Player) -> str:
        """妖兽图鉴面板：收集进度 + 集齐奖励领取"""
        uid = player.user_id
        seen = await self._load_seen_bodies(uid)
        total = len(self.BODIES)
        collected = len(seen)
        lines = [
            "📚【妖兽图鉴】",
            "━━━━━━━━━━━━━━━",
            f"收集进度：{collected}/{total}",
        ]
        for body in self.BODIES:
            mark = "✅" if body in seen else "❔"
            lines.append(f"  {mark} {body}")
        lines.append("━━━━━━━━━━━━━━━")
        claim_msg = await self.maybe_claim_bestiary(player)
        if claim_msg:
            lines.append(claim_msg)
        else:
            lines.append(f"💡 /除妖 遭遇新物种即自动收录，集齐 {total} 种奖励 {self.BESTIARY_REWARD:,} 灵石")
        return "\n".join(lines)

    async def _record_species_in_tx(self, uid: str, monster_name: str) -> Tuple[bool, str]:
        """事务内记录遭遇物种（调用方负责 commit/rollback）"""
        body = self._body_of(monster_name)
        raw = await self.db.ext.get_system_config(self._bestiary_key(uid))
        try:
            seen = json.loads(raw) if raw else []
            if not isinstance(seen, list):
                seen = []
        except (json.JSONDecodeError, TypeError):
            seen = []
        if body in seen:
            return False, body
        seen.append(body)
        await self.db.ext.set_system_config(
            self._bestiary_key(uid), json.dumps(seen, ensure_ascii=False), commit=False
        )
        return True, body

    async def hunt(self, player: Player) -> Tuple[bool, str, bool]:
        """除妖一次。返回 (有战报, 消息, 是否胜利)
        v3.83.0：次数占用、战斗结算、修为/灵石/累计/掉落/图鉴记录全部合并单事务。"""
        uid = player.user_id
        try:
            from .combat_manager import CombatManager, CombatStats
            from ..core import EquipmentManager
            cm = CombatManager()
        except Exception as e:
            logger.error(f"[除妖] 加载战斗组件失败: {e}")
            return False, "❌ 除妖系统暂时关闭，请稍后再试。", False

        await self.db.ext.ensure_system_config_table()
        try:
            await self.db.begin_immediate()
        except Exception as e:
            logger.error(f"[除妖] 开启挑战事务失败: {e}")
            return False, "❌ 除妖系统正忙，请稍后再试。", False

        win = False
        result = {}
        name = ""
        total = 0
        exp_reward = gold_reward = 0
        lose_exp = 0
        drop_name = None
        drop_ok = False
        species_new = False
        species_body = ""
        try:
            cnt_key = self._cnt_key(uid)
            raw_cnt = await self.db.ext.get_system_config(cnt_key)
            used = int(raw_cnt) if raw_cnt and str(raw_cnt).lstrip("-").isdigit() else 0
            if used >= self.DAILY_HUNTS:
                await self.db.conn.rollback()
                return False, f"❌ 今日除妖体力已耗尽（每日 {self.DAILY_HUNTS} 次），明日再来。", False
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。", False

            impart_hp = impart_mp = impart_atk = impart_crit = 0.0
            try:
                info = await self.db.ext.get_impart_info(uid)
                if info:
                    impart_hp = info.impart_hp_per
                    impart_mp = info.impart_mp_per
                    impart_atk = info.impart_atk_per
                    impart_crit = info.impart_know_per
            except Exception:
                pass
            hp, mp = cm.calculate_hp_mp(fresh.experience, impart_hp, impart_mp)
            atk = cm.calculate_atk(
                fresh.experience, fresh.atkpractice, impart_atk,
                fresh.physical_damage, fresh.magic_damage, fresh.cultivation_type
            )
            effects = {}
            try:
                em = EquipmentManager(self.db, self.config_manager)
                effects = em.get_combat_effects(fresh)
            except Exception:
                effects = {}
            element = ""
            try:
                if self.config_manager and hasattr(self.config_manager, "get_item_element"):
                    element = (self.config_manager.get_item_element(fresh.main_technique)
                               or self.config_manager.get_item_element(fresh.weapon) or "")
            except Exception:
                element = ""
            element = element or cm.get_element_from_name(fresh.main_technique) or cm.get_element_from_name(fresh.weapon)

            player_stats = CombatStats(
                user_id=uid,
                name=fresh.user_name or f"道友{uid[:6]}",
                hp=hp, max_hp=hp, mp=mp, max_mp=mp,
                atk=atk, crit_rate=int(impart_crit * 100),
                exp=fresh.experience, effects=effects, element=element,
            )

            lv = int(fresh.level_index or 0)
            name = random.choice(self.PREFIXES) + random.choice(self.BODIES)
            m_hp = int((500 + 260 * lv) * random.uniform(0.85, 1.25))
            m_atk = int((60 + 46 * lv) * random.uniform(0.85, 1.20))
            m_def = 5 + 6 * lv
            monster = CombatStats(
                user_id="hunt",
                name=name,
                hp=m_hp, max_hp=m_hp, mp=0, max_mp=0,
                atk=m_atk, defense=m_def, crit_rate=8,
            )

            result = cm.player_vs_boss(player_stats, monster)
            win = result.get("winner") == uid
            await self.db.ext.set_system_config(cnt_key, str(used + 1), commit=False)

            if win:
                exp_reward = int(m_hp * 0.35)
                gold_reward = int(m_hp * 0.16)
                try:
                    from .pet_manager import PetManager
                    pet_gold = await PetManager(self.db, self.storage_ring_mgr).get_gold_bonus(uid)
                    if pet_gold > 0:
                        gold_reward = int(gold_reward * (1 + pet_gold))
                except Exception:
                    pass
                await self.db.add_player_exp(uid, exp_reward, commit=False)
                await self.db.add_player_gold(uid, gold_reward, commit=False)

                total_key = self._total_key(uid)
                raw_total = await self.db.ext.get_system_config(total_key)
                total_before = int(raw_total) if raw_total and str(raw_total).lstrip("-").isdigit() else 0
                total = total_before + 1
                await self.db.ext.set_system_config(total_key, str(total), commit=False)

                roll = random.random()
                acc = 0.0
                for item_name, chance in self.DROP_POOL:
                    acc += chance
                    if roll < acc:
                        if self.storage_ring_mgr:
                            drop_name = item_name
                            try:
                                ok, _ = await self.storage_ring_mgr.store_item(
                                    fresh, item_name, 1, silent=True, external_transaction=True
                                )
                                drop_ok = bool(ok)
                                if drop_ok:
                                    await self.db.update_player_fields(
                                        uid, storage_ring_items=fresh.storage_ring_items, commit=False
                                    )
                            except Exception:
                                drop_ok = False
                        break
                species_new, species_body = await self._record_species_in_tx(uid, name)
                await self.db.conn.commit()
            else:
                lose_exp = int(m_hp * 0.035)
                await self.db.add_player_exp(uid, lose_exp, commit=False)
                await self.db.conn.execute(
                    "UPDATE players SET hp = MAX(1, CAST(hp / 3 AS INTEGER)) WHERE user_id = ?",
                    (uid,),
                )
                species_new, species_body = await self._record_species_in_tx(uid, name)
                await self.db.conn.commit()
        except Exception as e:
            try:
                await self.db.conn.rollback()
            except Exception:
                pass
            logger.error(f"[除妖] 挑战结算异常: {e}")
            return False, "❌ 除妖失败，已取消本次操作，请稍后再试。", False

        fresh_after = await self.db.get_player_by_id(uid)
        if fresh_after:
            player.gold = fresh_after.gold
            player.experience = fresh_after.experience
            player.hp = fresh_after.hp
            try:
                player.set_storage_ring_items(fresh_after.get_storage_ring_items())
            except Exception:
                pass

        if win:
            lines = [
                f"⚔️【除妖】你斩杀了{name}！",
                "━━━━━━━━━━━━━━━",
                f"战斗回合数：{result.get('rounds', '?')}",
                f"📈 修为：+{exp_reward:,}",
                f"💰 灵石：+{gold_reward:,}",
            ]
            if drop_name:
                lines.append(f"🎁 掉落：【{drop_name}】x1" + ("" if drop_ok else "（储物戒已满，丢失）"))
            lines.append(f"🗡️ 累计除妖：{total} 只")
            if species_new:
                lines.append(f"📚 图鉴收录新物种：【{species_body}】")
            try:
                from .weekly_report_manager import WeeklyReportManager
                wr = WeeklyReportManager(self.db)
                await wr.record_hunt(uid)
                await wr.record_hunt_win(uid)
            except Exception:
                pass
            try:
                if await self._drop_map_fragment(uid):
                    lines.append("🧩 你在妖兽巢穴中发现了【藏宝图碎片】！（/藏宝图 查看）")
            except Exception:
                pass
            return True, "\n".join(lines), True

        new_hp = fresh_after.hp if fresh_after else max(1, int(getattr(player, "hp", 1) or 1) // 3)
        species_line = f"\n📚 图鉴收录新物种：【{species_body}】" if species_new else ""
        return True, (
            f"💀【除妖】你被{name}击退了！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"战斗回合数：{result.get('rounds', '?')}\n"
            f"📈 败中悟道：修为 +{lose_exp:,}（保底）\n"
            f"💔 气血大损（剩余 {new_hp}）\n"
            f"💡 妖兽有强弱浮动，提升装备后再战"
            f"{species_line}"
        ), False

    async def get_panel(self, player: Player) -> str:
        """除妖面板"""
        uid = player.user_id
        used = await self.db.ext.syscfg_get_number(self._cnt_key(uid))
        total = await self.db.ext.syscfg_get_number(self._total_key(uid))
        return (
            "🗡️【除妖卫道】\n"
            "━━━━━━━━━━━━━━━\n"
            f"🎫 今日剩余：{max(0, self.DAILY_HUNTS - used)}/{self.DAILY_HUNTS}\n"
            f"🗡️ 累计除妖：{total} 只\n"
            "━━━━━━━━━━━━━━━\n"
            "💡 /除妖 挑战一只与自身境界相当的妖兽（有强弱浮动）\n"
            "💡 战利品：修为/灵石 + 概率掉落引雷符/洗练石/强化石/空间石"
        )
