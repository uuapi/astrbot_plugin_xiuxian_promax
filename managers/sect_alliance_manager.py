# managers/sect_alliance_manager.py
"""宗门联盟 v3.62.0 - 宗门间的结盟与协作

玩法：
- /宗门联盟：查看本宗联盟状态、成员宗门、联盟等级与今日福利领取情况
- /宗门联盟 列表：查看全部宗门联盟排行
- /宗门联盟 创建 <名称>：宗主从宗门资金扣除 5,000 灵石创建联盟（上限 4 个成员宗门）
- /宗门联盟 申请 <联盟名>：宗主向目标联盟提交入盟申请
- /宗门联盟 同意 <宗门名> / 拒绝 <宗门名>：联盟盟主审批入盟申请
- /宗门联盟 捐献 <灵石>：盟内成员宗门弟子捐献灵石，1/10 转化为联盟经验（至少 100）
- /宗门联盟 建设：盟主消耗联盟资金升级「聚灵阵」（0~5 级），每级使联盟福利与
  成员宗门产业分红灵石/修为 +5%
- /宗门联盟 领取：每人每日 1 次联盟福利（按联盟等级与聚灵阵结算灵石/修为/真实材料）
- /宗门联盟 退出：宗主退出联盟；盟主退出自动传位给最早加入的成员宗门，无人则解散
- /宗门联盟 解散 确认：盟主解散联盟

约定：
- 状态存 system_config，不建新表、无需数据库迁移
  sect_alliance_<aid>（JSON：name/leader_sect/leader_uid/sects/applications/funds/exp/created）
  sect_alliance_of_<sect_id>（宗门 → 联盟 id）
  sect_alliance_name_<name>（联盟名称唯一索引 → 联盟 id）
  sect_alliance_daily_<uid>_<YYYYMMDD>（每人每日 1 次福利，随日键清理）
  联盟数据内 building 字段为聚灵阵等级（0~5）
- 创建/申请/审批/捐献/领取/退出/解散均在 BEGIN IMMEDIATE 事务内重读状态，
  资金与宗门资金扣减使用条件 UPDATE，事务内只用裸 SQL / commit=False 辅助
- 联盟等级按经验：每 1,000 经验升 1 级，最高 10 级；福利与等级挂钩
"""

import json
import random
import time
from typing import Dict, List, Optional, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["SectAllianceManager"]

ALLIANCE_NAME_FORBIDDEN = ["管理员", "系统", "官方", "GM", "admin"]


