# managers/brotherhood_manager.py
"""结义系统 v3.57.0 - 玩家结义（2~5 人义结金兰）

玩法：
- /结义创建 <名称>：消耗 2000 灵石创建结义（创建者为大哥/领袖）
- /结义加入 <名称>：无结义的同道可自由加入（上限 5 人）
- /结义同心：每人每日 1 次，为结义累积「义气值」并获得个人灵石/修为；
  结义等级按义气值提升（每 100 义气升 1 级，最高 10 级），等级越高每日同心奖励越丰厚；
  升级瞬间全体现有成员同得升级礼（2000 灵石 + 5000 修为）
- /结义信息：查看结义等级、义气进度、成员与今日同心情况
- /结义列表 / /结义榜：查看全部结义与义气排行
- /结义退出：退出结义（大哥退出自动传位给最早加入的兄弟；最后一人退出自动解散）
- /结义解散 确认：仅大哥可解散
- 结义等级达到 3 / 8 解锁称号【义结金兰】/【生死之交】（karma 外的新称号路径 brotherhood_level）

约定：
- 状态全部存 system_config（JSON / 索引键），不建新表，无需数据库迁移
  brotherhood_data_<id>（JSON：name/leader/members/yixi/created）
  brotherhood_of_<uid>（玩家 → 结义 id）
  brotherhood_name_<name>（名称唯一索引 → 结义 id）
  brotherhood_tx_<id>_<YYYYMMDD>_<uid>（每日同心标记，随日键清理）
- 所有多键写操作走 BEGIN IMMEDIATE 事务，事务内只用裸 SQL / commit=False 辅助
"""

import json
import random
import time
from typing import Optional, Tuple, List

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["BrotherhoodManager"]


