# managers/season_manager.py
"""天骄榜赛季系统 v6.18 - 90 天一届，按赛季内修为增量排名发奖"""
import json
import time
from typing import Optional, List, Tuple

from astrbot.api import logger
from ..data.data_manager import DataBase
from ..models import Player
from .title_manager import TitleManager

__all__ = ["SeasonManager"]

# 状态存 system_config：
#   season_state        = JSON {season_no, start_ts, end_ts}
#   season_exp_{no}     = JSON {user_id: 赛季内修为增量}
SEASON_STATE_KEY = "season_state"
SEASON_DURATION = 90 * 24 * 3600  # 赛季周期 90 天


class SeasonManager:
    """天骄榜赛季：全服按自然周期开届，统计修为增量并周期结算。

    - record_exp_gain 设计为可高频调用，内部完全 try/except 无副作用
    - 赛季数据按 season_no 隔离，结算后清空旧 key
    """

    def __init__(self, db: DataBase):
        self.db = db
        self.title_manager = TitleManager(db)

    # ================= 内部工具 =================

    def _exp_key(self, season_no: int) -> str:
        return f"season_exp_{season_no}"

    async def _load_state(self) -> Optional[dict]:
        try:
            raw = await self.db.ext.get_system_config(SEASON_STATE_KEY)
            data = json.loads(raw) if raw else None
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    async def _save_state(self, state: dict):
        await self.db.ext.set_system_config(SEASON_STATE_KEY, json.dumps(state, ensure_ascii=False))

    async def _load_exp(self, season_no: int) -> dict:
        try:
            raw = await self.db.ext.get_system_config(self._exp_key(season_no))
            data = json.loads(raw) if raw else None
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    async def _save_exp(self, season_no: int, data: dict):
        await self.db.ext.set_system_config(self._exp_key(season_no), json.dumps(data, ensure_ascii=False))

    # ================= 核心逻辑 =================

    async def ensure_season(self) -> Optional[str]:
        """读取赛季状态，过期则结算旧赛季并开新赛季。

        返回：结算摘要文本（供主控广播）；未结算返回 None。
        v3.89.0：到期结算（标记/发奖/清旧数据/开新赛季）单事务，失败整体回滚可重试。
        """
        try:
            now = time.time()
            state = await self._load_state()

            # 首次启动：直接开第 1 届
            if not state or not isinstance(state.get("season_no"), int):
                state = {"season_no": 1, "start_ts": now, "end_ts": now + SEASON_DURATION}
                await self._save_state(state)
                return None

            # 未到期：维持当前赛季
            if now < float(state.get("end_ts", 0)):
                return None

            await self.db.ext.ensure_system_config_table()
            await self.db.begin_immediate()
            try:
                raw_state = await self.db.ext.get_system_config(SEASON_STATE_KEY)
                try:
                    cur_state = json.loads(raw_state) if raw_state else None
                except (json.JSONDecodeError, TypeError):
                    cur_state = None
                if (
                    not isinstance(cur_state, dict)
                    or not isinstance(cur_state.get("season_no"), int)
                    or now < float(cur_state.get("end_ts", 0))
                ):
                    await self.db.conn.rollback()
                    return None

                old_no = cur_state["season_no"]
                settled_key = f"season_settled_{old_no}"
                new_state = {
                    "season_no": old_no + 1,
                    "start_ts": now,
                    "end_ts": now + SEASON_DURATION,
                }
                if await self.db.ext.get_system_config(settled_key):
                    # 兼容历史已标记结算的旧数据：仅推进赛季，不重复发奖
                    await self.db.ext.set_system_config(
                        SEASON_STATE_KEY, json.dumps(new_state, ensure_ascii=False), commit=False
                    )
                    await self.db.conn.commit()
                    return None

                await self.db.ext.set_system_config(settled_key, "1", commit=False)
                summary = await self._settle(old_no, commit=False)
                await self.db.ext.set_system_config(
                    SEASON_STATE_KEY, json.dumps(new_state, ensure_ascii=False), commit=False
                )
                await self.db.conn.commit()
                return summary
            except Exception:
                await self.db.conn.rollback()
                raise
        except Exception as e:
            logger.warning(f"[season] ensure_season 异常: {e}")
            return None

    async def _settle(self, season_no: int, commit: bool = True) -> str:
        """结算第 season_no 届：按修为增量前 10 名发放奖励。"""
        exp_data = await self._load_exp_scanned(season_no)
        candidates = sorted(
            ((uid, int(v)) for uid, v in exp_data.items() if isinstance(v, (int, float)) and v > 0),
            key=lambda x: x[1], reverse=True,
        )
        ranked: List[Tuple[str, int, Player]] = []
        for uid, gain in candidates:
            player = await self.db.get_player_by_id(uid)
            if player is None:
                continue
            ranked.append((uid, gain, player))
            if len(ranked) >= 10:
                break

        lines = [
            f"🏆【第 {season_no} 届天骄榜结算】",
            "━━━━━━━━━━━━━━━",
        ]
        if not ranked:
            lines.append("本届无人登榜，天地寂寥……")
            lines.append("━━━━━━━━━━━━━━━")
            lines.append(f"🌅 第 {season_no + 1} 届天骄榜已开启，各路道友再争高下！")
            await self._clear_season_data(season_no, commit=commit)
            return "\n".join(lines)

        rank_names = ["🥇", "🥈", "🥉"] + [f"{i}." for i in range(4, 11)]
        for idx, (uid, gain, player) in enumerate(ranked):
            name = player.user_name if player else "无名散修"
            reward = await self._grant_reward(uid, player, idx + 1, commit=commit)
            lines.append(f"  {rank_names[idx]} {name}：+{gain:,} 修为 {reward}")

        lines.append("━━━━━━━━━━━━━━━")
        lines.append(f"🌅 第 {season_no + 1} 届天骄榜已开启，各路道友再争高下！")

        await self._clear_season_data(season_no, commit=commit)
        return "\n".join(lines)

    async def _grant_reward(self, uid: str, player: Optional[Player], rank: int, commit: bool = True) -> str:
        """按名次发奖，返回该名次的奖励说明文本。"""
        if rank == 1:
            gold_reward = 50000
            extra_note = ""
            # 尝试授予【当代天骄】称号；title_data 中若无该称号定义，
            # grant 返回 (False, "")，此时改为发放 30000 额外灵石代替
            if player is not None:
                ok, _msg = self.title_manager.grant(player, "当代天骄")
                if ok:
                    # grant 只改内存对象，此处将 permanent_bonus 落库
                    await self.db.update_player_fields(
                        uid, permanent_bonus=player.permanent_bonus, commit=commit
                    )
                    extra_note = "🏅获称号【当代天骄】"
                else:
                    await self.db.add_player_gold(uid, 30000, commit=commit)
                    extra_note = "（称号缺失，追加 30000 灵石）"
            else:
                # 玩家已不存在（删号），称号无法落库，按替补规则补灵石
                await self.db.add_player_gold(uid, 30000, commit=commit)
            await self.db.add_player_gold(uid, gold_reward, commit=commit)
            return f"奖励 50000 灵石{extra_note}"
        elif rank in (2, 3):
            await self.db.add_player_gold(uid, 20000, commit=commit)
            return "奖励 20000 灵石"
        else:
            await self.db.add_player_gold(uid, 8000, commit=commit)
            return "奖励 8000 灵石"

    async def _clear_season_data(self, season_no: int, commit: bool = True):
        """结算后清空旧赛季增量 key（兼容旧 JSON key 与 per-uid 数值键）。"""
        await self.db.ext.set_system_config(self._exp_key(season_no), "", commit=commit)
        await self.db.conn.execute(
            "DELETE FROM system_config WHERE key LIKE ?", (f"season_exp_{season_no}_%",)
        )
        if commit:
            await self.db.conn.commit()

    async def _load_exp_scanned(self, season_no: int) -> dict:
        """v3.23.0 统一读取：合并旧 JSON 快照与 per-uid 数值键（record_exp_gain 的新格式）。"""
        merged: dict = {}
        try:
            legacy = await self._load_exp(season_no)
            merged.update({k: int(v) for k, v in legacy.items()})
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key LIKE ?",
                (f"season_exp_{season_no}_%",)
            ) as cursor:
                rows = await cursor.fetchall()
            prefix_len = len(f"season_exp_{season_no}_")
            for key, val in rows:
                uid = key[prefix_len:]
                if uid and str(val).lstrip('-').isdigit():
                    merged[uid] = merged.get(uid, 0) + int(val)
        except Exception:
            pass
        return merged

    # ================= 高频记录接口 =================

    async def record_exp_gain(self, user_id: str, amount: int):
        """累加当前赛季修为增量（v3.23.0 改为 per-uid 原子数值键：高频调用零竞态、无整本覆写）。"""
        try:
            if not user_id or not amount or amount <= 0:
                return
            fresh = await self.db.get_player_by_id(user_id)
            if fresh is None:
                return
            state = await self._load_state()
            if not state:
                return
            season_no = state.get("season_no")
            if not isinstance(season_no, int):
                return
            await self.db.ext.syscfg_adjust_number(f"season_exp_{season_no}_{user_id}", int(amount))
        except Exception:
            pass  # 赛季记录绝不影响主流程

    # ================= 查询指令 =================

    async def handle_board(self, player: Player, event):
        """/天骄榜 指令：输出赛季编号、剩余天数、修为增量前 10。"""
        try:
            state = await self._load_state()
            if not state:
                yield event.plain_result("❌ 赛季数据尚未初始化，请稍后再试。")
                return

            season_no = state.get("season_no", 1)
            remain_days = max(0, int((float(state.get("end_ts", 0)) - time.time()) // 86400))

            lines = [
                f"🏆【天骄榜 · 第 {season_no} 届】",
                f"⏳ 距赛季结束还有 {remain_days} 天",
                "━━━━━━━━━━━━━━━",
            ]

            exp_data = await self._load_exp_scanned(season_no)
            candidates = sorted(
                ((uid, int(v)) for uid, v in exp_data.items() if isinstance(v, (int, float)) and v > 0),
                key=lambda x: x[1], reverse=True,
            )
            ranked = []
            for uid, gain in candidates:
                target = await self.db.get_player_by_id(uid)
                if target is None:
                    continue
                ranked.append((uid, gain, target))
                if len(ranked) >= 10:
                    break

            if not ranked:
                lines.append("虚位以待，尚无天骄登榜！")
            else:
                rank_names = ["🥇", "🥈", "🥉"] + [f"{i}." for i in range(4, 11)]
                for idx, (uid, gain, target) in enumerate(ranked):
                    name = target.user_name if target else "无名散修"
                    mark = " ← 你" if player and uid == player.user_id else ""
                    lines.append(f"  {rank_names[idx]} {name}：+{gain:,}{mark}")

            lines.append("━━━━━━━━━━━━━━━")
            lines.append("💡 赛季内修为增量实时累计，90 天一届；榜一可得 50000 灵石与称号【当代天骄】！")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            logger.warning(f"[season] handle_board 异常: {e}")
            yield event.plain_result("❌ 天骄榜查询失败，请稍后再试。")
