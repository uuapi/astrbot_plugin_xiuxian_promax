# managers/escort_manager.py
"""押镖与劫道系统 - 高风险博弈玩法"""
import time
import json
import random
from typing import Tuple, Dict

from ..data.data_manager import DataBase
from ..models import Player
from ..models_extended import UserStatus
from .combat_manager import CombatManager, CombatStats

__all__ = ["EscortManager"]


class EscortManager:
    """押镖管理器：押镖期间全服可劫镖，劫镖触发强制PVP（v6.12 平衡版）
    平衡要点：押镖收益上调；劫镖为公平满血PVP（无先手惩罚）；
    劫镖有10分钟冷却；劫镖失败赔偿随境界提升；送达获功德+1。"""

    ESCORT_DURATION = 1800          # 押镖时长 30 分钟
    MIN_LEVEL = 3                   # 押镖/劫镖最低境界
    ROB_ITEM = "迷神香"             # 劫镖消耗道具
    ROB_WIN_CUT = 0.3               # 劫镖成功可抢走镖银的 30%
    ROB_COOLDOWN = 600              # 劫镖冷却（秒）

    def __init__(self, db: DataBase, combat_mgr: CombatManager, storage_ring_mgr, config_manager=None):
        self.db = db
        self.combat_mgr = combat_mgr
        self.storage_ring_mgr = storage_ring_mgr
        self.config_manager = config_manager
        self._social = None

    async def _companion_bonus(self, user_id: str, perk_type: str) -> float:
        """仙灵道侣加成（惰性加载 SocialManager）"""
        try:
            if self._social is None:
                from .social_manager import SocialManager
                self._social = SocialManager(self.db)
            return await self._social.companion_bonus_async(user_id, perk_type)
        except Exception:
            return 0.0

    async def start_escort(self, player: Player) -> Tuple[bool, str, Dict]:
        """接镖：进入押镖状态，期间奖励随时间增长，但可被劫"""
        user_id = player.user_id

        # 接单冷却（10分钟）：防止完成即接无限刷
        cd_key = f"escort_cd_{user_id}"
        cd_val = await self.db.ext.get_system_config(cd_key)
        now0 = int(time.time())
        if cd_val and cd_val.isdigit() and now0 < int(cd_val):
            remain = int(cd_val) - now0
            return False, f"❌ 镖行趟次刚结束，请 {remain // 60} 分 {remain % 60} 秒后再接新镖。", {}

        if player.level_index < self.MIN_LEVEL:
            return False, f"❌ 押镖需要达到境界等级 {self.MIN_LEVEL}（练气后期）。", {}

        # 镖银与修为按境界浮动（v3.18.4 数值平衡：押镖收益对历练的风险溢价压缩到合理区间）
        base = 2000 + player.level_index * 500
        escort_bonus = await self._companion_bonus(user_id, "escort")
        if escort_bonus > 0:
            base = int(base * (1 + escort_bonus))
        # 称号 gold_pct 加成
        try:
            from .title_manager import TitleManager
            tstats = TitleManager(self.db).get_active_bonus(player)
            gold_pct = float(tstats.get("gold_pct", 0))
            if gold_pct > 0:
                base = int(base * (1 + gold_pct))
        except Exception:
            pass
        escort_gold = base + random.randint(-500, 1500)
        escort_exp = base // 2 + random.randint(0, 600)

        now = int(time.time())
        extra = {
            "escort_gold": escort_gold,
            "escort_exp": escort_exp,
        }
        # v3.57.2：原子占位，避免与历练/秘境/双开押镖并发互相覆盖状态
        if not await self.db.ext.claim_user_busy_if_idle(
            user_id, UserStatus.DELIVERING, now + self.ESCORT_DURATION, extra_data=extra
        ):
            cur_cd = await self.db.ext.get_user_cd(user_id)
            if cur_cd and cur_cd.type != UserStatus.IDLE:
                return False, f"❌ 你当前正{UserStatus.get_name(cur_cd.type)}，无法押镖！", {}
            return False, "❌ 你当前正忙，无法押镖！", {}

        msg = (
            f"🛡️ 你接下了一趟灵石镖！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"镖银：{escort_gold:,} 灵石\n"
            f"酬劳：{escort_exp:,} 修为\n"
            f"押送时长：{self.ESCORT_DURATION // 60} 分钟\n"
            f"━━━━━━━━━━━━━━━\n"
            f"⚠️ 押镖期间全服玩家可消耗【迷神香】劫镖！\n"
            f"被劫失败将损失部分镖银\n"
            f"💡 时间到后发送 /完成押镖 结算"
        )
        return True, msg, {"gold": escort_gold, "exp": escort_exp}

    async def finish_escort(self, player: Player) -> Tuple[bool, str]:
        """完成押镖：到达时长领全款（单事务结算，防半结算/并发双领）"""
        user_id = player.user_id
        now = int(time.time())
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            user_cd = await self.db.ext.get_user_cd(user_id)
            if not user_cd or user_cd.type != UserStatus.DELIVERING:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有在押镖！"

            if user_cd.scheduled_time and now < user_cd.scheduled_time:
                remaining = user_cd.scheduled_time - now
                await self.db.conn.rollback()
                return False, f"❌ 镖车尚未到达！还需 {remaining // 60} 分 {remaining % 60} 秒。"

            fresh = await self.db.get_player_by_id(user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"

            extra = user_cd.get_extra_data() if hasattr(user_cd, "get_extra_data") else {}
            escort_gold = int(extra.get("escort_gold", 2000))
            escort_exp = int(extra.get("escort_exp", 1000))

            # 补齐宗门生财阵与灵兽（噬金鼠）灵石加成
            try:
                if getattr(fresh, "sect_id", 0):
                    from .sect_tech_manager import SectTechManager
                    tech_gold = await SectTechManager(self.db).get_gold_bonus(int(fresh.sect_id))
                    if tech_gold > 0:
                        escort_gold = int(escort_gold * (1 + tech_gold))
            except Exception:
                pass
            try:
                from .pet_manager import PetManager
                pet_gold = await PetManager(self.db, self.storage_ring_mgr).get_gold_bonus(user_id)
                if pet_gold > 0:
                    escort_gold = int(escort_gold * (1 + pet_gold))
            except Exception:
                pass

            cur = await self.db.conn.execute(
                "UPDATE user_cd SET type = 0, create_time = ?, scheduled_time = 0, extra_data = '{}' "
                "WHERE user_id = ? AND type = ?",
                (now, user_id, UserStatus.DELIVERING),
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有在押镖！"

            await self.db.conn.execute(
                "UPDATE players SET gold = gold + ?, experience = MAX(0, experience + ?), karma = karma + 1 "
                "WHERE user_id = ?",
                (escort_gold, escort_exp, user_id),
            )
            # 接单冷却（10分钟）与结算同事务落库
            await self.db.ext.set_system_config(
                f"escort_cd_{user_id}", str(now + 600), commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        fresh_after = await self.db.get_player_by_id(user_id)
        if fresh_after:
            player.gold = fresh_after.gold
            player.experience = fresh_after.experience
            player.karma = fresh_after.karma
        # v3.49.0 周报记录
        try:
            await self.db.ext.syscfg_adjust_number(
                f"weekly_escort_{user_id}_{time.strftime('%G-W%V')}", 1
            )
        except Exception:
            pass

        return True, (
            f"🎉 押镖成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"你平安将镖车护送到了目的地！\n"
            f"获得镖银：+{escort_gold:,} 灵石\n"
            f"获得酬劳：+{escort_exp:,} 修为\n"
            f"✨ 护镖有功，功德 +1（当前 {player.karma}）"
        )

    async def quit_escort(self, player: Player) -> Tuple[bool, str]:
        """放弃押镖（无收益；状态清空与接单冷却单事务）"""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            user_cd = await self.db.ext.get_user_cd(player.user_id)
            if not user_cd or user_cd.type != UserStatus.DELIVERING:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有在押镖！"
            # 原子置空闲（防并发双触发），放弃也进入接单冷却（防反复接/弃重掷镖银随机数）
            if not await self.db.ext.claim_user_free_if_type(player.user_id, UserStatus.DELIVERING, commit=False):
                await self.db.conn.rollback()
                return False, "❌ 你当前没有在押镖！"
            await self.db.ext.set_system_config(
                f"escort_cd_{player.user_id}", str(int(time.time()) + 300), commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return True, "🏃 你扔下镖车跑路了...镖局震怒，本次押镖无任何收益。（5 分钟内不能再接新镖）"

    async def rob_escort(self, attacker: Player, target_id: str) -> Tuple[bool, str]:
        """劫镖：消耗迷神香，与押镖人强制PVP，胜者抢走部分镖银
        v3.96.0：战斗属性改在事务内按双方最新快照计算（含传承/装备功法特效/配置五行），
        过期调用方对象或并发属性变化不再影响 PVP 结果。"""
        if attacker.user_id == target_id:
            return False, "❌ 不能劫自己的镖。"

        target = await self.db.get_player_by_id(target_id)
        if not target:
            return False, "❌ 对方还未踏入修仙之路。"

        target_cd = await self.db.ext.get_user_cd(target_id)
        if not target_cd or target_cd.type != UserStatus.DELIVERING:
            return False, "❌ 对方当前没有在押镖！"

        # 劫镖冷却（10分钟）：先做只读预检，真正占用在战斗后的单事务内完成
        cd_key = f"escort_rob_cd_{attacker.user_id}"
        cd_value = await self.db.ext.get_system_config(cd_key)
        now_ts = int(time.time())
        if cd_value and str(cd_value).isdigit() and now_ts < int(cd_value):
            remain = int(cd_value) - now_ts
            return False, f"❌ 劫镖调息中，请 {remain // 60} 分 {remain % 60} 秒后再来。"

        extra = target_cd.get_extra_data() if hasattr(target_cd, "get_extra_data") else {}
        escort_gold = int(extra.get("escort_gold", 2000))

        async def build_stats(p: Player) -> CombatStats:
            hp_buff = mp_buff = atk_buff = crit_buff = 0.0
            try:
                info = await self.db.ext.get_impart_info(p.user_id)
                if info:
                    hp_buff = info.impart_hp_per
                    mp_buff = info.impart_mp_per
                    atk_buff = info.impart_atk_per
                    crit_buff = info.impart_know_per
            except Exception:
                pass
            try:
                if hp_buff or mp_buff:
                    hp, mp = self.combat_mgr.calculate_hp_mp(p.experience, hp_buff, mp_buff)
                else:
                    hp, mp = self.combat_mgr.calculate_hp_mp(p.experience)
            except TypeError:
                hp, mp = self.combat_mgr.calculate_hp_mp(p.experience)
            try:
                atk = self.combat_mgr.calculate_atk(
                    p.experience, p.atkpractice, atk_buff,
                    p.physical_damage, p.magic_damage, p.cultivation_type
                )
            except TypeError:
                atk = self.combat_mgr.calculate_atk(
                    p.experience, p.atkpractice, 0,
                    p.physical_damage, p.magic_damage, p.cultivation_type
                )
            effects = {}
            try:
                from ..core import EquipmentManager
                effects = EquipmentManager(self.db, self.config_manager).get_combat_effects(p)
            except Exception:
                effects = {}
            element = ""
            try:
                if self.config_manager and hasattr(self.config_manager, "get_item_element"):
                    element = (self.config_manager.get_item_element(p.main_technique)
                               or self.config_manager.get_item_element(p.weapon) or "")
            except Exception:
                element = ""
            element = element or self.combat_mgr.get_element_from_name(p.main_technique) or self.combat_mgr.get_element_from_name(p.weapon)
            return CombatStats(
                user_id=p.user_id, name=p.user_name or p.user_id[:8],
                hp=hp, max_hp=hp, mp=mp, max_mp=mp, atk=atk,
                crit_rate=int(crit_buff * 100), exp=p.experience,
                effects=effects, element=element,
            )

        # v3.96.0：迷神香扣除、冷却占用、双方最新快照战斗与胜负结算合并单事务；
        # 事务内复核冷却/境界/道具/目标状态，任一步失败整体回滚（不丢道具/不白占冷却）。
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw_cd = await self.db.ext.get_system_config(cd_key)
            now_ts = int(time.time())
            if raw_cd and str(raw_cd).isdigit() and now_ts < int(raw_cd):
                await self.db.conn.rollback()
                remain = int(raw_cd) - now_ts
                return False, f"❌ 劫镖调息中，请 {remain // 60} 分 {remain % 60} 秒后再来。"

            fresh_attacker = await self.db.get_player_by_id(attacker.user_id)
            if not fresh_attacker:
                await self.db.conn.rollback()
                return False, "❌ 劫镖者数据不存在。"
            if int(fresh_attacker.level_index or 0) < self.MIN_LEVEL:
                await self.db.conn.rollback()
                return False, f"❌ 劫镖需要达到境界等级 {self.MIN_LEVEL}。"
            if not self.storage_ring_mgr.has_item(fresh_attacker, self.ROB_ITEM, 1):
                await self.db.conn.rollback()
                return False, f"❌ 劫镖需要消耗【{self.ROB_ITEM}】x1，你的储物戒里没有。"

            ok_item, _msg = await self.storage_ring_mgr.retrieve_item(
                fresh_attacker, self.ROB_ITEM, 1, external_transaction=True
            )
            if not ok_item:
                await self.db.conn.rollback()
                return False, "❌ 消耗迷神香失败。"

            new_cd = str(now_ts + self.ROB_COOLDOWN)
            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (cd_key, new_cd, now_ts)
            )

            fresh_target = await self.db.get_player_by_id(target_id)
            if not fresh_target:
                await self.db.conn.commit()
                await self._sync_attacker(attacker)
                await self._record_rob(attacker.user_id)
                return False, "❌ 对方已结束押镖，镖车早已抵达（迷神香已消耗，本次劫镖落空）。"

            attacker_stats = await build_stats(fresh_attacker)
            target_stats = await build_stats(fresh_target)
            result = self.combat_mgr.player_vs_player(attacker_stats, target_stats, combat_type=2)
            log = "\n".join(result["combat_log"][-8:])

            if result["winner"] == attacker.user_id:
                fresh_cd = await self.db.ext.get_user_cd(target_id)
                if not fresh_cd or fresh_cd.type != UserStatus.DELIVERING:
                    await self.db.conn.commit()
                    await self._sync_attacker(attacker)
                    await self._record_rob(attacker.user_id)
                    return False, "❌ 对方已结束押镖，镖车早已抵达（迷神香已消耗，本次劫镖落空）。"
                fresh_extra = fresh_cd.get_extra_data() if hasattr(fresh_cd, "get_extra_data") else {}
                fresh_gold = max(0, int(fresh_extra.get("escort_gold", 0) or 0))
                robbed = min(int(fresh_gold * self.ROB_WIN_CUT), fresh_gold)
                fresh_extra["escort_gold"] = fresh_gold - robbed
                fresh_cd.extra_data = json.dumps(fresh_extra, ensure_ascii=False)
                # 裸 SQL 而非 ext.update_user_cd()：后者内部 commit 会击穿本事务
                await self.db.conn.execute(
                    "UPDATE user_cd SET extra_data = ? WHERE user_id = ? AND type = ?",
                    (fresh_cd.extra_data, target_id, UserStatus.DELIVERING)
                )
                await self.db.conn.execute(
                    "UPDATE players SET gold = gold + ?, karma = karma - 1 WHERE user_id = ?",
                    (robbed, attacker.user_id),
                )
                await self.db.conn.commit()
                await self._sync_attacker(attacker)
                await self._record_rob(attacker.user_id)
                try:
                    from .enhance_systems import MailboxManager
                    await MailboxManager(self.db).send(
                        target_id, "镖局急报",
                        f"你的镖车被【{fresh_attacker.user_name or fresh_attacker.user_id[:8]}】劫走 {robbed:,} 灵石！"
                        f"（/悬赏助力 或 /押镖 重建家业）"
                    )
                except Exception:
                    pass
                return True, (
                    f"{log}\n\n"
                    f"⚔️ 劫镖成功！\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"你从【{fresh_target.user_name or target_id[:8]}】的镖车上抢走 {robbed:,} 灵石！\n"
                    f"🌑 劫镖为恶行，业力 +1；劫镖调息 10 分钟"
                )

            # 劫镖失败：赔偿押镖人。取"境界标准赔偿"与"镖银 60%"的较高者，
            # 事务内重读双方最新余额/镖银，扣多少赔多少
            fresh_cd = await self.db.ext.get_user_cd(target_id)
            fresh_extra = (
                fresh_cd.get_extra_data()
                if fresh_cd and hasattr(fresh_cd, "get_extra_data")
                else {}
            )
            base_gold = int(fresh_extra.get("escort_gold", escort_gold) or 0)
            level = int(fresh_attacker.level_index or 0)
            compensation = max(2000 + level * 200, int(base_gold * 0.6))
            avail = max(0, int(fresh_attacker.gold or 0))
            paid = min(compensation, avail)
            if paid > 0:
                changed = await self.db.conn.execute(
                    "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                    (paid, attacker.user_id, paid)
                )
                if changed.rowcount > 0:
                    await self.db.conn.execute(
                        "UPDATE players SET gold = gold + ? WHERE user_id = ?",
                        (paid, target_id)
                    )
                else:
                    paid = 0
            await self.db.conn.commit()
            await self._sync_attacker(attacker)
            await self._record_rob(attacker.user_id)
            short_note = f"\n💸 灵石不足，实际赔付 {paid:,}（应赔 {compensation:,}）。" if paid < compensation else ""
            return True, (
                f"{log}\n\n"
                f"💀 劫镖失败！\n"
                f"━━━━━━━━━━━━━━━\n"
                f"你被护镖人反杀，赔偿 {paid:,} 灵石给对方。{short_note}\n"
                f"❗ 劫镖调息 10 分钟"
            )
        except Exception:
            await self.db.conn.rollback()
            raise

    async def _sync_attacker(self, attacker: Player):
        latest = await self.db.get_player_by_id(attacker.user_id)
        if latest:
            attacker.gold = latest.gold
            attacker.experience = latest.experience
            attacker.karma = latest.karma
            try:
                attacker.set_storage_ring_items(latest.get_storage_ring_items())
            except Exception:
                pass

    async def _record_rob(self, user_id: str):
        try:
            from .weekly_report_manager import WeeklyReportManager
            await WeeklyReportManager(self.db).record_rob(user_id)
        except Exception:
            pass
