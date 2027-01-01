# managers/sect_raid_manager.py
"""宗门秘境（v3.33.0 新玩法）：宗门协力 Boss 召唤战

- 宗主/长老消耗 2000 宗门资材召唤秘境妖王（HP 随宗门人数成长），存续 12 小时
- 成员各自 /讨伐宗门Boss（每日 2 次），伤害累计扣减全服共享 HP 池（原子数值键，钳 0）
- HP 归零的斩杀者触发全宗结算：全员灵石+修为，伤害榜 Top1/2/3 追加洗练石
- 到期未斩杀 → 妖王遁走，资材不退
- 状态全部 system_config 键（sectboss_active_{sid} / sectboss_hp_{sid} /
  sectboss_dmg_{sid}_{uid}），无新表；数值键原子扣血天然防并发双杀
"""

import json
import time
from typing import Tuple, Optional

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["SectRaidManager"]


class SectRaidManager:
    """宗门秘境：全宗同心，共讨妖王"""

    SUMMON_COST = 2000       # 宗门资材
    DURATION = 12 * 3600     # 存续 12 小时
    DAILY_HUNTS = 2          # 每人每日讨伐次数

    RAID_NAMES = ["沉渊古蛟", "焚天炎魁", "九幽冥将", "噬界巨螯", "堕星魔犀"]

    def __init__(self, db: DataBase, config_manager=None, storage_ring_mgr=None):
        self.db = db
        self.config_manager = config_manager
        self.storage_ring_mgr = storage_ring_mgr

    # ===== 键位 =====

    @staticmethod
    def _active_key(sect_id: int) -> str:
        return f"sectboss_active_{sect_id}"

    @staticmethod
    def _hp_key(sect_id: int) -> str:
        return f"sectboss_hp_{sect_id}"

    @staticmethod
    def _dmg_prefix(sect_id: int) -> str:
        return f"sectboss_dmg_{sect_id}_"

    @staticmethod
    def _cnt_key(uid: str) -> str:
        import time
        return f"sectboss_cnt_{uid}_{time.strftime('%Y%m%d')}"

    # ===== 状态 =====

    async def get_active(self, sect_id: int) -> Optional[dict]:
        raw = await self.db.ext.get_system_config(self._active_key(sect_id))
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None

    async def _clear_expired(self, sect_id: int, state: Optional[dict] = None) -> bool:
        """清理已过期妖王的状态、血量与全部个人伤害键（按 GLOB 精确前缀匹配）"""
        if state is None:
            state = await self.get_active(sect_id)
        if not state:
            return False
        try:
            end_ts = int(state.get("end_ts", 0) or 0)
        except (TypeError, ValueError):
            end_ts = 0
        if end_ts and time.time() <= end_ts:
            return False
        await self.db.ext.delete_system_config(self._active_key(sect_id))
        await self.db.ext.delete_system_config(self._hp_key(sect_id))
        try:
            await self.db.conn.execute(
                "DELETE FROM system_config WHERE key GLOB ?",
                (self._dmg_prefix(sect_id) + "*",),
            )
            await self.db.conn.commit()
        except Exception:
            pass
        return True

    # ===== 召唤 =====

    async def summon(self, player: Player, sect) -> Tuple[bool, str]:
        """宗主/长老消耗资材召唤秘境妖王（状态/资材/血量单事务原子提交）"""
        sect_id = sect.sect_id
        active_key = self._active_key(sect_id)
        hp_key = self._hp_key(sect_id)
        dmg_prefix = self._dmg_prefix(sect_id)
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw_active = await self.db.ext.get_system_config(active_key)
            if raw_active:
                try:
                    active_state = json.loads(raw_active)
                except (json.JSONDecodeError, TypeError):
                    active_state = None
                if not isinstance(active_state, dict):
                    await self.db.conn.rollback()
                    return False, "❌ 本宗秘境妖王已在肆虐，先讨伐它！/讨伐宗门Boss"
                try:
                    end_ts = int(active_state.get("end_ts", 0) or 0)
                except (TypeError, ValueError):
                    end_ts = 0
                if not end_ts or time.time() <= end_ts:
                    await self.db.conn.rollback()
                    return False, "❌ 本宗秘境妖王已在肆虐，先讨伐它！/讨伐宗门Boss"
                await self.db.conn.execute(
                    "DELETE FROM system_config WHERE key IN (?, ?)", (active_key, hp_key)
                )
                await self.db.conn.execute(
                    "DELETE FROM system_config WHERE key GLOB ?", (dmg_prefix + "*",)
                )

            async with self.db.conn.execute(
                "SELECT sect_materials FROM sects WHERE sect_id = ?", (sect_id,)
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                table_materials = int(row[0] or 0)
                if table_materials < self.SUMMON_COST:
                    await self.db.conn.rollback()
                    return False, f"❌ 宗门资材不足！召唤需要 {self.SUMMON_COST:,} 资材（/宗门捐献 积累）。"
                upd = await self.db.conn.execute(
                    "UPDATE sects SET sect_materials = sect_materials - ? "
                    "WHERE sect_id = ? AND sect_materials >= ?",
                    (self.SUMMON_COST, sect_id, self.SUMMON_COST),
                )
                if upd.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, f"❌ 宗门资材不足！召唤需要 {self.SUMMON_COST:,} 资材（/宗门捐献 积累）。"
                new_materials = table_materials - self.SUMMON_COST
            else:
                passed_materials = int(getattr(sect, "sect_materials", 0) or 0)
                if passed_materials < self.SUMMON_COST:
                    await self.db.conn.rollback()
                    return False, f"❌ 宗门资材不足！召唤需要 {self.SUMMON_COST:,} 资材（/宗门捐献 积累）。"
                new_materials = passed_materials - self.SUMMON_COST

            rng = __import__("random")
            name = rng.choice(self.RAID_NAMES)
            members = await self.db.ext.get_sect_members(sect_id)
            member_count = max(1, len(members))
            max_hp = 40000 + 25000 * member_count
            state = {"name": name, "max_hp": max_hp, "end_ts": int(time.time()) + self.DURATION}
            now = int(time.time())
            for key, value in (
                (active_key, json.dumps(state, ensure_ascii=False)),
                (hp_key, str(max_hp)),
            ):
                await self.db.conn.execute(
                    "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, value, now),
                )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        try:
            sect.sect_materials = new_materials
        except Exception:
            pass
        return True, (
            f"🐉【宗门秘境】开启！\n"
            "━━━━━━━━━━━━━━━\n"
            f"妖王：【{name}】降世！\n"
            f"❤️ 血量：{max_hp:,}（随本宗 {member_count} 位修士规模成长）\n"
            f"⏳ 存续：12 小时（逾期妖王遁走，资材不退）\n"
            f"🏛️ 消耗宗门资材：{self.SUMMON_COST:,}\n"
            "━━━━━━━━━━━━━━━\n"
            f"💡 全宗成员 /讨伐宗门Boss（每日{self.DAILY_HUNTS}次），血量归零全宗发奖！"
        )

    # ===== 讨伐 =====

    async def challenge(self, player: Player, sect_id: int) -> Tuple[bool, str]:
        """成员讨伐妖王：战斗结算 → 原子扣血 → 斩杀结算"""
        uid = player.user_id
        state = await self.get_active(sect_id)
        if not state:
            return False, "❌ 本宗当前没有秘境妖王。请宗主/长老 /召唤宗门Boss。", False
        if time.time() > int(state.get("end_ts", 0) or 0):
            await self._clear_expired(sect_id, state)
            return False, "⌛ 妖王已遁走（本宗未能及时斩杀）。宗主可再次召唤。", False

        cnt_key = self._cnt_key(uid)
        if await self.db.ext.syscfg_get_number(cnt_key) >= self.DAILY_HUNTS:
            return False, f"❌ 今日讨伐次数已用尽（每日 {self.DAILY_HUNTS} 次），明日再战。", False

        # 战斗（与镇妖塔同源）
        try:
            from .combat_manager import CombatManager, CombatStats
            from ..core import EquipmentManager
            cm = CombatManager()
        except Exception as e:
            logger.error(f"[宗门秘境] 加载战斗组件失败: {e}")
            return False, "❌ 秘境暂时关闭，请稍后再试。", False

        # 妖王属性随血池规模成长
        max_hp = int(state.get("max_hp", 100000))
        hp_key = self._hp_key(sect_id)
        dmg_key = self._dmg_prefix(sect_id) + uid
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw_active = await self.db.ext.get_system_config(self._active_key(sect_id))
            try:
                active_now = json.loads(raw_active) if raw_active else None
            except (json.JSONDecodeError, TypeError):
                active_now = None
            if not isinstance(active_now, dict):
                await self.db.conn.rollback()
                return False, "❌ 本宗当前没有秘境妖王。请宗主/长老 /召唤宗门Boss。", False
            try:
                now_end = int(active_now.get("end_ts", 0) or 0)
            except (TypeError, ValueError):
                now_end = 0
            if now_end and time.time() > now_end:
                await self.db.conn.rollback()
                await self._clear_expired(sect_id, active_now)
                return False, "⌛ 妖王已遁走（本宗未能及时斩杀）。宗主可再次召唤。", False
            if active_now != state:
                await self.db.conn.rollback()
                return False, "❌ 本宗秘境妖王状态已变更，请重新查看 /宗门秘境。", False

            now = int(time.time())
            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, '0', ?) "
                "ON CONFLICT(key) DO NOTHING",
                (cnt_key, now)
            )
            slot_cur = await self.db.conn.execute(
                "UPDATE system_config SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT), updated_at = ? "
                "WHERE key = ? AND CAST(value AS INTEGER) < ?",
                (now, cnt_key, self.DAILY_HUNTS)
            )
            if slot_cur.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 今日讨伐次数已用尽（每日 {self.DAILY_HUNTS} 次），明日再战。", False

            # v3.94.0：按事务内最新玩家快照计算战斗属性，避免过期对象影响伤害
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。", False
            hp, mp = cm.calculate_hp_mp(fresh.experience)
            atk = cm.calculate_atk(
                fresh.experience, fresh.atkpractice, 0,
                fresh.physical_damage, fresh.magic_damage, fresh.cultivation_type
            )
            effects = {}
            try:
                effects = EquipmentManager(self.db, self.config_manager).get_combat_effects(fresh)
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
            boss_stats = CombatStats(
                user_id=str(sect_id), name=f"秘境妖王·{state['name']}",
                hp=max_hp, max_hp=max_hp, mp=0, max_mp=0,
                atk=int(120 * (1 + max_hp / 300000)), defense=60, crit_rate=12,
            )
            p_stats = CombatStats(
                user_id=uid, name=fresh.user_name or f"道友{uid[:6]}",
                hp=hp, max_hp=hp, mp=mp, max_mp=mp, atk=atk,
                exp=fresh.experience, effects=effects, element=element,
            )
            result = cm.player_vs_boss(p_stats, boss_stats)
            # v3.56.0 修复：player_vs_boss 返回 boss_final_hp（部分调用/测试桩只给
            # damage_to_boss），优先按 Boss 血池实际损失计算伤害，兼容两种返回；
            # 不再用 atk*2 兜底（原实现让五行/装备/暴击/连击全部无效）
            raw_damage = 0
            try:
                if result.get("boss_final_hp") is not None:
                    boss_final_hp = max(0, int(result.get("boss_final_hp") or 0))
                    raw_damage = max(0, max_hp - boss_final_hp)
                elif result.get("damage_to_boss") is not None:
                    raw_damage = max(0, int(result.get("damage_to_boss") or 0))
            except (TypeError, ValueError):
                raw_damage = 0

            async with self.db.conn.execute(
                "SELECT value FROM system_config WHERE key = ?", (hp_key,)
            ) as cur:
                row = await cur.fetchone()
            try:
                before = max(0, int(row[0])) if row and row[0] not in (None, "") else 0
            except (TypeError, ValueError):
                before = 0
            after = max(0, before - raw_damage)
            applied = before - after
            async with self.db.conn.execute(
                "SELECT value FROM system_config WHERE key = ?", (dmg_key,)
            ) as cur:
                row = await cur.fetchone()
            try:
                old_dmg = max(0, int(row[0])) if row and row[0] not in (None, "") else 0
            except (TypeError, ValueError):
                old_dmg = 0
            my_total = old_dmg + applied
            await self.db.conn.execute(
                "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (hp_key, str(after), now)
            )
            if applied > 0:
                await self.db.conn.execute(
                    "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (dmg_key, str(my_total), now)
                )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        lines = [
            f"⚔️【讨伐秘境妖王】{state['name']}",
            "━━━━━━━━━━━━━━━",
            f"💥 你造成伤害：{applied:,}",
            f"🧮 你的累计伤害：{my_total:,}",
            f"❤️ 妖王剩余血量：{max(0, after):,} / {max_hp:,}",
        ]

        # 斩杀判定：血池归零且此前未归零（并发下只有一个协程看到 after==0 且 before>0）
        if after <= 0 and before > 0:
            settle_msg = await self._settle(sect_id, state, uid)
            fresh = await self.db.get_player_by_id(uid)
            if fresh:
                for field in ("gold", "experience", "storage_ring_items"):
                    if hasattr(fresh, field):
                        setattr(player, field, getattr(fresh, field))
            lines.append(settle_msg)
            return True, "\n".join(lines), True
        lines.append("💡 血量归零时触发全宗结算，Top 伤害追加洗练石！")
        return True, "\n".join(lines), False

    async def _settle(self, sect_id: int, state: dict, killer_id: str) -> str:
        """斩杀结算：抢占结算权并原子发放全宗奖励/伤害榜奖励与清理"""
        await self.db.ext.ensure_system_config_table()
        active_key = self._active_key(sect_id)
        hp_key = self._hp_key(sect_id)
        prefix = self._dmg_prefix(sect_id)
        old_raw = json.dumps(state, ensure_ascii=False)
        SETTLE_GOLD, SETTLE_EXP = 3000, 8000
        medals = {0: ("🥇", 2, 5000), 1: ("🥈", 1, 3000), 2: ("🥉", 1, 2000)}
        await self.db.begin_immediate()
        try:
            cur = await self.db.conn.execute(
                "UPDATE system_config SET value = '', updated_at = ? "
                "WHERE key = ? AND value = ?",
                (int(time.time()), active_key, old_raw),
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return ""
            await self.db.conn.execute(
                "DELETE FROM system_config WHERE key = ?", (hp_key,)
            )
            ranking = []
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key GLOB ?", (prefix + "*",)
            ) as cursor:
                rows = await cursor.fetchall()
            for key, value in rows:
                if not key or not key.startswith(prefix):
                    continue
                uid = key[len(prefix):]
                try:
                    dmg = int(value)
                except (TypeError, ValueError):
                    continue
                if dmg > 0:
                    ranking.append((uid, dmg))
            ranking.sort(key=lambda x: -x[1])

            await self.db.conn.execute(
                "UPDATE players SET gold = gold + ?, experience = experience + ? WHERE sect_id = ?",
                (SETTLE_GOLD, SETTLE_EXP, sect_id),
            )
            top_entries = []
            for i, (uid, dmg) in enumerate(ranking[:3]):
                _medal, stones, gold = medals[i]
                await self.db.conn.execute(
                    "UPDATE players SET gold = gold + ? WHERE user_id = ?", (gold, uid)
                )
                p = await self.db.get_player_by_id(uid)
                name = (p.user_name if p and p.user_name else uid[:8])
                if p and self.storage_ring_mgr and stones > 0:
                    try:
                        ok, smsg = await self.storage_ring_mgr.store_item(
                            p, "洗练石", stones, silent=True, external_transaction=True
                        )
                        if ok:
                            await self.db.update_player_fields(
                                uid, storage_ring_items=p.storage_ring_items, commit=False
                            )
                        else:
                            logger.error(f"[宗门秘境] Top{i + 1} 洗练石发放失败: {smsg}")
                    except Exception as e:
                        logger.error(f"[宗门秘境] Top{i + 1} 洗练石发放失败: {e}")
                top_entries.append((medals[i][0], dmg, name, stones, gold))
            await self.db.conn.execute(
                "DELETE FROM system_config WHERE key GLOB ?", (prefix + "*",)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        extra_lines = []
        for medal, dmg, name, stones, gold in top_entries:
            extra_lines.append(f"{medal} {name}：伤害 {dmg:,} → 洗练石x{stones} + {gold:,} 灵石")

        lines = [
            "━━━━━━━━━━━━━━━",
            f"🎉 妖王【{state['name']}】被斩杀！（终结者：<{killer_id[:8]}>）",
            f"🏆 全宗每位修士获得：{SETTLE_GOLD:,} 灵石 + {SETTLE_EXP:,} 修为",
        ]
        lines.extend(extra_lines)
        lines.append("💡 宗主可再次 /召唤宗门Boss 开启下一场")
        return "\n".join(lines)

    async def get_panel(self, player, sect) -> str:
        sect_id = sect.sect_id
        state = await self.get_active(sect_id)
        if state and await self._clear_expired(sect_id, state):
            state = None
        lines = ["🐉【宗门秘境】", "━━━━━━━━━━━━━━━"]
        if not state:
            cur = await self.db.ext.get_sect_by_id(sect_id)
            lines.append("🌫 本宗秘境风平浪静。")
            lines.append(f"🏛️ 宗门资材：{getattr(cur, 'sect_materials', 0):,}")
            lines.append("💡 宗主/长老 /召唤宗门Boss（消耗 2000 资材，12 小时存续）")
            lines.append("💡 /讨伐宗门Boss 全宗协力讨伐，斩杀后全宗发奖！")
        else:
            hp = await self.db.ext.syscfg_get_number(self._hp_key(sect_id))
            max_hp = int(state.get("max_hp", 1))
            remain = max(0, int(state.get("end_ts", 0)) - int(time.time()))
            pct = min(100.0, hp * 100.0 / max(1, max_hp))
            filled = int(pct // 5)
            bar = "█" * filled + "░" * (20 - filled)
            lines.append(f"👹 妖王：【{state['name']}】")
            lines.append(f"❤️ 血量 [{bar}] {pct:.1f}%（{max(0, hp):,}/{max_hp:,}）")
            lines.append(f"⏳ 剩余：{remain // 3600} 小时 {(remain % 3600) // 60} 分")
            lines.append(f"⚔️ /讨伐宗门Boss（每日{self.DAILY_HUNTS}次）")
        lines.append("━━━━━━━━━━━━━━━")
        return "\n".join(lines)
