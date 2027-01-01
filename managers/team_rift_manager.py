# managers/team_rift_manager.py
"""组队秘境 v3.58.0 - 2~3 人组队挑战秘境

玩法：
- /组队秘境 创建 <秘境ID>：队长创建队伍（境界需满足秘境要求）
- /组队秘境 加入 <队伍ID>：同道加入（队伍上限 3 人）
- /组队秘境 开始：队长开启挑战（至少 2 人，全队空闲且当日未挑战）
- /组队秘境 查看 / 列表：查看我的队伍或招募中的队伍
- /组队秘境 离开 / 解散：离开队伍（队长离开自动传位）或队长解散

约定：
- 状态全部存 system_config（队伍 JSON / 玩家索引 / 每日次数键），不建新表
  team_rift_team_<id>（JSON：id/leader/rift_id/rift_name/rift_level/members/created）
  team_rift_of_<uid>（玩家 → 队伍 id）
  team_rift_daily_<uid>_<YYYYMMDD>（每日次数，随日键清理）
- 掉落只使用真实配置物品（洗练石/强化石/空间石/引雷符/护府令/迷神香/护体符）
  与真实丹药，不产生幽灵物品
- 开始挑战在 BEGIN IMMEDIATE 事务内完成校验、发奖、扣次数与解散队伍
"""

import json
import random
import time
from typing import Dict, Optional, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["TeamRiftManager"]


