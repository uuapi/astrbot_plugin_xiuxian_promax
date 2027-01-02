# managers/title_hooks.py
"""称号颁发钩子：各玩法计数 + 统一检查授予。
计数存 system_config: title_cnt_<key>_<uid>"""
import asyncio

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["TitleHooks"]


class TitleHooks:
    def __init__(self, db: DataBase):
        self.db = db
        self.tm = None  # 懒加载 TitleManager

    def _tm(self):
        if self.tm is None:
            from .title_manager import TitleManager
            self.tm = TitleManager(self.db)
        return self.tm

    @property
    def title_manager(self):
        """公开访问器：外部组件不应调用私有方法 _tm()"""
        return self._tm()

    async def _apply(self, player: Player, fn) -> str:
        """v3.56.0：在事务内重读玩家最新 permanent_bonus 后执行授予并只写回该字段。
        原实现按调用方内存快照整段覆盖 permanent_bonus，并发时会把其他途径刚写入的
        称号/天赋/图鉴加成等覆盖丢失；也不再有"先改内存再落库"的中间态。"""
        db = self.db
        tm = self._tm()
        gate = getattr(db.conn, "_gate", None)
        in_tx = getattr(gate, "_owner", None) is asyncio.current_task()
        if not in_tx:
            await db.begin_immediate()
        try:
            fresh = await db.get_player_by_id(player.user_id)
            if fresh is None:
                if not in_tx:
                    await db.conn.rollback()
                return ""
            changed, msg = fn(tm, fresh)
            if changed:
                await db.update_player_fields(
                    fresh.user_id, permanent_bonus=fresh.permanent_bonus, commit=False
                )
            if not in_tx:
                await db.conn.commit()
        except Exception:
            if not in_tx:
                await db.conn.rollback()
            raise
        player.permanent_bonus = fresh.permanent_bonus
        return msg or ""

    async def bump(self, player: Player, key: str, count: int = 1) -> str:
        """行为计数 +1 并检查颁发。返回提示文本"""
        try:
            if await self.db.get_player_by_id(player.user_id) is None:
                return ""
            ck = f"title_cnt_{key}_{player.user_id}"
            # v3.25.5：计数改原子累加（原读-改-写并发下丢计数）
            val = await self.db.ext.syscfg_adjust_number(ck, count)

            def _grant(tm, fresh):
                m = tm.grant_by_key(fresh, key, val)
                return bool(m), m

            # 特殊映射：win_pvp 由决斗专用 key 计数
            return await self._apply(player, _grant)
        except Exception as e:
            # ★ 新增：记录异常日志，不再静默吞掉报错
            logger.exception(f"称号 bump 异常 key={key} uid={player.user_id}: {e}")
            return ""

    async def bump_value(self, player: Player, key: str, value) -> str:
        """值型颁发（如 karma/reincarnation/gold_reach/pet_level/land_level/breakthrough）"""
        try:
            def _grant(tm, fresh):
                m = tm.grant_by_key(fresh, key, value)
                return bool(m), m

            return await self._apply(player, _grant)
        except Exception as e:
            # ★ 新增：记录异常日志
            logger.exception(f"称号 bump_value 异常 key={key} uid={player.user_id}: {e}")
            return ""

    async def grant_manual(self, player: Player, title_name: str) -> str:
        """手动授予（管理员/商店等途径），同理需要落库"""
        try:
            def _grant(tm, fresh):
                return tm.grant(fresh, title_name)

            return await self._apply(player, _grant)
        except Exception as e:
            logger.exception(f"称号手动授予异常 title={title_name} uid={player.user_id}: {e}")
            return ""