class SectAllianceManager:
    """宗门联盟管理器"""

    MAX_SECTS = 4
    CREATE_COST = 5000
    NAME_MIN_LEN = 2
    NAME_MAX_LEN = 12

    LEVEL_STEP = 1000
    MAX_LEVEL = 10
    DONATE_MIN = 100
    DONATE_EXP_RATE = 10

    CLAIM_GOLD_BASE = 800
    CLAIM_GOLD_PER_LEVEL = 400
    CLAIM_EXP_BASE = 1500
    CLAIM_EXP_PER_LEVEL = 800
    CLAIM_ITEM = "强化石"
    CLAIM_BONUS_ITEM = "洗练石"
    CLAIM_BONUS_LEVEL = 5

    BUILDING_NAME = "聚灵阵"
    MAX_BUILDING = 5
    BUILDING_BASE_COST = 1000
    BUILDING_BONUS_PER_LEVEL = 0.05

    DATA_PREFIX = "sect_alliance_"
    OF_PREFIX = "sect_alliance_of_"
    NAME_PREFIX = "sect_alliance_name_"
    DAILY_PREFIX = "sect_alliance_daily_"

    def __init__(self, db: DataBase):
        self.db = db

    # ===== 纯函数 =====

    @classmethod
    def level_of(cls, exp) -> int:
        try:
            exp = max(0, int(exp or 0))
        except (TypeError, ValueError):
            exp = 0
        return min(cls.MAX_LEVEL, 1 + exp // cls.LEVEL_STEP)

    @classmethod
    def next_threshold(cls, exp) -> Optional[int]:
        lv = cls.level_of(exp)
        if lv >= cls.MAX_LEVEL:
            return None
        return lv * cls.LEVEL_STEP

    @classmethod
    def get_building_level(cls, data) -> int:
        try:
            lv = int((data or {}).get("building", 0) or 0)
        except (TypeError, ValueError, AttributeError):
            lv = 0
        return max(0, min(cls.MAX_BUILDING, lv))

    @classmethod
    def building_next_cost(cls, building: int) -> int:
        try:
            lv = max(0, min(cls.MAX_BUILDING - 1, int(building)))
        except (TypeError, ValueError):
            lv = 0
        return cls.BUILDING_BASE_COST * (lv + 1)

    @classmethod
    def get_building_bonus(cls, building) -> float:
        return cls.BUILDING_BONUS_PER_LEVEL * cls.get_building_level({"building": building})

    @classmethod
    def claim_reward(cls, level, building=0) -> Tuple[int, int, Dict[str, int]]:
        try:
            lv = max(1, min(cls.MAX_LEVEL, int(level or 1)))
        except (TypeError, ValueError):
            lv = 1
        gold = cls.CLAIM_GOLD_BASE + cls.CLAIM_GOLD_PER_LEVEL * lv
        exp = cls.CLAIM_EXP_BASE + cls.CLAIM_EXP_PER_LEVEL * lv
        bonus = cls.get_building_bonus(building)
        if bonus > 0:
            gold = max(1, int(gold * (1 + bonus)))
            exp = max(1, int(exp * (1 + bonus)))
        items = {cls.CLAIM_ITEM: 1}
        if lv >= cls.CLAIM_BONUS_LEVEL:
            items[cls.CLAIM_BONUS_ITEM] = 1
        return gold, exp, items

    @classmethod
    def _validate_name(cls, name: str) -> Tuple[bool, str]:
        if not name:
            return False, "❌ 请输入联盟名称，例如：/宗门联盟 创建 仙道同盟"
        if len(name) < cls.NAME_MIN_LEN or len(name) > cls.NAME_MAX_LEN:
            return False, f"❌ 联盟名称需为 {cls.NAME_MIN_LEN}~{cls.NAME_MAX_LEN} 个字符。"
        if any(ch.isspace() for ch in name):
            return False, "❌ 联盟名称不能包含空格。"
        for word in ALLIANCE_NAME_FORBIDDEN:
            if word.lower() in name.lower():
                return False, "❌ 联盟名称包含禁用词汇。"
        return True, ""

    @staticmethod
    def _sect_field(sect, key: str, default=None):
        if sect is None:
            return default
        if isinstance(sect, dict):
            return sect.get(key, default)
        return getattr(sect, key, default)

    @classmethod
    def _is_leader(cls, player, sect) -> bool:
        if not player or not sect:
            return False
        try:
            if int(getattr(player, "sect_id", 0) or 0) != int(cls._sect_field(sect, "sect_id", 0) or 0):
                return False
        except (TypeError, ValueError):
            return False
        return (
            getattr(player, "sect_position", None) == 0
            and str(cls._sect_field(sect, "sect_owner", "")) == str(getattr(player, "user_id", ""))
        )

    @staticmethod
    def _parse(raw) -> Optional[dict]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if not isinstance(data.get("sects"), dict):
            data["sects"] = {}
        if not isinstance(data.get("applications"), dict):
            data["applications"] = {}
        return data

    @classmethod
    def _state_key(cls, aid: str) -> str:
        return f"{cls.DATA_PREFIX}{aid}"

    @classmethod
    def _of_key(cls, sect_id) -> str:
        return f"{cls.OF_PREFIX}{sect_id}"

    @classmethod
    def _name_key(cls, name: str) -> str:
        return f"{cls.NAME_PREFIX}{name}"

    @classmethod
    def _daily_key(cls, uid: str, day: str = None) -> str:
        day = day or time.strftime("%Y%m%d", time.localtime())
        return f"{cls.DAILY_PREFIX}{uid}_{day}"

    # ===== 事务内裸 SQL 辅助 =====

    async def _get_raw(self, key: str):
        async with self.db.conn.execute(
            "SELECT value FROM system_config WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def _put_raw(self, key: str, value: str, now: int):
        await self.db.conn.execute(
            "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, now),
        )

    async def _del_raw(self, key: str):
        await self.db.conn.execute("DELETE FROM system_config WHERE key = ?", (key,))

    async def _get_sect_raw(self, sect_id) -> Optional[dict]:
        try:
            sid = int(sect_id)
        except (TypeError, ValueError):
            return None
        async with self.db.conn.execute(
            "SELECT sect_id, sect_name, sect_owner, sect_used_stone, sect_scale FROM sects WHERE sect_id = ?",
            (sid,),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def _load_alliance_in_tx(self, aid: str) -> Optional[dict]:
        return self._parse(await self._get_raw(self._state_key(aid)))

    async def _save_alliance_in_tx(self, aid: str, data: dict, now: int):
        await self._put_raw(
            self._state_key(aid), json.dumps(data, ensure_ascii=False), now
        )

    async def _load_leader_context_in_tx(self, uid: str, now: int):
        """事务内读取盟主上下文：返回 (fresh_player, sect_dict, (aid, alliance), error)"""
        fresh = await self.db.get_player_by_id(uid)
        if not fresh:
            return None, None, None, "❌ 道友尚未踏入仙途。"
        if not getattr(fresh, "sect_id", 0):
            return None, None, None, "❌ 你尚未加入宗门，无法参与宗门联盟。"
        sect = await self._get_sect_raw(fresh.sect_id)
        if not sect:
            return None, None, None, "❌ 宗门信息异常，请稍后再试。"
        if not self._is_leader(fresh, sect):
            return None, None, None, "❌ 只有宗主才能执行此操作。"
        aid = await self._get_raw(self._of_key(fresh.sect_id))
        if not aid:
            return None, None, None, "❌ 本宗尚未加入宗门联盟。"
        data = await self._load_alliance_in_tx(aid)
        if not data:
            return None, None, None, "❌ 联盟不存在或已解散。"
        return fresh, sect, (aid, data), None

    async def _load_alliances(self) -> List[Tuple[str, dict]]:
        result: List[Tuple[str, dict]] = []
        try:
            await self.db.ext.ensure_system_config_table()
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key LIKE ?",
                (f"{self.DATA_PREFIX}%",),
            ) as cur:
                rows = await cur.fetchall()
            for key, value in rows:
                aid = key[len(self.DATA_PREFIX):]
                if not aid.isdigit():
                    continue
                data = self._parse(value)
                if not data:
                    continue
                result.append((aid, data))
        except Exception as e:
            logger.error(f"[宗门联盟] 读取联盟列表失败: {e}")
        return result

    # ===== 面板 / 列表 =====

    async def get_panel(self, player: Player) -> str:
        try:
            await self.db.ext.ensure_system_config_table()
            fresh = await self.db.get_player_by_id(player.user_id) or player
            if not getattr(fresh, "sect_id", 0):
                return (
                    "🏛️ 你尚未加入宗门，无法参与宗门联盟。\n"
                    "💡 先 /创建宗门 或 /加入宗门，再由宗主创建/申请联盟。"
                )
            sect = await self.db.ext.get_sect_by_id(int(fresh.sect_id))
            if not sect:
                return "❌ 宗门信息异常，请稍后再试。"
            aid = await self.db.ext.get_system_config(self._of_key(fresh.sect_id))
            if not aid:
                lines = [
                    f"🏛️【宗门联盟】本宗【{self._sect_field(sect, 'sect_name', '')}】尚未加入联盟",
                    "━━━━━━━━━━━━━━━",
                ]
                alls = await self._load_alliances()
                if alls:
                    alls.sort(key=lambda kv: (-int(kv[1].get("exp", 0) or 0), kv[1].get("created", 0)))
                    lines.append("现有联盟（前 5）：")
                    for idx, (_aid, data) in enumerate(alls[:5], 1):
                        leader_sid = data.get("leader_sect", 0)
                        leader_info = (data.get("sects") or {}).get(str(leader_sid)) or {}
                        lines.append(
                            f"  {idx}. 【{data.get('name', '')}】Lv.{self.level_of(data.get('exp', 0))} · "
                            f"盟主【{leader_info.get('name', '—')}】· 成员 {len(data.get('sects') or {})}/{self.MAX_SECTS}"
                        )
                else:
                    lines.append("目前尚无宗门联盟，宗主可发送 /宗门联盟 创建 <名称> 开盟立约。")
                lines.append("━━━━━━━━━━━━━━━")
                lines.append(f"💡 创建：/宗门联盟 创建 <名称>（宗主，耗 {self.CREATE_COST:,} 宗门资金）")
                lines.append("💡 申请：/宗门联盟 申请 <联盟名>（宗主）")
                lines.append("💡 查看排行：/宗门联盟 列表")
                return "\n".join(lines)

            data = self._parse(await self.db.ext.get_system_config(self._state_key(aid)))
            if not data or str(fresh.sect_id) not in (data.get("sects") or {}):
                return "❌ 联盟信息异常，请稍后再试。"

            level = self.level_of(data.get("exp", 0))
            threshold = self.next_threshold(data.get("exp", 0))
            progress = (
                f"{int(data.get('exp', 0) or 0):,} / {threshold:,}（距 Lv.{level + 1}）"
                if threshold is not None else f"{int(data.get('exp', 0) or 0):,}（已满级）"
            )
            sects = data.get("sects") or {}
            leader_sid = int(data.get("leader_sect", 0) or 0)
            leader_info = sects.get(str(leader_sid)) or {}
            is_alliance_leader = self._is_leader(fresh, sect) and int(fresh.sect_id) == leader_sid
            apps = data.get("applications") or {}
            today = time.strftime("%Y%m%d")
            claimed = bool(await self.db.ext.get_system_config(self._daily_key(fresh.user_id, today)))
            building = self.get_building_level(data)
            gold_preview, exp_preview, items_preview = self.claim_reward(level, building)
            item_text = "、".join(f"{k}x{v}" for k, v in items_preview.items())

            lines = [
                f"🤝【宗门联盟·{data.get('name', '')}】",
                "━━━━━━━━━━━━━━━",
                f"⭐ 联盟等级：Lv.{level}/{self.MAX_LEVEL}",
                f"📈 联盟经验：{progress}",
                f"💰 联盟资金：{int(data.get('funds', 0) or 0):,} 灵石",
                f"🏯 联盟聚灵阵：Lv.{building}/{self.MAX_BUILDING}（联盟福利与成员宗门产业分红 +{building * self.BUILDING_BONUS_PER_LEVEL * 100:.0f}%）",
                f"👑 盟主宗门：【{leader_info.get('name', '—')}】",
                f"👥 成员宗门（{len(sects)}/{self.MAX_SECTS}）：",
            ]
            ordered = sorted(
                sects.items(), key=lambda kv: (int((kv[1] or {}).get("joined", 0) or 0), kv[0])
            )
            for idx, (sid_key, info) in enumerate(ordered, 1):
                info = info or {}
                badge = "👑" if str(sid_key) == str(leader_sid) else "  "
                mine = "（本宗）" if str(sid_key) == str(fresh.sect_id) else ""
                lines.append(f"  {idx}. {badge} 【{info.get('name', '宗门#' + str(sid_key))}】{mine}")
            if apps:
                if is_alliance_leader:
                    lines.append(f"📨 待审批申请（{len(apps)}）：")
                    for app_info in apps.values():
                        app_info = app_info or {}
                        lines.append(f"  · 【{app_info.get('name', '?')}】申请入盟")
                    lines.append("  💡 /宗门联盟 同意 <宗门名> 或 /宗门联盟 拒绝 <宗门名>")
                else:
                    lines.append(f"📨 待审批申请：{len(apps)} 份（由盟主宗门审批）")
            lines.append("━━━━━━━━━━━━━━━")
            lines.append(
                f"🎁 今日联盟福利：{gold_preview:,} 灵石 + {exp_preview:,} 修为 + {item_text}"
                f"（{'今日已领取' if claimed else '可领取 /宗门联盟 领取'}）"
            )
            lines.append("💡 /宗门联盟 捐献 <灵石> · /宗门联盟 列表 · /宗门联盟 帮助")
            if is_alliance_leader:
                if building < self.MAX_BUILDING:
                    next_cost = self.building_next_cost(building)
                    lines.append(
                        f"💡 盟主可 /宗门联盟 建设 升级聚灵阵（需联盟资金 {next_cost:,} 灵石）"
                    )
                else:
                    lines.append("🏯 聚灵阵已满级，成员宗门尽享 +25% 产业与福利加成。")
                lines.append("💡 盟主可 /宗门联盟 解散 确认（退出自动传位请用 /宗门联盟 退出）")
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"[宗门联盟] 面板异常: {e}")
            return "❌ 读取宗门联盟信息失败，请稍后再试。"

    async def get_list_text(self) -> str:
        try:
            await self.db.ext.ensure_system_config_table()
            alls = await self._load_alliances()
            if not alls:
                return "🌱 尚无宗门联盟，宗主可发送 /宗门联盟 创建 <名称> 开盟立约。"
            alls.sort(key=lambda kv: (-int(kv[1].get("exp", 0) or 0), kv[1].get("created", 0)))
            lines = [f"🏆【宗门联盟·排行】（共 {len(alls)} 个，按联盟经验排序）", "━━━━━━━━━━━━━━━"]
            medals = ["🥇", "🥈", "🥉"]
            for idx, (_aid, data) in enumerate(alls[:10], 1):
                sects = data.get("sects") or {}
                leader_sid = data.get("leader_sect", 0)
                leader_info = sects.get(str(leader_sid)) or {}
                prefix = medals[idx - 1] if idx <= 3 else f" {idx}."
                lines.append(
                    f"{prefix} 【{data.get('name', '')}】Lv.{self.level_of(data.get('exp', 0))} · "
                    f"盟主【{leader_info.get('name', '—')}】· 成员 {len(sects)}/{self.MAX_SECTS} · "
                    f"资金 {int(data.get('funds', 0) or 0):,} · 经验 {int(data.get('exp', 0) or 0):,}"
                )
            if len(alls) > 10:
                lines.append(f"…… 还有 {len(alls) - 10} 个联盟未显示")
            lines.append("💡 申请：/宗门联盟 申请 <联盟名>（宗主）")
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"[宗门联盟] 列表异常: {e}")
            return "❌ 读取联盟列表失败，请稍后再试。"

    # ===== 创建 =====

    async def create_alliance(self, player: Player, name: str) -> Tuple[bool, str]:
        name = (name or "").strip().lstrip("/").strip()
        valid, err = self._validate_name(name)
        if not valid:
            return False, err
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 道友尚未踏入仙途。"
            if not getattr(fresh, "sect_id", 0):
                await self.db.conn.rollback()
                return False, "❌ 你尚未加入宗门，无法创建宗门联盟。"
            sect = await self._get_sect_raw(fresh.sect_id)
            if not sect:
                await self.db.conn.rollback()
                return False, "❌ 宗门信息异常，请稍后再试。"
            if not self._is_leader(fresh, sect):
                await self.db.conn.rollback()
                return False, "❌ 只有宗主可以创建宗门联盟。"
            if await self._get_raw(self._of_key(fresh.sect_id)):
                await self.db.conn.rollback()
                return False, "❌ 本宗已加入宗门联盟，请先 /宗门联盟 退出。"
            if await self._get_raw(self._name_key(name)):
                await self.db.conn.rollback()
                return False, f"❌ 联盟名称【{name}】已被占用，请换一个名称。"
            funds = int(sect.get("sect_used_stone", 0) or 0)
            if funds < self.CREATE_COST:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 创建宗门联盟需从宗门资金扣除 {self.CREATE_COST:,} 灵石，"
                    f"本宗当前仅 {funds:,} 灵石（宗主/成员可 /宗门捐献 补充）。"
                )
            cur = await self.db.conn.execute(
                "UPDATE sects SET sect_used_stone = sect_used_stone - ? "
                "WHERE sect_id = ? AND sect_used_stone >= ?",
                (self.CREATE_COST, fresh.sect_id, self.CREATE_COST),
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 宗门资金不足，创建宗门联盟需 {self.CREATE_COST:,} 灵石。"
            aid = f"{now}{random.randint(1000, 9999)}"
            for _ in range(20):
                if not await self._get_raw(self._state_key(aid)):
                    break
                aid = f"{now}{random.randint(1000, 9999)}"
            data = {
                "id": aid,
                "name": name,
                "leader_sect": int(fresh.sect_id),
                "leader_uid": uid,
                "sects": {
                    str(fresh.sect_id): {
                        "name": sect.get("sect_name", ""),
                        "joined": now,
                    }
                },
                "applications": {},
                "funds": 0,
                "exp": 0,
                "created": now,
            }
            await self._save_alliance_in_tx(aid, data, now)
            await self._put_raw(self._name_key(name), aid, now)
            await self._put_raw(self._of_key(fresh.sect_id), aid, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 创建异常: {e}")
            return False, "❌ 创建宗门联盟失败，请稍后再试。"

        return True, (
            f"🤝【宗门联盟】联盟【{name}】创立成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"👑 盟主宗门：【{sect.get('sect_name', '')}】\n"
            f"💸 耗费宗门资金：{self.CREATE_COST:,} 灵石\n"
            f"👥 成员宗门：1/{self.MAX_SECTS}\n"
            f"💡 其他宗门宗主可 /宗门联盟 申请 {name}，盟主 /宗门联盟 同意 <宗门名> 审批。"
        )

    # ===== 申请 =====

    async def apply(self, player: Player, alliance_name: str) -> Tuple[bool, str]:
        alliance_name = (alliance_name or "").strip().lstrip("/").strip()
        if not alliance_name:
            return False, "用法：/宗门联盟 申请 <联盟名>（/宗门联盟 列表 查看现有联盟）"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 道友尚未踏入仙途。"
            if not getattr(fresh, "sect_id", 0):
                await self.db.conn.rollback()
                return False, "❌ 你尚未加入宗门，无法申请加入宗门联盟。"
            sect = await self._get_sect_raw(fresh.sect_id)
            if not sect:
                await self.db.conn.rollback()
                return False, "❌ 宗门信息异常，请稍后再试。"
            if not self._is_leader(fresh, sect):
                await self.db.conn.rollback()
                return False, "❌ 只有宗主可以申请加入宗门联盟。"
            if await self._get_raw(self._of_key(fresh.sect_id)):
                await self.db.conn.rollback()
                return False, "❌ 本宗已加入宗门联盟，请先 /宗门联盟 退出。"
            aid = await self._get_raw(self._name_key(alliance_name))
            if not aid:
                await self.db.conn.rollback()
                return False, f"❌ 未找到名为【{alliance_name}】的宗门联盟，/宗门联盟 列表 查看现有联盟。"
            data = await self._load_alliance_in_tx(aid)
            if not data:
                await self.db.conn.rollback()
                return False, "❌ 该联盟已解散，请重新选择。"
            if str(fresh.sect_id) in (data.get("sects") or {}):
                await self.db.conn.rollback()
                return False, "❌ 本宗已在该联盟中。"
            if len(data.get("sects") or {}) >= self.MAX_SECTS:
                await self.db.conn.rollback()
                return False, f"❌ 联盟【{alliance_name}】已满员（{self.MAX_SECTS}/{self.MAX_SECTS}）。"
            apps = data.setdefault("applications", {})
            if str(fresh.sect_id) in apps:
                await self.db.conn.rollback()
                return False, "❌ 本宗已向该联盟提交申请，请等待盟主审批。"
            apps[str(fresh.sect_id)] = {
                "name": sect.get("sect_name", ""),
                "applicant": uid,
                "applied_at": now,
            }
            data["applications"] = apps
            await self._save_alliance_in_tx(aid, data, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 申请异常: {e}")
            return False, "❌ 提交入盟申请失败，请稍后再试。"

        return True, (
            f"📨 本宗【{sect.get('sect_name', '')}】已向联盟【{alliance_name}】提交入盟申请。\n"
            f"💡 等待盟主发送 /宗门联盟 同意 {sect.get('sect_name', '')} 审批。"
        )

    # ===== 审批 =====

    async def approve(self, player: Player, sect_name: str) -> Tuple[bool, str]:
        sect_name = (sect_name or "").strip().lstrip("/").strip()
        if not sect_name:
            return False, "用法：/宗门联盟 同意 <宗门名>"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh, my_sect, ctx, err = await self._load_leader_context_in_tx(uid, now)
            if err:
                await self.db.conn.rollback()
                return False, err
            aid, data = ctx
            if int(data.get("leader_sect", 0) or 0) != int(fresh.sect_id):
                await self.db.conn.rollback()
                return False, "❌ 只有联盟盟主宗门可以审批入盟申请。"
            apps = data.setdefault("applications", {})
            target_key = None
            for sid_key, info in apps.items():
                if (info or {}).get("name") == sect_name:
                    target_key = sid_key
                    break
            if target_key is None:
                await self.db.conn.rollback()
                return False, f"❌ 未找到宗门【{sect_name}】的入盟申请。"
            app = apps.get(target_key) or {}
            try:
                target_sid = int(target_key)
            except (TypeError, ValueError):
                target_sid = 0
            target_sect = await self._get_sect_raw(target_sid) if target_sid else None
            if not target_sect:
                apps.pop(target_key, None)
                data["applications"] = apps
                await self._save_alliance_in_tx(aid, data, now)
                await self.db.conn.commit()
                return False, f"❌ 宗门【{sect_name}】已不存在，申请已失效。"
            applicant = await self.db.get_player_by_id(app.get("applicant", ""))
            if (
                not applicant
                or int(getattr(applicant, "sect_id", 0) or 0) != target_sid
                or getattr(applicant, "sect_position", None) != 0
                or str(target_sect.get("sect_owner", "")) != str(applicant.user_id)
            ):
                apps.pop(target_key, None)
                data["applications"] = apps
                await self._save_alliance_in_tx(aid, data, now)
                await self.db.conn.commit()
                return False, f"❌ 宗门【{sect_name}】宗主已变更，申请已失效，请对方重新申请。"
            if await self._get_raw(self._of_key(target_sid)):
                apps.pop(target_key, None)
                data["applications"] = apps
                await self._save_alliance_in_tx(aid, data, now)
                await self.db.conn.commit()
                return False, f"❌ 宗门【{sect_name}】已加入其他联盟，申请已失效。"
            if str(target_sid) in (data.get("sects") or {}):
                apps.pop(target_key, None)
                data["applications"] = apps
                await self._save_alliance_in_tx(aid, data, now)
                await self.db.conn.commit()
                return False, f"❌ 宗门【{sect_name}】已在本联盟中。"
            if len(data.get("sects") or {}) >= self.MAX_SECTS:
                await self.db.conn.rollback()
                return False, f"❌ 联盟已满员（{self.MAX_SECTS}/{self.MAX_SECTS}），无法再接纳宗门。"
            data["sects"][str(target_sid)] = {
                "name": target_sect.get("sect_name", sect_name),
                "joined": now,
            }
            apps.pop(target_key, None)
            data["applications"] = apps
            await self._save_alliance_in_tx(aid, data, now)
            await self._put_raw(self._of_key(target_sid), aid, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 审批异常: {e}")
            return False, "❌ 审批入盟申请失败，请稍后再试。"

        return True, (
            f"✅ 宗门【{target_sect.get('sect_name', sect_name)}】已加入宗门联盟【{data.get('name', '')}】！\n"
            f"👥 当前成员宗门：{len(data.get('sects') or {})}/{self.MAX_SECTS}"
        )

    async def reject(self, player: Player, sect_name: str) -> Tuple[bool, str]:
        sect_name = (sect_name or "").strip().lstrip("/").strip()
        if not sect_name:
            return False, "用法：/宗门联盟 拒绝 <宗门名>"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh, _my_sect, ctx, err = await self._load_leader_context_in_tx(uid, now)
            if err:
                await self.db.conn.rollback()
                return False, err
            aid, data = ctx
            if int(data.get("leader_sect", 0) or 0) != int(fresh.sect_id):
                await self.db.conn.rollback()
                return False, "❌ 只有联盟盟主宗门可以处理入盟申请。"
            apps = data.setdefault("applications", {})
            target_key = None
            for sid_key, info in apps.items():
                if (info or {}).get("name") == sect_name:
                    target_key = sid_key
                    break
            if target_key is None:
                await self.db.conn.rollback()
                return False, f"❌ 未找到宗门【{sect_name}】的入盟申请。"
            apps.pop(target_key, None)
            data["applications"] = apps
            await self._save_alliance_in_tx(aid, data, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 拒绝异常: {e}")
            return False, "❌ 处理入盟申请失败，请稍后再试。"
        return True, f"✅ 已拒绝宗门【{sect_name}】加入联盟【{data.get('name', '')}】的申请。"

    # ===== 捐献 =====

    async def donate(self, player: Player, amount: int) -> Tuple[bool, str]:
        if not isinstance(amount, int) or amount < self.DONATE_MIN:
            return False, f"❌ 捐献灵石至少需要 {self.DONATE_MIN} 灵石。"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 道友尚未踏入仙途。"
            if not getattr(fresh, "sect_id", 0):
                await self.db.conn.rollback()
                return False, "❌ 你尚未加入宗门，无法为宗门联盟捐献。"
            aid = await self._get_raw(self._of_key(fresh.sect_id))
            if not aid:
                await self.db.conn.rollback()
                return False, "❌ 本宗尚未加入宗门联盟，无法捐献。"
            data = await self._load_alliance_in_tx(aid)
            if not data or str(fresh.sect_id) not in (data.get("sects") or {}):
                await self.db.conn.rollback()
                return False, "❌ 联盟信息异常，请稍后再试。"
            gold_now = int(getattr(fresh, "gold", 0) or 0)
            if gold_now < amount:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！捐献 {amount:,} 灵石需要持有 {amount:,} 灵石，当前 {gold_now:,}。"
            cur = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (amount, uid, amount),
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 灵石不足，捐献已取消。"
            exp_gain = max(1, amount // self.DONATE_EXP_RATE)
            data["funds"] = int(data.get("funds", 0) or 0) + amount
            data["exp"] = int(data.get("exp", 0) or 0) + exp_gain
            await self._save_alliance_in_tx(aid, data, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 捐献异常: {e}")
            return False, "❌ 为宗门联盟捐献失败，灵石未扣除，请稍后再试。"

        player.gold = max(0, gold_now - amount)
        level = self.level_of(data.get("exp", 0))
        threshold = self.next_threshold(data.get("exp", 0))
        progress = (
            f"{int(data.get('exp', 0) or 0):,} / {threshold:,}（距 Lv.{level + 1}）"
            if threshold is not None else f"{int(data.get('exp', 0) or 0):,}（已满级）"
        )
        return True, (
            f"💰 你为宗门联盟【{data.get('name', '')}】捐献了 {amount:,} 灵石！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"📈 联盟经验 +{exp_gain:,}（当前 {progress}）\n"
            f"🏦 联盟资金：{int(data.get('funds', 0) or 0):,} 灵石 · 联盟等级 Lv.{level}/{self.MAX_LEVEL}"
        )

    # ===== 每日福利 =====

    async def claim_daily(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        daily_key = self._daily_key(uid, day)
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 道友尚未踏入仙途。"
            if not getattr(fresh, "sect_id", 0):
                await self.db.conn.rollback()
                return False, "❌ 你尚未加入宗门，无法领取宗门联盟福利。"
            aid = await self._get_raw(self._of_key(fresh.sect_id))
            if not aid:
                await self.db.conn.rollback()
                return False, "❌ 本宗尚未加入宗门联盟，无法领取联盟福利。"
            data = await self._load_alliance_in_tx(aid)
            if not data or str(fresh.sect_id) not in (data.get("sects") or {}):
                await self.db.conn.rollback()
                return False, "❌ 联盟信息异常，请稍后再试。"
            if await self._get_raw(daily_key):
                await self.db.conn.rollback()
                return False, "✅ 今日宗门联盟福利已领取，明日再来（每人每日 1 次）。"
            level = self.level_of(data.get("exp", 0))
            building = self.get_building_level(data)
            gold, exp, items = self.claim_reward(level, building)
            await self.db.conn.execute(
                "UPDATE players SET gold = gold + ?, experience = experience + ? WHERE user_id = ?",
                (gold, exp, uid),
            )
            ring_items = fresh.get_storage_ring_items()
            if not isinstance(ring_items, dict):
                ring_items = {}
            for item_name, cnt in items.items():
                ring_items[item_name] = int(ring_items.get(item_name, 0) or 0) + cnt
            fresh.set_storage_ring_items(ring_items)
            await self.db.update_player_fields(
                uid, storage_ring_items=fresh.storage_ring_items, commit=False
            )
            await self._put_raw(daily_key, "1", now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 领取福利异常: {e}")
            return False, "❌ 领取宗门联盟福利失败，请稍后再试。"

        player.gold = int(getattr(fresh, "gold", 0) or 0) + gold
        player.experience = int(getattr(fresh, "experience", 0) or 0) + exp
        try:
            player.set_storage_ring_items(fresh.get_storage_ring_items())
        except Exception:
            pass
        item_text = "、".join(f"{k}x{v}" for k, v in items.items())
        bonus_line = (
            f"🏯 聚灵阵 Lv.{building} 加持：灵石/修为 +{building * self.BUILDING_BONUS_PER_LEVEL * 100:.0f}%\n"
            if building > 0 else ""
        )
        return True, (
            f"🎁【宗门联盟】福利领取成功！（联盟 Lv.{level}）\n"
            f"━━━━━━━━━━━━━━━\n"
            f"{bonus_line}"
            f"💰 灵石：+{gold:,}\n"
            f"📈 修为：+{exp:,}\n"
            f"📦 物品：{item_text}（已存入储物戒）\n"
            f"💡 今日已领取，明日再来；联盟等级越高福利越丰厚。"
        )

    # ===== 联盟建设（聚灵阵） =====

    async def upgrade_building(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh, _sect, ctx, err = await self._load_leader_context_in_tx(uid, now)
            if err:
                await self.db.conn.rollback()
                return False, err
            aid, data = ctx
            if int(data.get("leader_sect", 0) or 0) != int(fresh.sect_id):
                await self.db.conn.rollback()
                return False, "❌ 只有联盟盟主宗门可以建设联盟聚灵阵。"
            building = self.get_building_level(data)
            if building >= self.MAX_BUILDING:
                await self.db.conn.rollback()
                return False, f"✨ 联盟聚灵阵已满级（Lv.{self.MAX_BUILDING}），无需继续建设。"
            cost = self.building_next_cost(building)
            funds = int(data.get("funds", 0) or 0)
            if funds < cost:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 联盟资金不足！升级聚灵阵至 Lv.{building + 1} 需 {cost:,} 灵石，"
                    f"当前联盟资金 {funds:,}（成员可 /宗门联盟 捐献 补充）。"
                )
            data["funds"] = funds - cost
            data["building"] = building + 1
            await self._save_alliance_in_tx(aid, data, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 建设聚灵阵异常: {e}")
            return False, "❌ 建设联盟聚灵阵失败，请稍后再试。"

        new_building = building + 1
        bonus_pct = new_building * self.BUILDING_BONUS_PER_LEVEL * 100
        next_text = (
            f"下一级需联盟资金 {self.building_next_cost(new_building):,} 灵石"
            if new_building < self.MAX_BUILDING else "已满级"
        )
        return True, (
            f"🏯【宗门联盟】聚灵阵升至 Lv.{new_building}/{self.MAX_BUILDING}！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"💸 消耗联盟资金：{cost:,} 灵石（剩余 {int(data.get('funds', 0) or 0):,}）\n"
            f"✨ 加成：联盟每日福利与成员宗门产业分红灵石/修为 +{bonus_pct:.0f}%\n"
            f"💡 {next_text}"
        )

    # ===== 退出 / 解散 =====

    async def leave_alliance(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh, _sect, ctx, err = await self._load_leader_context_in_tx(uid, now)
            if err:
                await self.db.conn.rollback()
                return False, err
            aid, data = ctx
            sid = int(fresh.sect_id)
            name = data.get("name", "")
            await self._del_raw(self._of_key(sid))
            if int(data.get("leader_sect", 0) or 0) != sid:
                data.get("sects", {}).pop(str(sid), None)
                data.get("applications", {}).pop(str(sid), None)
                await self._save_alliance_in_tx(aid, data, now)
                await self.db.conn.commit()
                return True, f"👋 本宗已退出宗门联盟【{name}】。"

            remaining = {
                k: v for k, v in (data.get("sects") or {}).items() if str(k) != str(sid)
            }
            if not remaining:
                await self._del_raw(self._state_key(aid))
                await self._del_raw(self._name_key(name))
                await self.db.conn.commit()
                return True, f"👋 本宗已退出宗门联盟【{name}】，因再无其他成员宗门，联盟自动解散。"

            ordered = sorted(
                remaining.items(),
                key=lambda kv: (int((kv[1] or {}).get("joined", 0) or 0), kv[0]),
            )
            valid_remaining = {}
            new_leader_key = None
            for key, info in ordered:
                try:
                    target_sid = int(key)
                except (TypeError, ValueError):
                    await self._del_raw(self._of_key(key))
                    continue
                target_sect = await self._get_sect_raw(target_sid)
                if not target_sect:
                    await self._del_raw(self._of_key(key))
                    continue
                valid_remaining[key] = info
                if new_leader_key is None:
                    new_leader_key = key
            if new_leader_key is None:
                await self._del_raw(self._state_key(aid))
                await self._del_raw(self._name_key(name))
                await self.db.conn.commit()
                return True, f"👋 本宗已退出宗门联盟【{name}】，因其余成员宗门均已不存在，联盟自动解散。"

            new_leader_sid = int(new_leader_key)
            new_leader_sect = await self._get_sect_raw(new_leader_sid)
            data["sects"] = valid_remaining
            data["leader_sect"] = new_leader_sid
            data["leader_uid"] = new_leader_sect.get("sect_owner", "") if new_leader_sect else ""
            apps = data.get("applications") or {}
            apps.pop(str(sid), None)
            data["applications"] = apps
            await self._save_alliance_in_tx(aid, data, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 退出异常: {e}")
            return False, "❌ 退出宗门联盟失败，请稍后再试。"

        new_leader_name = (valid_remaining.get(new_leader_key) or {}).get("name", "—")
        return True, (
            f"👋 本宗已退出宗门联盟【{name}】。\n"
            f"👑 盟主之位已由最早加入的【{new_leader_name}】接任。"
        )

    async def disband_alliance(self, player: Player, confirm: bool = False) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh, _sect, ctx, err = await self._load_leader_context_in_tx(uid, now)
            if err:
                await self.db.conn.rollback()
                return False, err
            aid, data = ctx
            if int(data.get("leader_sect", 0) or 0) != int(fresh.sect_id):
                await self.db.conn.rollback()
                return False, "❌ 只有联盟盟主宗门可以解散联盟。"
            name = data.get("name", "")
            if not confirm:
                await self.db.conn.rollback()
                return False, (
                    f"⚠️ 解散宗门联盟【{name}】将解除全部 {len(data.get('sects') or {})} 个成员宗门的联盟关系，"
                    f"联盟资金与经验清零且无法恢复。\n"
                    f"💡 确认解散请发送：/宗门联盟 解散 确认"
                )
            for sid_key in list((data.get("sects") or {}).keys()):
                await self._del_raw(self._of_key(sid_key))
            await self._del_raw(self._state_key(aid))
            await self._del_raw(self._name_key(name))
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[宗门联盟] 解散异常: {e}")
            return False, "❌ 解散宗门联盟失败，请稍后再试。"
        return True, (
            f"💥 宗门联盟【{name}】已解散，各成员宗门恢复自由之身。\n"
            f"💡 可重新 /宗门联盟 创建 <名称> 或 /宗门联盟 申请 <联盟名>。"
        )
