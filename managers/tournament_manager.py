# managers/tournament_manager.py
"""斗法台锦标赛：周期性全自动单败淘汰赛（v3.21.0 新玩法）

节奏：
- 周一 00:00 ～ 周四 24:00 报名期（/斗法台 报名，报名费 5000，上限 32 人）
- 周五起任意一次主控定时检查触发 run()：按报名顺序配对（32/16/8 强补空位轮空），
  全部轮次用天道压制规则（combat_manager.player_vs_player_balanced）自动模拟，
  每轮之间无需玩家在线
- 奖励：冠军 10 万灵石 + 10 万修为；亚军 3 万灵石；四强各 1 万灵石
- 状态全存 system_config（JSON），周 key 隔离自动开新届
"""

import json
import random
import time
from typing import Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["TournamentManager"]


class TournamentManager:
    """斗法台锦标赛"""

    ENTRY_FEE = 5000
    MAX_PLAYERS = 32
    SIGNUP_DAYS = (0, 1, 2, 3)   # 周一(0)～周四(3) 报名
    RUN_DAYS = (4, 5, 6)         # 周五(4)起可开赛
    CHAMPION_GOLD = 100000
    CHAMPION_EXP = 100000
    RUNNER_UP_GOLD = 30000
    SEMI_GOLD = 10000

    def __init__(self, db: DataBase, config_manager=None):
        self.db = db
        self.config_manager = config_manager

    # ===== 存取 =====

    def _week_key(self) -> str:
        return f"tnm_week_{time.strftime('%G%V')}"

    async def _load_state(self) -> dict:
        raw = await self.db.ext.get_system_config(self._week_key())
        if not raw:
            return {"phase": "signup", "players": [], "champion": None, "log": []}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"phase": "signup", "players": []}
        except (json.JSONDecodeError, TypeError):
            return {"phase": "signup", "players": []}

    async def _save_state(self, state: dict):
        await self.db.ext.set_system_config(self._week_key(), json.dumps(state, ensure_ascii=False))

    def _weekday(self) -> int:
        return time.localtime().tm_wday

    # ===== 报名 =====

    async def signup(self, player: Player) -> Tuple[bool, str]:
        """/斗法台 报名
        v3.23.0：CAS 登记失败自动退费；并发报名不再吞钱"""
        if self._weekday() not in self.SIGNUP_DAYS:
            return False, "❌ 报名时间为每周一至周四，周五自动开赛。"
        # v3.56.0 修复：重读届次状态、报名资格校验、条件扣报名费、写入报名表放进同一事务
        # （原实现 CAS 写入报名表先提交、再单独扣费：扣费失败/中途崩溃则免费参赛，
        #  且重试期间会出现"已报名"却没扣费的窗口）
        await self.db.ext.ensure_system_config_table()
        key = self._week_key()
        await self.db.begin_immediate()
        try:
            raw = await self.db.ext.get_system_config(key)
            state = None
            if raw:
                try:
                    state = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    state = None
            if not isinstance(state, dict):
                state = {"phase": "signup", "players": [], "champion": None, "log": []}
            if state.get("phase") != "signup":
                await self.db.conn.rollback()
                return False, "❌ 本届锦标赛已开赛，请下届再来。"
            players = state.setdefault("players", [])
            if not isinstance(players, list):
                players = []
                state["players"] = players
            if player.user_id in players:
                await self.db.conn.rollback()
                return False, "❌ 你已报名本届斗法台。"
            if len(players) >= self.MAX_PLAYERS:
                await self.db.conn.rollback()
                return False, f"❌ 报名已满（上限 {self.MAX_PLAYERS} 人）。"

            # 条件原子扣报名费（防透支/防超扣）；余额提示按事务内最新 DB 值
            fresh = await self.db.get_player_by_id(player.user_id)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            if not await self.db.deduct_player_gold_if(player.user_id, self.ENTRY_FEE, commit=False):
                balance = int(fresh.gold or 0)
                await self.db.conn.rollback()
                return False, f"❌ 报名费 {self.ENTRY_FEE:,} 灵石不足（当前持有 {balance:,}）。"

            new_state = dict(state)
            new_state["players"] = players + [player.user_id]
            await self.db.ext.set_system_config(
                key, json.dumps(new_state, ensure_ascii=False), commit=False
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        fresh_after = await self.db.get_player_by_id(player.user_id)
        if fresh_after:
            player.gold = int(fresh_after.gold or 0)
        else:
            player.gold = max(0, int(fresh.gold or 0) - self.ENTRY_FEE)
        return True, (
            f"⚔️ 报名成功！本届斗法台已有 {len(new_state['players'])}/{self.MAX_PLAYERS} 人。\n"
            f"━━━━━━━━━━━━━━━\n"
            f"周五自动开赛，天道压制规则（境界差距被抹平，人人有机会）。\n"
            f"冠军：{self.CHAMPION_GOLD:,} 灵石 + {self.CHAMPION_EXP:,} 修为！"
        )


    async def _settle_signup_only(self) -> str:
        """开赛日报名不足 2 人：事务内重读届次，置 done 并退回所有报名费；空届次仅置 done。
        返回结算文本（空=本轮无操作，例如期间已有人补足报名）。"""
        key = self._week_key()
        await self.db.begin_immediate()
        try:
            raw = await self.db.ext.get_system_config(key)
            cur = None
            if raw:
                try:
                    cur = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    cur = None
            if not isinstance(cur, dict) or cur.get("phase") != "signup":
                await self.db.conn.rollback()
                return ""
            cur_players = []
            for u in (cur.get("players") or []):
                if not u:
                    continue
                if await self.db.get_player_by_id(u):
                    cur_players.append(u)
            if len(cur_players) >= 2:
                # 期间已有两人以上真实报名：留给开赛逻辑处理
                await self.db.conn.rollback()
                return ""
            done_state = {**cur, "phase": "done", "players": []}
            await self.db.ext.set_system_config(
                key, json.dumps(done_state, ensure_ascii=False), commit=False
            )
            for uid in cur_players:
                await self.db.add_player_gold(uid, self.ENTRY_FEE, commit=False)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        if cur_players:
            return "⚔️ 本届斗法台报名不足 2 人，报名费已全数退回。"
        return ""

    # ===== 开赛（定时触发） =====

    async def run(self) -> str:
        """主控定时调用：报名期结束（周五起）自动开赛。返回结算广播文本（空=无事）。
        v3.23.0：不再依赖当天 weekday——扫描所有未决届次（含停服跨周遗漏的旧 key），一律补开赛/退费。"""
        try:
            # 1) 当前周：到开赛日即开赛
            if self._weekday() in self.RUN_DAYS:
                state = await self._load_state()
                if state.get("phase") == "signup":
                    players = []
                    for u in state.get("players", []):
                        if not u:
                            continue
                        if await self.db.get_player_by_id(u):
                            players.append(u)
                    if len(players) >= 2:
                        # v3.25.5 幂等：CAS 先把届次置为 running 抢占开赛权，
                        # 防止并发双 tick 各跑一套 bracket 双发冠军奖
                        started = await self.db.ext.syscfg_cas(
                            self._week_key(),
                            json.dumps({**state, "phase": "running"}, ensure_ascii=False),
                            json.dumps(state, ensure_ascii=False),
                        )
                        if not started:
                            return ""
                        state["phase"] = "running"
                        try:
                            return await self._run_bracket(state, players)
                        except Exception as run_err:
                            # v3.89.0：开赛中途失败（结算事务已回滚）时把 running 回退为 signup，
                            # 让下一次定时 tick 可以重试，避免届次永久卡在 running 无人获奖
                            try:
                                raw_now = await self.db.ext.get_system_config(self._week_key())
                                try:
                                    cur = json.loads(raw_now) if raw_now else None
                                except (json.JSONDecodeError, TypeError):
                                    cur = None
                                if isinstance(cur, dict) and cur.get("phase") == "running":
                                    restored = {**cur, "phase": "signup"}
                                    await self.db.ext.syscfg_cas(
                                        self._week_key(),
                                        json.dumps(restored, ensure_ascii=False),
                                        raw_now,
                                    )
                            except Exception as revert_err:
                                logger.warning(f"[tournament] 开赛失败回退报名态异常: {revert_err}")
                            logger.error(f"[tournament] 开赛失败，已回退报名态待重试: {run_err}")
                            raise
                    # v3.56.0 修复：人数不足退费/空届次收尾改单事务（事务内重读+条件写入+
                    # 逐人退款同事务），原实现 CAS 置 done 先提交、再逐人退款：中途失败该届已
                    # 标记结束，报名费再也退不回去
                    return await self._settle_signup_only()
            # 2) 停服跨周兜底：扫描旧的未决届次（phase=signup 的历史周 key），退费了结
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key LIKE 'tnm_week_%'"
            ) as cursor:
                rows = await cursor.fetchall()
            current_key = self._week_key()
            for key, raw in rows:
                if key == current_key:
                    continue
                try:
                    old = json.loads(raw) if raw else None
                except Exception:
                    continue
                if isinstance(old, dict) and old.get("phase") == "signup" and old.get("players"):
                    # v3.56.0 修复：事务内重读旧届状态、条件置 done、逐人退款同事务提交
                    await self.db.begin_immediate()
                    try:
                        raw2 = await self.db.ext.get_system_config(key)
                        old2 = None
                        if raw2:
                            try:
                                old2 = json.loads(raw2)
                            except Exception:
                                old2 = None
                        if not (isinstance(old2, dict) and old2.get("phase") == "signup" and old2.get("players")):
                            await self.db.conn.rollback()
                            continue
                        old_players = []
                        for u in (old2.get("players") or []):
                            if not u:
                                continue
                            if await self.db.get_player_by_id(u):
                                old_players.append(u)
                        old_done = {**old2, "phase": "done", "players": []}
                        await self.db.ext.set_system_config(
                            key, json.dumps(old_done, ensure_ascii=False), commit=False
                        )
                        for uid in old_players:
                            await self.db.add_player_gold(uid, self.ENTRY_FEE, commit=False)
                        await self.db.conn.commit()
                    except Exception:
                        await self.db.conn.rollback()
                        raise
                    logger.info(f"[tournament] 遗漏届次已退费了结: {key}")
                    return "⚔️ 上届斗法台因停服未能开赛，全部报名费已退回，敬请谅解。"
            return ""
        except Exception as e:
            logger.error(f"斗法台开赛异常: {e}")
            return ""

    async def _build_stats(self, player: Player):
        """构建完整战斗属性（v3.97.0：统一计入传承/装备功法特效/称号/灵兽/配置五行）"""
        from .combat_snapshot import build_player_combat_stats
        return await build_player_combat_stats(
            self.db, player, config_manager=getattr(self, "config_manager", None),
        )

    async def _run_bracket(self, state: dict, players: list) -> str:
        """配对 + 逐轮模拟 + 结算"""
        random.shuffle(players)
        # 补齐到 2 的幂：轮空
        size = 1
        while size < len(players):
            size *= 2
        bracket = players + [None] * (size - len(players))

        log_lines = []
        final_loser = None
        semi_losers = []
        round_no = 0
        while len([p for p in bracket if p]) > 1:
            round_no += 1
            next_round = []
            round_names = []
            is_final = len([p for p in bracket if p]) == 2
            is_semi = len([p for p in bracket if p]) == 4
            i = 0
            while i < len(bracket):
                a_id = bracket[i]
                b_id = bracket[i + 1] if i + 1 < len(bracket) else None
                i += 2
                if a_id is None and b_id is None:
                    continue
                if a_id is None:
                    next_round.append(b_id)
                    continue
                if b_id is None:
                    next_round.append(a_id)
                    round_names.append(f"{await self._name(a_id)} 轮空")
                    continue
                # 模拟一战
                pa = await self.db.get_player_by_id(a_id)
                pb = await self.db.get_player_by_id(b_id)
                if not pa and not pb:
                    continue
                if not pa:
                    next_round.append(b_id)
                    round_names.append(f"{await self._name(b_id)} 胜（对手失格）")
                    continue
                if not pb:
                    next_round.append(a_id)
                    round_names.append(f"{await self._name(a_id)} 胜（对手失格）")
                    continue
                s1 = await self._build_stats(pa)
                s2 = await self._build_stats(pb)
                result = self._combat().player_vs_player_balanced(s1, s2)
                winner = result.get("winner")
                if winner not in (a_id, b_id):
                    winner = random.choice([a_id, b_id])  # 平局随机
                loser = b_id if winner == a_id else a_id
                next_round.append(winner)
                round_names.append(f"{await self._name(winner)} 击败 {await self._name(loser)}")
                if is_final:
                    final_loser = loser
                elif is_semi:
                    semi_losers.append(loser)
            log_lines.append(f"【第{round_no}轮】" + "；".join(round_names))
            bracket = next_round + [None] * (len(next_round) % 2)

        champion = next((p for p in bracket if p), None)
        state["phase"] = "done"
        state["champion"] = champion
        state["runner_up"] = final_loser
        state["log"] = log_lines

        # v3.56.0 修复：届次置 done 与冠军/亚军/四强奖励放进同一事务
        # （原实现先保存 done 状态提交，再逐笔发奖：中途失败该届已结束，奖励永久漏发）
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            raw_now = await self.db.ext.get_system_config(self._week_key())
            try:
                cur_state = json.loads(raw_now) if raw_now else None
            except Exception:
                cur_state = None
            if not isinstance(cur_state, dict):
                cur_state = {"phase": "running", "players": list(players)}
            merged = {**cur_state, **state}
            await self.db.ext.set_system_config(
                self._week_key(), json.dumps(merged, ensure_ascii=False), commit=False
            )
            if champion:
                await self.db.add_player_gold(champion, self.CHAMPION_GOLD, commit=False)
                await self.db.add_player_exp(champion, self.CHAMPION_EXP, commit=False)
            if final_loser:
                await self.db.add_player_gold(final_loser, self.RUNNER_UP_GOLD, commit=False)
            for uid in semi_losers[:2]:
                await self.db.add_player_gold(uid, self.SEMI_GOLD, commit=False)
            champ_name = "虚位"
            if champion:
                champ_name = await self._name(champion)
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        lines = [
            "⚔️【斗法台锦标赛】落幕！",
            "━━━━━━━━━━━━━━━",
        ]
        lines.extend(log_lines[-3:])
        lines.append("━━━━━━━━━━━━━━━")
        lines.append(f"🏆 本届冠军：【{champ_name}】")
        lines.append(f"奖励：{self.CHAMPION_GOLD:,} 灵石 + {self.CHAMPION_EXP:,} 修为！")
        lines.append("💡 下周一 /斗法台 报名，卷土重来！")
        return "\n".join(lines)

    def _combat(self):
        from ..managers.combat_manager import CombatManager
        return CombatManager()

    async def _name(self, uid: str) -> str:
        p = await self.db.get_player_by_id(uid)
        return (p.user_name if p else None) or uid[:8]

    # ===== 查询 =====

    async def handle_board(self, event) -> str:
        """/斗法台 查看状态"""
        state = await self._load_state()
        wd = self._weekday()
        phase = state.get("phase", "signup")
        lines = ["⚔️【斗法台锦标赛】", "━━━━━━━━━━━━━━━"]
        if phase == "signup":
            lines.append(f"📋 报名期（周一～周四）· 已报名 {len(state.get('players', []))}/{self.MAX_PLAYERS} 人")
            lines.append(f"💰 报名费 {self.ENTRY_FEE:,} 灵石 · 周五自动开赛")
            lines.append("💡 /斗法台 报名")
        elif phase == "running":
            # v3.25.5：开赛幂等引入的中间态，补显示
            lines.append("⚔️ 本届斗法台正在激战，天机推演中……结果将在结算后公布。")
        elif phase == "done":
            champ = state.get("champion")
            champ_name = await self._name(champ) if champ else "虚位以待"
            lines.append(f"🏆 上届冠军：{champ_name}")
            lines.append("下周一重新开放报名。")
        if wd in self.RUN_DAYS and phase == "signup":
            lines.append("⚡ 周五已至，即将自动开赛！")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("规则：天道压制（境界抹平）单败淘汰，全服观战")
        return "\n".join(lines)