class BrotherhoodManager:
    """结义系统：义结金兰，同心同行"""

    MAX_MEMBERS = 5
    CREATE_COST = 2000
    NAME_MAX_LEN = 12

    LEVEL_STEP = 100
    MAX_LEVEL = 10
    DAILY_YIXI = 20

    REWARD_GOLD_BASE = 600
    REWARD_GOLD_PER_LEVEL = 300
    REWARD_EXP_BASE = 1500
    REWARD_EXP_PER_LEVEL = 800
    LEVEL_UP_GOLD = 2000
    LEVEL_UP_EXP = 5000

    DATA_PREFIX = "brotherhood_data_"
    OF_PREFIX = "brotherhood_of_"
    NAME_PREFIX = "brotherhood_name_"
    TX_PREFIX = "brotherhood_tx_"

    def __init__(self, db: DataBase):
        self.db = db

    # ===== 纯函数 =====

    @classmethod
    def level_of(cls, yixi: int) -> int:
        try:
            yixi = max(0, int(yixi))
        except (TypeError, ValueError):
            yixi = 0
        return min(cls.MAX_LEVEL, 1 + yixi // cls.LEVEL_STEP)

    @classmethod
    def next_threshold(cls, yixi: int) -> Optional[int]:
        """升至下一级所需义气值；已满级返回 None"""
        lv = cls.level_of(yixi)
        if lv >= cls.MAX_LEVEL:
            return None
        return lv * cls.LEVEL_STEP

    @classmethod
    def daily_reward(cls, level: int) -> Tuple[int, int]:
        return (
            cls.REWARD_GOLD_BASE + cls.REWARD_GOLD_PER_LEVEL * level,
            cls.REWARD_EXP_BASE + cls.REWARD_EXP_PER_LEVEL * level,
        )

    @staticmethod
    def _parse(raw: Optional[str]) -> Optional[dict]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, TypeError, ValueError):
            return None

    async def _get(self, key: str) -> Optional[str]:
        """事务内安全读取（裸 SQL，不触发任何隐式提交）"""
        async with self.db.conn.execute(
            "SELECT value FROM system_config WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def _put(self, key: str, value: str, now: int):
        await self.db.conn.execute(
            "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, now),
        )

    async def _del(self, key: str):
        await self.db.conn.execute("DELETE FROM system_config WHERE key = ?", (key,))

    async def _load_mine(self, uid: str) -> Tuple[Optional[str], Optional[dict]]:
        """读取玩家所属结义（非事务读）；数据缺失视为未结义"""
        raw_id = await self.db.ext.get_system_config(f"{self.OF_PREFIX}{uid}")
        if not raw_id:
            return None, None
        data = self._parse(await self.db.ext.get_system_config(f"{self.DATA_PREFIX}{raw_id}"))
        if not data or uid not in (data.get("members") or {}):
            return None, None
        return raw_id, data

    # ===== 创建 =====

    async def create_brotherhood(self, player: Player, name: str) -> Tuple[bool, str]:
        """创建结义（消耗 CREATE_COST 灵石）"""
        try:
            name = (name or "").strip().lstrip("/").strip()
            if not name:
                return False, "用法：/结义创建 <名称>（1~12 个字符，不含空格）"
            if len(name) > self.NAME_MAX_LEN or any(ch.isspace() for ch in name):
                return False, f"❌ 结义名需为 1~{self.NAME_MAX_LEN} 个字符且不含空格，例如：/结义创建 桃源五友"

            uid = player.user_id
            await self.db.ext.ensure_system_config_table()
            now = int(time.time())

            await self.db.begin_immediate()
            try:
                fresh_player = await self.db.get_player_by_id(uid)
                if fresh_player is None:
                    await self.db.conn.rollback()
                    return False, "❌ 玩家数据不存在，请重新踏入仙途。"
                if await self._get(f"{self.OF_PREFIX}{uid}"):
                    await self.db.conn.rollback()
                    return False, "❌ 你已有结义兄弟，先 /结义退出 再另立门户。"
                if await self._get(f"{self.NAME_PREFIX}{name}"):
                    await self.db.conn.rollback()
                    return False, f"❌ 结义名【{name}】已被占用，请换一个名字。"
                # v3.57.1 修复：同秒生成的结义 id 若与已有数据冲突则重试，避免覆盖旧结义
                bh_id = f"{now}{random.randint(1000, 9999)}"
                for _ in range(20):
                    if not await self._get(f"{self.DATA_PREFIX}{bh_id}"):
                        break
                    bh_id = f"{now}{random.randint(1000, 9999)}"
                data = {
                    "id": bh_id,
                    "name": name,
                    "leader": uid,
                    "yixi": 0,
                    "members": {uid: {"name": fresh_player.user_name or uid[:8], "joined": now}},
                    "created": now,
                }
                cur = await self.db.conn.execute(
                    "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                    (self.CREATE_COST, uid, self.CREATE_COST),
                )
                if cur.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, f"❌ 创建结义需 {self.CREATE_COST:,} 灵石，你的灵石不足。"
                await self._put(f"{self.DATA_PREFIX}{bh_id}", json.dumps(data, ensure_ascii=False), now)
                await self._put(f"{self.OF_PREFIX}{uid}", bh_id, now)
                await self._put(f"{self.NAME_PREFIX}{name}", bh_id, now)
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise

            return True, (
                f"🤝【义结金兰】结义「{name}」创立！\n"
                f"━━━━━━━━━━━━━━━\n"
                f"👑 大哥：{fresh_player.user_name or uid[:8]}\n"
                f"💸 创立耗费：{self.CREATE_COST:,} 灵石\n"
                f"👥 成员：1/{self.MAX_MEMBERS}（同道可发送 /结义加入 {name} 加入）\n"
                f"💡 每日 /结义同心 积累义气值，升级全体现有成员同得奖励；/结义信息 查看详情。"
            )
        except Exception as e:
            logger.error(f"[结义] 创建失败: {e}")
            return False, "❌ 创建结义失败，请稍后再试。"

    # ===== 加入 =====

    async def join_brotherhood(self, player: Player, name: str) -> Tuple[bool, str]:
        """加入已有结义（上限 MAX_MEMBERS 人）"""
        try:
            name = (name or "").strip().lstrip("/").strip()
            if not name:
                return False, "用法：/结义加入 <结义名>（/结义列表 查看可加入的结义）"
            uid = player.user_id
            await self.db.ext.ensure_system_config_table()
            now = int(time.time())

            await self.db.begin_immediate()
            try:
                fresh_player = await self.db.get_player_by_id(uid)
                if fresh_player is None:
                    await self.db.conn.rollback()
                    return False, "❌ 玩家数据不存在，请重新踏入仙途。"
                if await self._get(f"{self.OF_PREFIX}{uid}"):
                    await self.db.conn.rollback()
                    return False, "❌ 你已身在结义之中，不可脚踏两条船（/结义信息 查看）。"
                bh_id = await self._get(f"{self.NAME_PREFIX}{name}")
                data = self._parse(await self._get(f"{self.DATA_PREFIX}{bh_id}")) if bh_id else None
                if not data:
                    await self.db.conn.rollback()
                    return False, f"❌ 未找到名为【{name}】的结义，/结义列表 查看现有结义。"
                members = data.get("members") or {}
                if uid in members:
                    await self.db.conn.rollback()
                    return False, "❌ 你已是该结义的兄弟。"
                if len(members) >= self.MAX_MEMBERS:
                    await self.db.conn.rollback()
                    return False, f"❌ 结义「{data.get('name', name)}」已满员（{self.MAX_MEMBERS}/{self.MAX_MEMBERS}）。"
                members[uid] = {"name": fresh_player.user_name or uid[:8], "joined": now}
                data["members"] = members
                await self._put(f"{self.DATA_PREFIX}{bh_id}", json.dumps(data, ensure_ascii=False), now)
                await self._put(f"{self.OF_PREFIX}{uid}", bh_id, now)
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise

            count = len(members)
            return True, (
                f"🤝【义结金兰】你已加入结义「{data.get('name', name)}」！\n"
                f"━━━━━━━━━━━━━━━\n"
                f"👥 当前成员：{count}/{self.MAX_MEMBERS}\n"
                f"💡 每日 /结义同心 为结义积累义气值，/结义信息 查看结义详情。"
            )
        except Exception as e:
            logger.error(f"[结义] 加入失败: {e}")
            return False, "❌ 加入结义失败，请稍后再试。"

    # ===== 每日同心 =====

    async def contribute(self, player: Player) -> Tuple[bool, str]:
        """每日同心：提交义气值并领取个人奖励，升级时全体成员同得升级礼"""
        try:
            uid = player.user_id
            date = time.strftime("%Y%m%d")
            await self.db.ext.ensure_system_config_table()

            level_before = level_after = 1
            gold = exp = 0
            yixi_after = 0
            level_up = False
            bh_id = None

            await self.db.begin_immediate()
            try:
                fresh_player = await self.db.get_player_by_id(uid)
                if fresh_player is None:
                    await self.db.conn.rollback()
                    return False, "❌ 玩家数据不存在，请重新踏入仙途。"
                bh_id = await self._get(f"{self.OF_PREFIX}{uid}")
                if not bh_id:
                    await self.db.conn.rollback()
                    return False, (
                        "💢 你还未结义，何来同心？\n"
                        "💡 /结义创建 <名称> 另立门户，或 /结义加入 <名称> 投奔道友。"
                    )
                data = self._parse(await self._get(f"{self.DATA_PREFIX}{bh_id}"))
                if not data or uid not in (data.get("members") or {}):
                    await self.db.conn.rollback()
                    return False, "❌ 结义信息异常，请 /结义信息 查看或联系管理员。"

                tx_key = f"{self.TX_PREFIX}{bh_id}_{date}_{uid}"
                daily_key = f"brotherhood_daily_{uid}_{date}"
                now = int(time.time())
                # v3.57.1 修复：每人每日限次改为玩家维度日键（原键含结义 id，
                # 退会再加入另一结义可同日重复领取奖励与义气）
                cur_daily = await self.db.conn.execute(
                    "INSERT OR IGNORE INTO system_config (key, value, updated_at) VALUES (?, '1', ?)",
                    (daily_key, now),
                )
                if cur_daily.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, "✅ 今日同心已聚，明日再来（每人每日 1 次）。"
                cur = await self.db.conn.execute(
                    "INSERT OR IGNORE INTO system_config (key, value, updated_at) VALUES (?, '1', ?)",
                    (tx_key, now),
                )
                if cur.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, "✅ 今日同心已聚，明日再来（每人每日 1 次）。"

                try:
                    yixi_before = max(0, int(data.get("yixi", 0) or 0))
                except (TypeError, ValueError):
                    yixi_before = 0
                level_before = self.level_of(yixi_before)
                yixi_after = yixi_before + self.DAILY_YIXI
                level_after = self.level_of(yixi_after)
                gold, exp = self.daily_reward(level_before)

                data["yixi"] = yixi_after
                await self._put(f"{self.DATA_PREFIX}{bh_id}", json.dumps(data, ensure_ascii=False), now)
                await self.db.add_player_gold(uid, gold, commit=False)
                await self.db.add_player_exp(uid, exp, commit=False)

                if level_after > level_before:
                    level_up = True
                    member_ids = list((data.get("members") or {}).keys())
                    if member_ids:
                        placeholders = ",".join("?" * len(member_ids))
                        await self.db.conn.execute(
                            f"UPDATE players SET gold = gold + ?, experience = experience + ? "
                            f"WHERE user_id IN ({placeholders})",
                            (self.LEVEL_UP_GOLD, self.LEVEL_UP_EXP, *member_ids),
                        )
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise

            # v3.90.0：同心奖励（含升级礼）落库后同步调用方余额，避免命令回复/后续逻辑使用旧快照
            latest = await self.db.get_player_by_id(uid)
            if latest:
                player.gold = latest.gold
                player.experience = latest.experience

            title_msg = ""
            if level_up:
                # v3.57.1 修复：升级时给全体成员同步称号进度（原实现只给触发者判定，
                # 其他成员永远拿不到【义结金兰】/【生死之交】）
                try:
                    from .title_hooks import TitleHooks
                    hooks = TitleHooks(self.db)
                    for mid in list((data.get("members") or {}).keys()):
                        member = player if mid == uid else await self.db.get_player_by_id(mid)
                        if not member:
                            continue
                        granted = await hooks.bump_value(member, "brotherhood_level", level_after)
                        if granted and mid == uid:
                            title_msg = f"\n🏅 获得称号：{granted.strip()}"
                except Exception as e:
                    logger.warning(f"[结义] 称号检查失败: {e}")

            threshold = self.next_threshold(yixi_after)
            progress = (
                f"{yixi_after} / {threshold}（距 {level_after + 1} 级）"
                if threshold is not None else f"{yixi_after}（已满级）"
            )
            lines = [
                f"🤝【结义同心】结义「{data.get('name', '')}」义气 +{self.DAILY_YIXI}",
                "━━━━━━━━━━━━━━━",
                f"📈 结义义气：{progress}",
                f"🎁 你获得：{gold:,} 灵石 + {exp:,} 修为（按 Lv.{level_before} 结算）",
            ]
            if level_up:
                lines.append(
                    f"🎉 结义升至 Lv.{level_after}！全体成员同得 "
                    f"{self.LEVEL_UP_GOLD:,} 灵石 + {self.LEVEL_UP_EXP:,} 修为升级礼！"
                )
            lines.append("💡 结义等级 3 解锁称号【义结金兰】，等级 8 解锁【生死之交】。")
            if title_msg:
                lines.append(title_msg.strip())
            return True, "\n".join(lines)
        except Exception as e:
            logger.error(f"[结义] 同心失败: {e}")
            return False, "❌ 同心失败，请稍后再试。"

    # ===== 退出 =====

    async def leave_brotherhood(self, player: Player) -> Tuple[bool, str]:
        """退出结义；大哥退出传位给最早加入的兄弟，最后一人退出则解散"""
        try:
            uid = player.user_id
            await self.db.ext.ensure_system_config_table()
            now = int(time.time())
            new_leader_info = ""
            disbanded = False
            bh_name = ""

            await self.db.begin_immediate()
            try:
                fresh_player = await self.db.get_player_by_id(uid)
                if fresh_player is None:
                    await self.db.conn.rollback()
                    return False, "❌ 玩家数据不存在，请重新踏入仙途。"
                bh_id = await self._get(f"{self.OF_PREFIX}{uid}")
                if not bh_id:
                    await self.db.conn.rollback()
                    return False, "❌ 你尚未结义，无义可断。"
                data = self._parse(await self._get(f"{self.DATA_PREFIX}{bh_id}"))
                if not data:
                    # v3.57.1 修复：异常分支必须提交解绑，原实现先删键再回滚导致绑定残留
                    await self._del(f"{self.OF_PREFIX}{uid}")
                    await self.db.conn.commit()
                    return False, "❌ 结义信息异常，已为你解除绑定，请查看 /结义信息。"
                await self._del(f"{self.OF_PREFIX}{uid}")

                bh_name = data.get("name", "")
                members = dict(data.get("members") or {})
                members.pop(uid, None)

                if not members:
                    disbanded = True
                    await self._del(f"{self.DATA_PREFIX}{bh_id}")
                    if bh_name:
                        await self._del(f"{self.NAME_PREFIX}{bh_name}")
                else:
                    if data.get("leader") == uid:
                        new_leader = min(
                            members, key=lambda k: members[k].get("joined", 0)
                        )
                        data["leader"] = new_leader
                        new_leader_info = (
                            (members[new_leader] or {}).get("name") or new_leader[:8]
                        )
                    data["members"] = members
                    await self._put(
                        f"{self.DATA_PREFIX}{bh_id}",
                        json.dumps(data, ensure_ascii=False),
                        now,
                    )
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise

            if disbanded:
                return True, (
                    f"👋 你已退出结义「{bh_name}」，因再无他人，结义自动解散。\n"
                    f"💡 可重新 /结义创建 <名称> 或 /结义加入 <名称>。"
                )
            msg = f"👋 你已退出结义「{bh_name}」，从此义断情绝（义气值保留在结义中）。"
            if new_leader_info:
                msg += f"\n👑 大哥已由【{new_leader_info}】接任。"
            return True, msg
        except Exception as e:
            logger.error(f"[结义] 退出失败: {e}")
            return False, "❌ 退出结义失败，请稍后再试。"

    # ===== 解散 =====

    async def disband_brotherhood(self, player: Player, confirm: bool = False) -> Tuple[bool, str]:
        """解散结义（仅大哥；需 confirm=True 二次确认）"""
        try:
            uid = player.user_id
            await self.db.ext.ensure_system_config_table()

            bh_id, data = await self._load_mine(uid)
            if not bh_id or not data:
                return False, "❌ 你尚未结义，无义可散。"
            if data.get("leader") != uid:
                return False, "❌ 只有结义大哥才能解散结义。"
            if not confirm:
                return False, (
                    f"⚠️ 解散结义「{data.get('name', '')}」将清空全部义气值并解除所有兄弟关系。\n"
                    f"💡 确认解散请发送：/结义解散 确认"
                )

            await self.db.begin_immediate()
            try:
                fresh_player = await self.db.get_player_by_id(uid)
                if fresh_player is None:
                    await self.db.conn.rollback()
                    return False, "❌ 玩家数据不存在，请重新踏入仙途。"
                fresh = self._parse(await self._get(f"{self.DATA_PREFIX}{bh_id}"))
                if not fresh:
                    await self.db.conn.rollback()
                    return False, "❌ 结义已不存在。"
                if fresh.get("leader") != uid:
                    await self.db.conn.rollback()
                    return False, "❌ 只有结义大哥才能解散结义。"
                bh_name = fresh.get("name", "")
                for member_id in (fresh.get("members") or {}).keys():
                    await self._del(f"{self.OF_PREFIX}{member_id}")
                if bh_name:
                    await self._del(f"{self.NAME_PREFIX}{bh_name}")
                await self._del(f"{self.DATA_PREFIX}{bh_id}")
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise

            return True, (
                f"💥 结义「{bh_name}」已解散，从此各奔仙途。\n"
                f"💡 所有成员已恢复自由身，可重新结义。"
            )
        except Exception as e:
            logger.error(f"[结义] 解散失败: {e}")
            return False, "❌ 解散结义失败，请稍后再试。"

    # ===== 信息 / 列表 / 榜单 =====

    async def get_info_text(self, player: Player) -> str:
        try:
            uid = player.user_id
            bh_id, data = await self._load_mine(uid)
            if not bh_id or not data:
                return (
                    "🤝 你尚未结义，孤身一人闯仙途。\n"
                    "━━━━━━━━━━━━━━━\n"
                    f"💡 /结义创建 <名称>（{self.CREATE_COST:,} 灵石，最多 {self.MAX_MEMBERS} 人）\n"
                    "💡 /结义加入 <名称>（/结义列表 查看现有结义）\n"
                    "💡 /结义榜 查看全服结义义气排行"
                )

            try:
                yixi = max(0, int(data.get("yixi", 0) or 0))
            except (TypeError, ValueError):
                yixi = 0
            level = self.level_of(yixi)
            threshold = self.next_threshold(yixi)
            members = data.get("members") or {}
            leader = data.get("leader")
            date = time.strftime("%Y%m%d")
            gold_preview, exp_preview = self.daily_reward(level)

            lines = [
                f"🤝【结义·{data.get('name', '未命名')}】",
                "━━━━━━━━━━━━━━━",
                f"⭐ 结义等级：Lv.{level}/{self.MAX_LEVEL}",
                (
                    f"📈 义气值：{yixi} / {threshold}（距 Lv.{level + 1}）"
                    if threshold is not None else f"📈 义气值：{yixi}（已满级）"
                ),
                f"👥 成员：{len(members)}/{self.MAX_MEMBERS}",
            ]
            ordered = sorted(
                members.items(), key=lambda kv: ((kv[1] or {}).get("joined", 0), str(kv[0]))
            )
            for m_uid, info in ordered:
                name = (info or {}).get("name") or str(m_uid)[:8]
                badge = "👑" if m_uid == leader else "  "
                done = bool(
                    await self.db.ext.get_system_config(
                        f"{self.TX_PREFIX}{bh_id}_{date}_{m_uid}"
                    )
                )
                lines.append(f"  {badge} {name}（{'今日已同心' if done else '今日未同心'}）")
            lines.append("━━━━━━━━━━━━━━━")
            lines.append(f"🎁 每日同心（Lv.{level}）：{gold_preview:,} 灵石 + {exp_preview:,} 修为")
            lines.append("🏅 等级 3 解锁称号【义结金兰】· 等级 8 解锁【生死之交】")
            lines.append("💡 /结义同心 · /结义退出 · /结义解散 确认 · /结义榜")
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"[结义] 查询信息失败: {e}")
            return "❌ 查询结义信息失败，请稍后再试。"

    async def _load_all_brotherhoods(self) -> List[Tuple[str, dict]]:
        result: List[Tuple[str, dict]] = []
        try:
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key LIKE ?",
                (f"{self.DATA_PREFIX}%",),
            ) as cur:
                rows = await cur.fetchall()
            for key, value in rows:
                data = self._parse(value)
                if not data:
                    continue
                bh_id = key[len(self.DATA_PREFIX):]
                result.append((bh_id, data))
        except Exception as e:
            logger.error(f"[结义] 读取结义列表失败: {e}")
        return result

    async def get_list_text(self) -> str:
        """列出全部结义（供 /结义加入 查找名称）"""
        try:
            items = await self._load_all_brotherhoods()
            if not items:
                return "🌱 尚无结义，快发送 /结义创建 <名称> 成为第一个开山立派的大哥吧！"
            items.sort(
                key=lambda kv: (-int(kv[1].get("yixi", 0) or 0), kv[1].get("created", 0))
            )
            lines = [f"🤝【结义列表】（共 {len(items)} 个，按义气值排序）", "━━━━━━━━━━━━━━━"]
            for _, data in items[:15]:
                yixi = int(data.get("yixi", 0) or 0)
                members = data.get("members") or {}
                leader = (members.get(data.get("leader")) or {}).get("name") or "—"
                lines.append(
                    f"「{data.get('name', '')}」Lv.{self.level_of(yixi)} · "
                    f"成员 {len(members)}/{self.MAX_MEMBERS} · 大哥 {leader} · 义气 {yixi}"
                )
            if len(items) > 15:
                lines.append(f"…… 还有 {len(items) - 15} 个结义未显示")
            lines.append("💡 加入：/结义加入 <结义名>")
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"[结义] 列表失败: {e}")
            return "❌ 读取结义列表失败，请稍后再试。"

    async def get_ranking_text(self) -> str:
        """全服结义义气榜（Top10）"""
        try:
            items = await self._load_all_brotherhoods()
            if not items:
                return "🌱 尚无结义，暂无义气榜。"
            items.sort(
                key=lambda kv: (-int(kv[1].get("yixi", 0) or 0), kv[1].get("created", 0))
            )
            lines = ["🏆【结义榜·义气排行】", "━━━━━━━━━━━━━━━"]
            medals = ["🥇", "🥈", "🥉"]
            for i, (_, data) in enumerate(items[:10]):
                yixi = int(data.get("yixi", 0) or 0)
                members = data.get("members") or {}
                leader = (members.get(data.get("leader")) or {}).get("name") or "—"
                prefix = medals[i] if i < 3 else f" {i + 1}."
                lines.append(
                    f"{prefix} 「{data.get('name', '')}」 Lv.{self.level_of(yixi)} · "
                    f"义气 {yixi} · 成员 {len(members)}/{self.MAX_MEMBERS} · 大哥 {leader}"
                )
            lines.append("💡 /结义同心 每日积累义气，升级全体有礼。")
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"[结义] 榜单失败: {e}")
            return "❌ 读取结义榜失败，请稍后再试。"
