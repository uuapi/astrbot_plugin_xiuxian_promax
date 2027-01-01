# managers/nest_defense_manager.py
"""妖兽巢穴入侵（v3.35.0 新玩法）：全服限时协力防御战

- 管理员 /开启巢穴入侵：30 分钟窗口，全服修士 /驰援巢穴 迎战浪潮妖兽
- 每场胜利的"镇压伤害"计入全服镇压值（原子数值累加，目标 = 全服玩家数 × 2000，下限 5 万）
- 镇压值达标 → 即刻胜利结算：全服每位修士 5000 灵石 + 8000 修为，贡献榜 Top3 追加洗练石
- 到期未达标 → 妖兽洗劫：全服灵石 -5%（下限保 1000）—— 群体共担，人人有责
- 状态 3 个键（nest_state JSON / nest_progress 数值 / nest_dmg_{eid}_{uid}），无新表；
  结算 CAS 抢占防双发；过期结算惰性触发（状态/驰援时检查）
"""

import json
import random
import time
from typing import Tuple, Optional

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["NestDefenseManager"]


class NestDefenseManager:
    """妖兽巢穴：倾巢之下无完卵，驰援者功在千秋"""

    STATE_KEY = "nest_state"
    PROGRESS_KEY = "nest_progress"
    DURATION = 30 * 60
    PER_CAPITA = 2000
    MIN_TARGET = 50000
    DAILY_HUNTS = 3
    VICTORY_GOLD, VICTORY_EXP = 5000, 8000
    RAID_LOSS_RATE = 0.05
    MIN_KEEP = 1000

    WAVE_NAMES = ["妖潮先锋", "兽潮中军", "巢穴守卫", "狂暴妖将"]

    def __init__(self, db: DataBase, config_manager=None, storage_ring_mgr=None):
        self.db = db
        self.config_manager = config_manager
        self.storage_ring_mgr = storage_ring_mgr

    def _dmg_prefix(self, event_id: str) -> str:
        return f"nest_dmg_{event_id}_"

    async def get_state(self) -> Optional[dict]:
        raw = await self.db.ext.get_system_config(self.STATE_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        return data

    async def get_active_state(self) -> Optional[dict]:
        """仅返回进行中的活动状态；已结算终态（open=False）视为无活动。

        v3.56.0 修复：终态保留 open=False 供查询/排障，但不再视为进行中，
        否则活动永久卡死且过期结算可被反复触发（每次全服扣 5%）。
        """
        data = await self.get_state()
        if not data or data.get("open") is False:
            return None
        return data

    async def start(self) -> Tuple[bool, str]:
        """管理员开启（事务内检查并原子写入状态与进度，防并发重复开启）"""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw_state = await self.db.ext.get_system_config(self.STATE_KEY)
            if raw_state:
                try:
                    old_state = json.loads(raw_state)
                except (json.JSONDecodeError, TypeError):
                    old_state = None
                if isinstance(old_state, dict) and old_state.get("open") is not False:
                    await self.db.conn.rollback()
                    return False, "❌ 妖兽巢穴入侵已在进行中！/巢穴状态 查看。"
            players = await self.db.get_all_players()
            target = max(self.MIN_TARGET, len(players) * self.PER_CAPITA)
            now = int(time.time())
            state = {
                "event_id": str(now),
                "monster": random.choice(self.WAVE_NAMES),
                "end_ts": now + self.DURATION,
                "target": target,
            }
            for key, value in (
                (self.STATE_KEY, json.dumps(state, ensure_ascii=False)),
                (self.PROGRESS_KEY, "0"),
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
        return True, (
            "🐗【天道警示】妖兽巢穴异动，兽潮倾巢而出！\n"
            "━━━━━━━━━━━━━━━\n"
            f"👹 妖兽：{state['monster']} 率兽潮冲击修仙界！\n"
            f"⏳ 镇压窗口：30 分钟\n"
            f"🎯 全服镇压目标：{target:,} 点镇压值\n"
            "━━━━━━━━━━━━━━━\n"
            f"💡 全服修士 /驰援巢穴 迎战（每日{self.DAILY_HUNTS}次）！\n"
            "💡 镇压成功：全服 5000 灵石 + 8000 修为，贡献榜 Top3 追加洗练石\n"
            "💀 镇压失败：妖兽洗劫，全服灵石 -5%！"
        )

    async def _settle(self, state: dict, success: bool) -> str:
        """抢占结算权并原子完成发奖/洗劫、Top3 洗练石入库与状态清理"""
        await self.db.ext.ensure_system_config_table()
        old_raw = json.dumps(state, ensure_ascii=False)
        new_raw = json.dumps({**state, "open": False}, ensure_ascii=False)
        top_entries = []
        await self.db.begin_immediate()
        try:
            cur = await self.db.conn.execute(
                "UPDATE system_config SET value = ?, updated_at = ? "
                "WHERE key = ? AND value = ?",
                (new_raw, int(time.time()), self.STATE_KEY, old_raw),
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return ""
            event_id = state["event_id"]
            prefix = self._dmg_prefix(event_id)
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
                    ranking.append((uid, int(value)))
                except (TypeError, ValueError):
                    continue
            ranking.sort(key=lambda x: -x[1])

            if success:
                await self.db.conn.execute(
                    "UPDATE players SET gold = gold + ?, experience = experience + ?",
                    (self.VICTORY_GOLD, self.VICTORY_EXP),
                )
                medals = {0: ("🥇", 2), 1: ("🥈", 1), 2: ("🥉", 1)}
                for i, (uid, dmg) in enumerate(ranking[:3]):
                    medal, stones = medals[i]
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
                                logger.error(f"[巢穴] Top{i + 1} 洗练石发放失败: {smsg}")
                        except Exception as e:
                            logger.error(f"[巢穴] Top{i + 1} 洗练石发放失败: {e}")
                    top_entries.append((medal, dmg, name, stones))
            else:
                await self.db.conn.execute(
                    "UPDATE players SET gold = MAX(?, gold - CAST(gold * ? AS INTEGER))",
                    (self.MIN_KEEP, self.RAID_LOSS_RATE),
                )
            await self.db.conn.execute(
                "DELETE FROM system_config WHERE key GLOB ?", (prefix + "*",)
            )
            await self.db.conn.execute(
                "DELETE FROM system_config WHERE key = ?", (self.PROGRESS_KEY,)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        if success:
            extra = []
            for medal, dmg, name, stones in top_entries:
                extra.append(f"{medal} {name}：镇压 {dmg:,} → 洗练石x{stones}")
            lines = [
                "🎉【兽潮平定】全服修士同心，妖兽巢穴被彻底荡平！",
                f"🏆 全服每位修士获得：{self.VICTORY_GOLD:,} 灵石 + {self.VICTORY_EXP:,} 修为",
            ]
            lines.extend(extra)
            lines.append("💡 妖兽余孽已远遁，感谢每一位驰援的道友！")
            return "\n".join(lines)

        return (
            f"💀【妖兽洗劫】镇压失败！{state['monster']} 率兽潮洗劫了修仙界……\n"
            f"💸 全服修士灵石损失 {int(self.RAID_LOSS_RATE * 100)}%（保底留存 {self.MIN_KEEP:,}）\n"
            "💡 妖兽退去，下一次入侵请众志成城！"
        )

    async def _check_expire(self, state: dict) -> Optional[str]:
        """惰性过期结算"""
        if time.time() <= int(state.get("end_ts", 0)):
            return None
        progress = await self.db.ext.syscfg_get_number(self.PROGRESS_KEY)
        return await self._settle(state, progress >= int(state.get("target", 1)))

    async def contribute(self, player: Player) -> Tuple[bool, str]:
        """驰援巢穴：迎战浪潮妖兽，胜利的伤害计入镇压值（次数占用与记账单事务）
        v3.97.0：战斗属性与战斗移入事务，按最新玩家快照计入传承/装备功法特效/称号/灵兽/配置五行。"""
        uid = player.user_id
        state = await self.get_active_state()
        if not state:
            return False, "🌫 当前没有妖兽巢穴入侵。留意管理员开启！"
        expire_msg = await self._check_expire(state)
        if expire_msg:
            return True, expire_msg
        # v3.56.0：并发结算后状态已置为终态（open=False），不能再按旧快照继续贡献
        state = await self.get_active_state()
        if not state:
            return True, "🌫 本次妖兽巢穴入侵已结算，敬请期待下一次开启！"

        event_id = state["event_id"]
        cnt_key = f"nest_cnt_{event_id}_{uid}"
        if await self.db.ext.syscfg_get_number(cnt_key) >= self.DAILY_HUNTS:
            return False, f"❌ 今日驰援次数已用尽（每日 {self.DAILY_HUNTS} 次）。"

        try:
            from .combat_manager import CombatManager, CombatStats
            from .combat_snapshot import build_player_combat_stats
            cm = CombatManager()
        except Exception as e:
            logger.error(f"[巢穴] 加载战斗组件失败: {e}")
            return False, "❌ 战场暂时关闭，请稍后再试。"

        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw_state = await self.db.ext.get_system_config(self.STATE_KEY)
            try:
                current_state = json.loads(raw_state) if raw_state else None
            except (json.JSONDecodeError, TypeError):
                current_state = None
            if (
                not isinstance(current_state, dict)
                or current_state.get("open") is False
                or str(current_state.get("event_id")) != str(event_id)
            ):
                await self.db.conn.rollback()
                return True, "🌫 本次妖兽巢穴入侵已结算，敬请期待下一次开启！"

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
                return False, f"❌ 今日驰援次数已用尽（每日 {self.DAILY_HUNTS} 次）。"

            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"

            p_stats = await build_player_combat_stats(
                self.db, fresh, cm, self.config_manager,
                storage_ring_mgr=self.storage_ring_mgr,
            )
            lv = int(fresh.level_index or 0)
            wave_hp = int((400 + 200 * lv) * random.uniform(0.9, 1.4))
            wave_atk = int((50 + 40 * lv) * random.uniform(0.9, 1.3))
            wave = CombatStats(
                user_id="wave", name=f"{state['monster']}·浪潮兵",
                hp=wave_hp, max_hp=wave_hp, mp=0, max_mp=0,
                atk=wave_atk, defense=4 + 5 * lv, crit_rate=8,
            )
            result = cm.player_vs_boss(p_stats, wave)
            win = result.get("winner") == uid
            damage = max(1, int(wave_hp * 1.2)) if win else 0
            dmg_key = self._dmg_prefix(event_id) + uid
            target = int(current_state.get("target", state.get("target", 1)) or 1)

            if not win:
                await self.db.conn.commit()
                progress = await self.db.ext.syscfg_get_number(self.PROGRESS_KEY)
                return True, (
                    f"💔 你被浪潮妖兽击退了！\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"📊 全服镇压值：{progress:,} / {target:,}\n"
                    f"💡 整备再战（/强化 /服丹），每日还有 {self.DAILY_HUNTS} 次机会"
                )

            raw_progress = await self.db.ext.get_system_config(self.PROGRESS_KEY)
            try:
                old_progress = int(raw_progress) if raw_progress not in (None, "") else 0
            except (TypeError, ValueError):
                old_progress = 0
            raw_dmg = await self.db.ext.get_system_config(dmg_key)
            try:
                old_dmg = int(raw_dmg) if raw_dmg not in (None, "") else 0
            except (TypeError, ValueError):
                old_dmg = 0
            new_progress = old_progress + damage
            my_total = old_dmg + damage
            for key, value in (
                (self.PROGRESS_KEY, str(new_progress)),
                (dmg_key, str(my_total)),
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
        remain = max(0, target - new_progress)

        lines = [
            f"⚔️【驰援巢穴】你击溃了{state['monster']}·浪潮兵！",
            "━━━━━━━━━━━━━━━",
            f"💥 镇压伤害：+{damage:,}",
            f"🧮 你的累计镇压：{my_total:,}",
            f"📊 全服镇压值：{new_progress:,} / {target:,}",
        ]
        if new_progress >= target:
            settle_msg = await self._settle(state, True)
            if settle_msg:
                fresh = await self.db.get_player_by_id(uid)
                if fresh:
                    for field in ("gold", "experience", "storage_ring_items"):
                        if hasattr(fresh, field):
                            setattr(player, field, getattr(fresh, field))
                lines.append(settle_msg)
                return True, "\n".join(lines)
        pct = min(100.0, new_progress * 100.0 / max(1, target))
        lines.append(f"⏳ 镇压进度：{pct:.1f}%（还差 {remain:,}）")
        return True, "\n".join(lines)

    async def get_status(self) -> str:
        state = await self.get_active_state()
        if not state:
            return "🌫 当前没有妖兽巢穴入侵。管理员可 /开启巢穴入侵。"
        expire_msg = await self._check_expire(state)
        if expire_msg:
            return expire_msg
        state = await self.get_active_state()
        if not state:
            return "🌫 本次妖兽巢穴入侵已结算，敬请期待下一次开启！"
        progress = await self.db.ext.syscfg_get_number(self.PROGRESS_KEY)
        target = int(state.get("target", 1))
        remain = max(0, int(state.get("end_ts", 0)) - int(time.time()))
        pct = min(100.0, progress * 100.0 / max(1, target))
        filled = int(pct // 5)
        bar = "█" * filled + "░" * (20 - filled)
        return (
            f"🐗【巢穴入侵·{state['monster']}】\n"
            "━━━━━━━━━━━━━━━\n"
            f"镇压值 [{bar}] {pct:.1f}%\n"
            f"📊 {progress:,} / {target:,}\n"
            f"⏳ 剩余：{remain // 60} 分 {remain % 60} 秒\n"
            "━━━━━━━━━━━━━━━\n"
            f"💡 /驰援巢穴 迎战浪潮妖兽（每日{self.DAILY_HUNTS}次）\n"
            f"💡 胜利伤害计入镇压值，达标全服有奖、失败全服洗劫！"
        )