class TeamRiftManager:
    """组队秘境管理器"""

    MAX_MEMBERS = 3
    MIN_MEMBERS = 2
    DAILY_LIMIT = 1
    TEAM_BONUS = {2: 1.15, 3: 1.35}

    DATA_PREFIX = "team_rift_team_"
    OF_PREFIX = "team_rift_of_"
    DAILY_PREFIX = "team_rift_daily_"

    RIFT_DROP_TABLE = {
        1: [
            {"name": "洗练石", "weight": 35, "min": 1, "max": 1},
            {"name": "强化石", "weight": 40, "min": 1, "max": 2},
            {"name": "引雷符", "weight": 25, "min": 1, "max": 1},
        ],
        2: [
            {"name": "洗练石", "weight": 30, "min": 1, "max": 2},
            {"name": "空间石", "weight": 20, "min": 1, "max": 1},
            {"name": "强化石", "weight": 30, "min": 1, "max": 3},
            {"name": "引雷符", "weight": 20, "min": 1, "max": 1},
        ],
        3: [
            {"name": "空间石", "weight": 30, "min": 1, "max": 2},
            {"name": "洗练石", "weight": 30, "min": 1, "max": 2},
            {"name": "护府令", "weight": 15, "min": 1, "max": 1},
            {"name": "迷神香", "weight": 15, "min": 1, "max": 1},
            {"name": "护体符", "weight": 10, "min": 1, "max": 1},
        ],
        4: [
            {"name": "空间石", "weight": 25, "min": 1, "max": 2},
            {"name": "护府令", "weight": 25, "min": 1, "max": 1},
            {"name": "护体符", "weight": 20, "min": 1, "max": 1},
            {"name": "迷神香", "weight": 15, "min": 1, "max": 2},
            {"name": "洗练石", "weight": 15, "min": 2, "max": 2},
        ],
        5: [
            {"name": "空间石", "weight": 25, "min": 2, "max": 3},
            {"name": "护府令", "weight": 25, "min": 1, "max": 2},
            {"name": "护体符", "weight": 20, "min": 1, "max": 2},
            {"name": "迷神香", "weight": 15, "min": 1, "max": 2},
            {"name": "洗练石", "weight": 15, "min": 2, "max": 3},
        ],
    }

    PILL_DROP_TABLE = {
        1: [{"name": "聚灵丹", "weight": 100, "min": 1, "max": 1}],
        2: [
            {"name": "玄灵丹", "weight": 60, "min": 1, "max": 1},
            {"name": "碧灵丹", "weight": 40, "min": 1, "max": 1},
        ],
        3: [
            {"name": "黄龙丹", "weight": 50, "min": 1, "max": 1},
            {"name": "青云丹", "weight": 30, "min": 1, "max": 1},
            {"name": "天元丹", "weight": 20, "min": 1, "max": 1},
        ],
        4: [
            {"name": "九转灵丹", "weight": 50, "min": 1, "max": 1},
            {"name": "龙虎丹", "weight": 30, "min": 1, "max": 1},
            {"name": "凤凰涅槃丹", "weight": 20, "min": 1, "max": 1},
        ],
        5: [
            {"name": "紫霄神丹", "weight": 40, "min": 1, "max": 1},
            {"name": "九天玄丹", "weight": 30, "min": 1, "max": 1},
            {"name": "星辰造化丹", "weight": 20, "min": 1, "max": 1},
            {"name": "混元道丹", "weight": 10, "min": 1, "max": 1},
        ],
    }
    PILL_DROP_CHANCE = 20

    def __init__(self, db: DataBase, config_manager=None, storage_ring_mgr=None):
        self.db = db
        self.config_manager = config_manager
        self.storage_ring_mgr = storage_ring_mgr

    # ===== 键与工具 =====

    @classmethod
    def _team_key(cls, team_id: str) -> str:
        return f"{cls.DATA_PREFIX}{team_id}"

    @classmethod
    def _of_key(cls, user_id: str) -> str:
        return f"{cls.OF_PREFIX}{user_id}"

    @classmethod
    def _daily_key(cls, user_id: str, day: str = None) -> str:
        day = day or time.strftime("%Y%m%d", time.localtime())
        return f"{cls.DAILY_PREFIX}{user_id}_{day}"

    @staticmethod
    def _parse_obj(raw: Optional[str]) -> Optional[dict]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, TypeError, ValueError):
            return None

    @staticmethod
    def _parse_team(raw: Optional[str]) -> Optional[dict]:
        try:
            if not raw:
                return None
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        members = data.get("members")
        if not isinstance(members, dict):
            data["members"] = {}
        return data

    async def _get_raw(self, key: str) -> Optional[str]:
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

    async def _rift_row(self, rift_id: int) -> Optional[dict]:
        async with self.db.conn.execute(
            "SELECT rift_id, rift_name, rift_level, required_level, rewards FROM rifts WHERE rift_id = ?",
            (int(rift_id),),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    def _level_name(self, level_index: int) -> str:
        try:
            if self.config_manager and getattr(self.config_manager, "level_data", None):
                data = self.config_manager.level_data
                if 0 <= int(level_index) < len(data):
                    return data[int(level_index)].get("level_name", f"境界{level_index}")
        except Exception:
            pass
        return f"境界{level_index}"

    def _team_size_bonus(self, size: int) -> float:
        return self.TEAM_BONUS.get(size, 1.0 + 0.15 * max(0, size - 2))

    def _roll_drop(self, rift_level: int) -> Tuple[str, int]:
        level = max(1, min(5, int(rift_level or 1)))
        table = self.RIFT_DROP_TABLE.get(level, self.RIFT_DROP_TABLE[1])
        entry = random.choices(table, weights=[e["weight"] for e in table], k=1)[0]
        return entry["name"], random.randint(entry["min"], entry["max"])

    def _roll_pill(self, rift_level: int) -> Optional[Tuple[str, int]]:
        if random.randint(1, 100) > self.PILL_DROP_CHANCE:
            return None
        level = max(1, min(5, int(rift_level or 1)))
        table = self.PILL_DROP_TABLE.get(level, self.PILL_DROP_TABLE[1])
        entry = random.choices(table, weights=[e["weight"] for e in table], k=1)[0]
        return entry["name"], random.randint(entry["min"], entry["max"])

    async def _load_my_team(self, user_id: str) -> Tuple[Optional[str], Optional[dict]]:
        await self.db.ext.ensure_system_config_table()
        team_id = await self.db.ext.get_system_config(self._of_key(user_id))
        if not team_id:
            return None, None
        raw = await self.db.ext.get_system_config(self._team_key(team_id))
        team = self._parse_team(raw)
        if not team or user_id not in (team.get("members") or {}):
            return None, None
        return team_id, team

    # ===== 创建 / 加入 =====

    async def create_team(self, player: Player, rift_id: int) -> Tuple[bool, str]:
        try:
            rift_id = int(rift_id)
        except (TypeError, ValueError):
            return False, "❌ 请输入正确的秘境ID，例如：/组队秘境 创建 1"
        if rift_id <= 0:
            return False, "❌ 秘境ID必须大于 0。"

        rift = await self._rift_row(rift_id)
        if not rift:
            return False, "❌ 秘境不存在，请使用 /秘境列表 查看可用秘境ID。"
        required = int(rift.get("required_level") or 0)

        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            existing_id = await self._get_raw(self._of_key(uid))
            if existing_id:
                existing = self._parse_team(await self._get_raw(self._team_key(existing_id)))
                if existing and uid in (existing.get("members") or {}):
                    await self.db.conn.rollback()
                    return False, f"❌ 你已在队伍 #{existing_id} 中，请先 /组队秘境 离开 或直接等待队长开始。"
                await self._del_raw(self._of_key(uid))

            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            if int(fresh.level_index or 0) < required:
                await self.db.conn.rollback()
                return False, f"❌ 境界不足，无法创建【{rift['rift_name']}】队伍。"

            team_id = ""
            for _ in range(30):
                candidate = str(random.randint(10000, 99999))
                if not await self._get_raw(self._team_key(candidate)):
                    team_id = candidate
                    break
            if not team_id:
                await self.db.conn.rollback()
                return False, "❌ 队伍编号生成失败，请稍后再试。"

            team = {
                "id": team_id,
                "leader": uid,
                "rift_id": rift_id,
                "rift_name": rift["rift_name"],
                "rift_level": int(rift.get("rift_level") or 1),
                "members": {
                    uid: {
                        "name": fresh.user_name or uid[:8],
                        "level": int(fresh.level_index or 0),
                        "joined": now,
                    }
                },
                "created": now,
            }
            await self._put_raw(self._team_key(team_id), json.dumps(team, ensure_ascii=False), now)
            await self._put_raw(self._of_key(uid), team_id, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[组队秘境] 创建队伍异常: {e}")
            return False, "❌ 创建队伍失败，请稍后再试。"

        return True, (
            f"🤝【组队秘境】队伍 #{team_id} 创建成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"秘境：{rift['rift_name']}（ID:{rift_id}）\n"
            f"队长：{player.user_name or uid[:8]}\n"
            f"成员：1/{self.MAX_MEMBERS}（至少 {self.MIN_MEMBERS} 人可开始）\n"
            f"💡 邀请同道发送：/组队秘境 加入 {team_id}\n"
            f"💡 队员到齐后队长发送：/组队秘境 开始"
        )

    async def join_team(self, player: Player, team_id: str) -> Tuple[bool, str]:
        tid = str(team_id or "").strip().lstrip("#")
        if not tid:
            return False, "用法：/组队秘境 加入 <队伍ID>"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            existing_id = await self._get_raw(self._of_key(uid))
            if existing_id:
                existing_team = self._parse_team(await self._get_raw(self._team_key(existing_id)))
                if existing_team and uid in (existing_team.get("members") or {}):
                    await self.db.conn.rollback()
                    return False, f"❌ 你已在队伍 #{existing_id} 中，不可重复加入。"
                await self._del_raw(self._of_key(uid))

            team = self._parse_team(await self._get_raw(self._team_key(tid)))
            if not team:
                await self.db.conn.rollback()
                return False, f"❌ 队伍 #{tid} 不存在或已解散，/组队秘境 查看当前招募队伍。"
            members = team.get("members") or {}
            if uid in members:
                await self.db.conn.rollback()
                return False, "❌ 你已在该队伍中。"
            if len(members) >= self.MAX_MEMBERS:
                await self.db.conn.rollback()
                return False, f"❌ 队伍 #{tid} 已满员（{self.MAX_MEMBERS}/{self.MAX_MEMBERS}）。"

            rift = await self._rift_row(int(team.get("rift_id") or 0))
            if not rift:
                await self.db.conn.rollback()
                return False, "❌ 该队伍对应的秘境已不存在。"
            required = int(rift.get("required_level") or 0)
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            if int(fresh.level_index or 0) < required:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 境界不足！【{rift['rift_name']}】需要【{self._level_name(required)}】"
                    f"（境界等级 {required}），你当前为 {fresh.level_index}。"
                )

            members[uid] = {
                "name": fresh.user_name or uid[:8],
                "level": int(fresh.level_index or 0),
                "joined": now,
            }
            team["members"] = members
            await self._put_raw(self._team_key(tid), json.dumps(team, ensure_ascii=False), now)
            await self._put_raw(self._of_key(uid), tid, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[组队秘境] 加入队伍异常: {e}")
            return False, "❌ 加入队伍失败，请稍后再试。"

        leader_name = (members.get(team.get("leader")) or {}).get("name", "队长")
        return True, (
            f"✅ 你已加入队伍 #{tid}！\n"
            f"秘境：{team.get('rift_name', '未知秘境')}\n"
            f"队长：{leader_name}\n"
            f"成员：{len(members)}/{self.MAX_MEMBERS}\n"
            f"💡 等待队长发送 /组队秘境 开始；每日每人可挑战 {self.DAILY_LIMIT} 次。"
        )

    # ===== 开始挑战 =====

    async def start_team(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        results = []
        team_id = ""
        rift_name = ""
        bonus = 1.0
        await self.db.begin_immediate()
        try:
            team_id = await self._get_raw(self._of_key(uid))
            if not team_id:
                await self.db.conn.rollback()
                return False, "❌ 你当前不在任何组队秘境队伍中。\n💡 /组队秘境 创建 <秘境ID> 或 /组队秘境 加入 <队伍ID>"
            team = self._parse_team(await self._get_raw(self._team_key(team_id)))
            if not team:
                await self._del_raw(self._of_key(uid))
                await self.db.conn.commit()
                return False, "❌ 队伍已解散，请重新创建或加入队伍。"
            if team.get("leader") != uid:
                await self.db.conn.rollback()
                return False, "❌ 只有队长可以开启组队秘境。"

            members = team.get("members") or {}
            if len(members) < self.MIN_MEMBERS:
                await self.db.conn.rollback()
                return False, f"❌ 至少需要 {self.MIN_MEMBERS} 名队员才能开始（当前 {len(members)} 人）。"

            rift = await self._rift_row(int(team.get("rift_id") or 0))
            if not rift:
                await self.db.conn.rollback()
                return False, "❌ 秘境不存在，无法开始挑战。"
            rift_name = rift["rift_name"]
            required = int(rift.get("required_level") or 0)
            rift_level = max(1, min(5, int(rift.get("rift_level") or 1)))

            fresh_players: Dict[str, Player] = {}
            counts: Dict[str, int] = {}
            for member_id in members:
                member_info = members.get(member_id) or {}
                member_name = member_info.get("name") or member_id[:8]
                fresh = await self.db.get_player_by_id(member_id)
                if not fresh:
                    await self.db.conn.rollback()
                    return False, f"❌ 队员【{member_name}】角色不存在，无法开始。"
                if int(fresh.level_index or 0) < required:
                    await self.db.conn.rollback()
                    return False, (
                        f"❌ 队员【{member_name}】境界不足，无法进入【{rift_name}】"
                        f"（需要 {self._level_name(required)}）。"
                    )
                raw_count = await self._get_raw(self._daily_key(member_id, day))
                count = int(raw_count) if raw_count and str(raw_count).isdigit() else 0
                if count >= self.DAILY_LIMIT:
                    await self.db.conn.rollback()
                    return False, f"❌ 队员【{member_name}】今日已挑战过组队秘境（每日 {self.DAILY_LIMIT} 次），明日再来。"
                async with self.db.conn.execute(
                    "SELECT type FROM user_cd WHERE user_id = ?", (member_id,)
                ) as cur:
                    cd_row = await cur.fetchone()
                if cd_row and int(cd_row[0] or 0) != 0:
                    await self.db.conn.rollback()
                    return False, f"❌ 队员【{member_name}】当前正忙碌，请等待其空闲后再开始。"
                fresh_players[member_id] = fresh
                counts[member_id] = count

            rewards = self._parse_obj(rift.get("rewards")) or {}
            exp_range = rewards.get("exp") or [500, 1500]
            gold_range = rewards.get("gold") or [200, 800]
            try:
                exp_low, exp_high = int(exp_range[0]), int(exp_range[1])
                gold_low, gold_high = int(gold_range[0]), int(gold_range[1])
            except (TypeError, ValueError, IndexError):
                exp_low, exp_high, gold_low, gold_high = 500, 1500, 200, 800
            if exp_low > exp_high:
                exp_low, exp_high = exp_high, exp_low
            if gold_low > gold_high:
                gold_low, gold_high = gold_high, gold_low
            bonus = self._team_size_bonus(len(members))

            for member_id, fresh in fresh_players.items():
                exp_gain = max(1, int(random.randint(exp_low, exp_high) * bonus))
                gold_gain = max(1, int(random.randint(gold_low, gold_high) * bonus))
                item_name, item_count = self._roll_drop(rift_level)
                pill = self._roll_pill(rift_level)

                await self.db.conn.execute(
                    "UPDATE players SET experience = experience + ?, gold = gold + ? WHERE user_id = ?",
                    (exp_gain, gold_gain, member_id),
                )

                items = fresh.get_storage_ring_items()
                if not isinstance(items, dict):
                    items = {}
                items[item_name] = int(items.get(item_name, 0) or 0) + item_count
                fresh.set_storage_ring_items(items)
                update_kwargs = {"storage_ring_items": fresh.storage_ring_items}
                if pill:
                    pills = fresh.get_pills_inventory()
                    if not isinstance(pills, dict):
                        pills = {}
                    pills[pill[0]] = int(pills.get(pill[0], 0) or 0) + pill[1]
                    fresh.set_pills_inventory(pills)
                    update_kwargs["pills_inventory"] = fresh.pills_inventory
                await self.db.update_player_fields(member_id, commit=False, **update_kwargs)
                await self._put_raw(
                    self._daily_key(member_id, day), str(counts[member_id] + 1), now
                )
                results.append(
                    {
                        "uid": member_id,
                        "name": (members.get(member_id) or {}).get("name") or member_id[:8],
                        "exp": exp_gain,
                        "gold": gold_gain,
                        "item": (item_name, item_count),
                        "pill": pill,
                    }
                )

            await self._del_raw(self._team_key(team_id))
            for member_id in members:
                await self._del_raw(self._of_key(member_id))
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[组队秘境] 开始挑战异常: {e}")
            return False, "❌ 组队秘境挑战失败，已取消（未扣除次数与物品），请稍后再试。"

        fresh_after = await self.db.get_player_by_id(uid)
        if fresh_after:
            player.gold = int(fresh_after.gold or 0)
            player.experience = int(fresh_after.experience or 0)
            try:
                player.set_storage_ring_items(fresh_after.get_storage_ring_items())
            except Exception:
                pass
            try:
                player.set_pills_inventory(fresh_after.get_pills_inventory())
            except Exception:
                pass

        lines = [
            f"🌀【组队秘境】通关 · {rift_name}",
            "━━━━━━━━━━━━━━━",
            f"队伍 #{team_id} · {len(results)} 人协作 · 团队加成 +{int((bonus - 1) * 100)}%",
            "━━━━━━━━━━━━━━━",
        ]
        for r in results:
            item_name, item_count = r["item"]
            lines.append(f"👤 {r['name']}")
            lines.append(f"  修为 +{r['exp']:,} · 灵石 +{r['gold']:,}")
            lines.append(f"  📦 {item_name} x{item_count}（已存入储物戒）")
            if r["pill"]:
                lines.append(f"  🧪 {r['pill'][0]} x{r['pill'][1]}（丹药背包）")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append(f"💡 每人每日可挑战 {self.DAILY_LIMIT} 次，队伍已自动解散，明日可再次集结。")
        return True, "\n".join(lines)

    # ===== 离开 / 解散 =====

    async def leave_team(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            team_id = await self._get_raw(self._of_key(uid))
            if not team_id:
                await self.db.conn.rollback()
                return False, "❌ 你当前不在任何组队秘境队伍中。"
            team = self._parse_team(await self._get_raw(self._team_key(team_id)))
            if not team:
                await self._del_raw(self._of_key(uid))
                await self.db.conn.commit()
                return False, "❌ 队伍已解散。"
            members = team.get("members") or {}
            if uid not in members:
                await self._del_raw(self._of_key(uid))
                await self.db.conn.commit()
                return False, "❌ 你已不在该队伍中。"

            left_name = (members.get(uid) or {}).get("name") or uid[:8]
            del members[uid]
            if not members:
                await self._del_raw(self._team_key(team_id))
                await self._del_raw(self._of_key(uid))
                await self.db.conn.commit()
                return True, f"🚪 你已离开队伍 #{team_id}，队伍无其他成员，已自动解散。"

            team["members"] = members
            if team.get("leader") == uid:
                new_leader = min(
                    members.items(),
                    key=lambda kv: ((kv[1] or {}).get("joined", 0), kv[0]),
                )[0]
                team["leader"] = new_leader
                new_leader_name = (members.get(new_leader) or {}).get("name") or new_leader[:8]
            else:
                new_leader_name = ""

            await self._put_raw(self._team_key(team_id), json.dumps(team, ensure_ascii=False), now)
            await self._del_raw(self._of_key(uid))
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[组队秘境] 离开队伍异常: {e}")
            return False, "❌ 离开队伍失败，请稍后再试。"

        msg = f"🚪 {left_name} 已离开队伍 #{team_id}（剩余 {len(members)} 人）。"
        if new_leader_name:
            msg += f"\n👑 队长已自动传给【{new_leader_name}】。"
        return True, msg

    async def disband_team(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            team_id = await self._get_raw(self._of_key(uid))
            if not team_id:
                await self.db.conn.rollback()
                return False, "❌ 你当前不在任何组队秘境队伍中。"
            team = self._parse_team(await self._get_raw(self._team_key(team_id)))
            if not team:
                await self._del_raw(self._of_key(uid))
                await self.db.conn.commit()
                return False, "❌ 队伍已解散。"
            if team.get("leader") != uid:
                await self.db.conn.rollback()
                return False, "❌ 只有队长可以解散队伍。"
            members = team.get("members") or {}
            await self._del_raw(self._team_key(team_id))
            for member_id in members:
                await self._del_raw(self._of_key(member_id))
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[组队秘境] 解散队伍异常: {e}")
            return False, "❌ 解散队伍失败，请稍后再试。"
        return True, f"💨 队长已解散队伍 #{team_id}，全体队员已恢复自由身。"

    # ===== 面板 =====

    async def get_board_text(self, player: Player) -> str:
        try:
            team_id, team = await self._load_my_team(player.user_id)
        except Exception:
            team_id, team = None, None

        if team:
            members = team.get("members") or {}
            leader_id = team.get("leader")
            leader_name = (members.get(leader_id) or {}).get("name") or str(leader_id)[:8]
            lines = [
                f"🤝【组队秘境】我的队伍 #{team_id}",
                "━━━━━━━━━━━━━━━",
                f"秘境：{team.get('rift_name', '未知秘境')}（ID:{team.get('rift_id', '?')}）",
                f"队长：{leader_name}",
                f"成员（{len(members)}/{self.MAX_MEMBERS}）：",
            ]
            for member_id, info in members.items():
                info = info or {}
                mark = "👑" if member_id == leader_id else "·"
                lines.append(f"  {mark} {info.get('name', str(member_id)[:8])}（境界等级 {info.get('level', 0)}）")
            lines.append("━━━━━━━━━━━━━━━")
            if len(members) < self.MIN_MEMBERS:
                lines.append(f"💡 还需 {self.MIN_MEMBERS - len(members)} 名队员，邀请同道：/组队秘境 加入 {team_id}")
            if team.get("leader") == player.user_id:
                lines.append("💡 队长开启：/组队秘境 开始（全队需空闲，每人每日 1 次）")
            else:
                lines.append("💡 等待队长发送 /组队秘境 开始")
            lines.append("💡 /组队秘境 离开 · 队长可 /组队秘境 解散")
            return "\n".join(lines)

        lines = [
            "🌀【组队秘境】2~3 人组队挑战，每人每日 1 次",
            "━━━━━━━━━━━━━━━",
            "📜 可创建秘境：",
        ]
        try:
            async with self.db.conn.execute(
                "SELECT rift_id, rift_name, rift_level, required_level FROM rifts "
                "ORDER BY rift_level ASC, rift_id ASC"
            ) as cur:
                rifts = [dict(r) for r in await cur.fetchall()]
        except Exception:
            rifts = []
        if rifts:
            for r in rifts:
                req = int(r.get("required_level") or 0)
                req_text = "无限制" if req <= 0 else f"需{self._level_name(req)}"
                lines.append(f"  [{r['rift_id']}] {r['rift_name']}（{req_text}）")
        else:
            lines.append("  暂无可进入的秘境")

        lines.append("")
        lines.append("🤝 招募中的队伍：")
        try:
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key LIKE ?",
                (f"{self.DATA_PREFIX}%",),
            ) as cur:
                rows = await cur.fetchall()
        except Exception:
            rows = []
        teams = []
        for row in rows:
            team = self._parse_team(row[1])
            if team and team.get("id"):
                teams.append(team)
        teams.sort(key=lambda t: int(t.get("created") or 0), reverse=True)
        if teams:
            for team in teams[:10]:
                members = team.get("members") or {}
                leader_name = (members.get(team.get("leader")) or {}).get("name", "队长")
                lines.append(
                    f"  #{team['id']} {team.get('rift_name', '秘境')} · 队长 {leader_name} "
                    f"({len(members)}/{self.MAX_MEMBERS}) → /组队秘境 加入 {team['id']}"
                )
        else:
            lines.append("  暂无招募中的队伍，快来创建第一支队伍吧！")

        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 创建：/组队秘境 创建 <秘境ID>（需至少 2 人，上限 3 人）")
        lines.append("💡 加入：/组队秘境 加入 <队伍ID> · 开始：/组队秘境 开始")
        lines.append("💡 离开：/组队秘境 离开 · 解散：/组队秘境 解散（队长）")
        return "\n".join(lines)
