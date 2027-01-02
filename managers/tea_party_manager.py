# managers/tea_party_manager.py
"""灵茶会 v3.61.0 - 群聊灵茶社交活动

玩法：
- /灵茶会：查看本群茶会状态与可选茶品
- /灵茶会 举办 <茶名>：在群内发起灵茶会（默认清心茶，10 分钟内可加入，上限 8 人）
- /灵茶会 加入：赴会（每人每日最多赴会 3 次）
- /灵茶会 开始：举办者开席并支付茶资（至少 2 人；举办者每日 1 次），
  全体成员获得灵石/修为与真实材料（举办者额外得洗练石）
- 茶艺：开席时举办者 +2、赴会者 +1 茶艺点；每 5 点升 1 级（上限 Lv.10），
  茶艺每高于 Lv.1 一级，个人茶会收益 +2%（最高 +18%）
- 仙露茶：茶艺 Lv.4 解锁，茶资 12,000 灵石，收益 ×2.5
- /灵茶会 离开：成员离席；举办者离开则取消茶会（未开席不扣茶资）

约定：
- 状态存 system_config，不建新表、无需数据库迁移
  tea_party_<group_id>（JSON：host/host_name/tea/members/created/expires）
  tea_party_host_<uid>_<YYYYMMDD>（举办者每日 1 次，随日键清理）
  tea_party_join_<uid>_<YYYYMMDD>（赴会每日 3 次，随日键清理）
  tea_party_art_<uid>（茶艺点数，永久累计）
- 举办/加入/开始/离开均在 BEGIN IMMEDIATE 事务内重读状态与日键
"""

import json
import time
from typing import Dict, Optional, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["TeaPartyManager", "TEAS"]


TEAS: Dict[str, dict] = {
    "清心茶": {"cost": 2000, "mult": 1.0, "desc": "清香安神，基础茶会"},
    "灵芽茶": {"cost": 4000, "mult": 1.5, "desc": "灵芽初绽，收益 ×1.5"},
    "悟道茶": {"cost": 8000, "mult": 2.0, "desc": "茶中悟道，收益 ×2.0"},
    "仙露茶": {"cost": 12000, "mult": 2.5, "desc": "仙露烹茶，收益 ×2.5（茶艺 Lv.4 解锁）", "unlock_art": 4},
}


class TeaPartyManager:
    """灵茶会管理器"""

    MAX_MEMBERS = 8
    HOST_DAILY_LIMIT = 1
    JOIN_DAILY_LIMIT = 3
    PARTY_TTL = 600

    TEA_ART_POINTS_PER_LEVEL = 5
    TEA_ART_MAX_LEVEL = 10
    TEA_ART_BONUS_PER_LEVEL = 0.02
    HOST_ART_GAIN = 2
    GUEST_ART_GAIN = 1

    STATE_PREFIX = "tea_party_"
    HOST_PREFIX = "tea_party_host_"
    JOIN_PREFIX = "tea_party_join_"
    TEA_ART_PREFIX = "tea_party_art_"

    def __init__(self, db: DataBase):
        self.db = db

    # ===== 键与工具 =====

    @classmethod
    def _state_key(cls, group_id) -> str:
        return f"{cls.STATE_PREFIX}{group_id}"

    @classmethod
    def _host_key(cls, uid: str, day: str = None) -> str:
        day = day or time.strftime("%Y%m%d", time.localtime())
        return f"{cls.HOST_PREFIX}{uid}_{day}"

    @classmethod
    def _join_key(cls, uid: str, day: str = None) -> str:
        day = day or time.strftime("%Y%m%d", time.localtime())
        return f"{cls.JOIN_PREFIX}{uid}_{day}"

    @classmethod
    def tea_art_level(cls, points) -> int:
        try:
            pts = max(0, int(points or 0))
        except (TypeError, ValueError):
            pts = 0
        return min(cls.TEA_ART_MAX_LEVEL, 1 + pts // cls.TEA_ART_POINTS_PER_LEVEL)

    @classmethod
    def tea_art_bonus(cls, points) -> float:
        return (cls.tea_art_level(points) - 1) * cls.TEA_ART_BONUS_PER_LEVEL

    @classmethod
    def _tea_art_key(cls, uid: str) -> str:
        return f"{cls.TEA_ART_PREFIX}{uid}"

    @staticmethod
    def _parse_int(raw) -> int:
        try:
            return int(raw) if raw is not None and str(raw).strip() else 0
        except (TypeError, ValueError):
            return 0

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
        if not isinstance(data.get("members"), dict):
            data["members"] = {}
        return data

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

    async def _load_party_in_tx(self, group_id, now: int) -> Optional[dict]:
        raw = await self._get_raw(self._state_key(group_id))
        party = self._parse(raw)
        if party and int(party.get("expires", 0) or 0) <= now:
            await self._del_raw(self._state_key(group_id))
            return None
        return party

    async def _load_party_clean(self, group_id) -> Optional[dict]:
        try:
            await self.db.ext.ensure_system_config_table()
            raw = await self.db.ext.get_system_config(self._state_key(group_id))
            party = self._parse(raw)
            if party and int(party.get("expires", 0) or 0) <= int(time.time()):
                try:
                    await self.db.ext.delete_system_config(self._state_key(group_id))
                except Exception:
                    pass
                return None
            return party
        except Exception:
            return None

    async def _daily_used(self, key: str) -> int:
        try:
            return await self.db.ext.syscfg_get_number(key)
        except Exception:
            return 0

    # ===== 面板 =====

    async def get_panel(self, group_id, player: Player) -> str:
        if not group_id:
            return "❌ 灵茶会仅在群聊中开放。"
        art_points = await self._daily_used(self._tea_art_key(player.user_id))
        art_level = self.tea_art_level(art_points)
        party = await self._load_party_clean(group_id)
        if party:
            members = party.get("members") or {}
            now = int(time.time())
            remain = max(0, int(party.get("expires", 0) or 0) - now)
            names = "、".join(
                (info or {}).get("name", str(uid)[:8]) for uid, info in members.items()
            )
            tea = party.get("tea", "清心茶")
            cfg = TEAS.get(tea, TEAS["清心茶"])
            lines = [
                f"🍵【灵茶会】{tea} · 举办者 {party.get('host_name', '?')}",
                "━━━━━━━━━━━━━━━",
                f"状态：招募中（剩余 {remain // 60} 分 {remain % 60} 秒）",
                f"茶品：{tea}（茶资 {cfg['cost']:,} 灵石 · 收益 ×{cfg['mult']:g}）",
                f"成员（{len(members)}/{self.MAX_MEMBERS}）：{names}",
                f"🍵 我的茶艺：Lv.{self.tea_art_level(art_points)}（茶会收益 +{self.tea_art_bonus(art_points) * 100:.0f}%）",
                "━━━━━━━━━━━━━━━",
                "💡 /灵茶会 加入 赴会 · /灵茶会 开始 由举办者开席",
                "💡 /灵茶会 离开 离席（举办者离开则取消）",
            ]
            return "\n".join(lines)

        today = time.strftime("%Y%m%d")
        host_left = max(0, self.HOST_DAILY_LIMIT - await self._daily_used(self._host_key(player.user_id, today)))
        join_left = max(0, self.JOIN_DAILY_LIMIT - await self._daily_used(self._join_key(player.user_id, today)))
        lines = [
            "🍵【灵茶会】以茶会友，共悟仙途",
            "━━━━━━━━━━━━━━━",
            "可选茶品：",
        ]
        for tea_name, cfg in TEAS.items():
            lock = int(cfg.get("unlock_art", 1) or 1)
            lock_text = f"【需茶艺 Lv.{lock}】" if art_level < lock else ""
            lines.append(
                f"  · {tea_name}（茶资 {cfg['cost']:,} 灵石，收益 ×{cfg['mult']:g}）{lock_text}：{cfg['desc']}"
            )
        lines.extend([
            f"🍵 我的茶艺：Lv.{art_level}/{self.TEA_ART_MAX_LEVEL}（茶艺点 {art_points} · 茶会收益 +{self.tea_art_bonus(art_points) * 100:.0f}%）",
            f"今日举办剩余：{host_left}/{self.HOST_DAILY_LIMIT} · 今日赴会剩余：{join_left}/{self.JOIN_DAILY_LIMIT}",
            "━━━━━━━━━━━━━━━",
            "💡 举办：/灵茶会 举办 <茶名>（默认清心茶）",
            "💡 加入：/灵茶会 加入 · 开始：/灵茶会 开始（举办者，至少 2 人）",
            "💡 开席后全体成员得灵石/修为/强化石，举办者额外得洗练石",
        ])
        return "\n".join(lines)

    # ===== 举办 =====

    async def host(self, group_id, player: Player, tea_name: str = "") -> Tuple[bool, str]:
        if not group_id:
            return False, "❌ 灵茶会仅在群聊中开放。"
        tea_name = (tea_name or "").strip() or "清心茶"
        if tea_name not in TEAS:
            return False, f"❌ 未知茶品「{tea_name}」。可选：{' / '.join(TEAS)}"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        await self.db.begin_immediate()
        try:
            existing = await self._load_party_in_tx(group_id, now)
            if existing:
                await self.db.conn.rollback()
                return False, "❌ 本群已有进行中的灵茶会，请等待结束或由举办者取消。"
            # v3.100.0：举办者必须真实存在，防幽灵玩家创建茶会占群
            fresh_host = await self.db.get_player_by_id(uid)
            if not fresh_host:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，无法举办灵茶会。"
            cfg_check = TEAS.get(tea_name, {})
            need_art = int(cfg_check.get("unlock_art", 1) or 1)
            art_points = self._parse_int(await self._get_raw(self._tea_art_key(uid)))
            if self.tea_art_level(art_points) < need_art:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 【{tea_name}】需茶艺 Lv.{need_art} 解锁"
                    f"（当前茶艺 Lv.{self.tea_art_level(art_points)}，举办/赴会可积累茶艺点）。"
                )
            host_key = self._host_key(uid, day)
            raw_count = await self._get_raw(host_key)
            count = int(raw_count) if raw_count and str(raw_count).isdigit() else 0
            if count >= self.HOST_DAILY_LIMIT:
                await self.db.conn.rollback()
                return False, f"❌ 今日已举办过灵茶会（每日 {self.HOST_DAILY_LIMIT} 次），明日再来。"
            party = {
                "group_id": str(group_id),
                "host": uid,
                "host_name": fresh_host.user_name or uid[:8],
                "tea": tea_name,
                "members": {uid: {"name": fresh_host.user_name or uid[:8]}},
                "created": now,
                "expires": now + self.PARTY_TTL,
            }
            await self._put_raw(
                self._state_key(group_id), json.dumps(party, ensure_ascii=False), now
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[灵茶会] 举办异常: {e}")
            return False, "❌ 举办灵茶会失败，请稍后再试。"

        cfg = TEAS[tea_name]
        return True, (
            f"🍵 {player.user_name or uid[:8]} 举办了【{tea_name}】灵茶会！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"茶品：{tea_name}（开席时举办者支付 {cfg['cost']:,} 灵石，收益 ×{cfg['mult']:g}）\n"
            f"成员：1/{self.MAX_MEMBERS}（{self.PARTY_TTL // 60} 分钟内有效）\n"
            f"💡 群友发送 /灵茶会 加入 赴会\n"
            f"💡 到齐后举办者发送 /灵茶会 开始 开席"
        )

    # ===== 加入 =====

    async def join(self, group_id, player: Player) -> Tuple[bool, str]:
        if not group_id:
            return False, "❌ 灵茶会仅在群聊中开放。"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        await self.db.begin_immediate()
        try:
            party = await self._load_party_in_tx(group_id, now)
            if not party:
                await self.db.conn.rollback()
                return False, "❌ 本群当前没有进行中的灵茶会，发送 /灵茶会 举办 <茶名> 发起一场。"
            # v3.100.0：赴会者必须真实存在，防幽灵玩家占用参会名额/赴会次数
            fresh_guest = await self.db.get_player_by_id(uid)
            if not fresh_guest:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，无法加入灵茶会。"
            members = party.setdefault("members", {})
            if uid in members:
                await self.db.conn.rollback()
                return False, "❌ 你已在本场灵茶会中，无需重复加入。"
            if len(members) >= self.MAX_MEMBERS:
                await self.db.conn.rollback()
                return False, f"❌ 灵茶会已满员（{self.MAX_MEMBERS}/{self.MAX_MEMBERS}）。"
            join_key = self._join_key(uid, day)
            raw_count = await self._get_raw(join_key)
            count = int(raw_count) if raw_count and str(raw_count).isdigit() else 0
            if count >= self.JOIN_DAILY_LIMIT:
                await self.db.conn.rollback()
                return False, f"❌ 今日赴会次数已用完（每日 {self.JOIN_DAILY_LIMIT} 次），明日再来。"
            await self._put_raw(join_key, str(count + 1), now)
            members[uid] = {"name": fresh_guest.user_name or uid[:8]}
            party["members"] = members
            await self._put_raw(
                self._state_key(group_id), json.dumps(party, ensure_ascii=False), now
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[灵茶会] 加入异常: {e}")
            return False, "❌ 加入灵茶会失败，请稍后再试。"

        return True, (
            f"🍵 你已加入【{party.get('tea', '清心茶')}】灵茶会！\n"
            f"当前成员：{len(party.get('members') or {})}/{self.MAX_MEMBERS}\n"
            f"💡 等待举办者发送 /灵茶会 开始 开席"
        )

    # ===== 开席 =====

    async def start(self, group_id, player: Player) -> Tuple[bool, str]:
        if not group_id:
            return False, "❌ 灵茶会仅在群聊中开放。"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        results = []
        await self.db.begin_immediate()
        try:
            party = await self._load_party_in_tx(group_id, now)
            if not party:
                await self.db.conn.rollback()
                return False, "❌ 本群当前没有进行中的灵茶会。"
            if party.get("host") != uid:
                await self.db.conn.rollback()
                return False, "❌ 只有灵茶会举办者可以开席。"
            members = party.get("members") or {}
            if len(members) < 2:
                await self.db.conn.rollback()
                return False, "❌ 至少需要 2 人才能开始灵茶会，请等待群友加入。"
            host_key = self._host_key(uid, day)
            raw_host = await self._get_raw(host_key)
            host_count = int(raw_host) if raw_host and str(raw_host).isdigit() else 0
            if host_count >= self.HOST_DAILY_LIMIT:
                await self.db.conn.rollback()
                return False, f"❌ 今日已举办过灵茶会（每日 {self.HOST_DAILY_LIMIT} 次），明日再来。"

            tea_name = party.get("tea", "清心茶")
            cfg = TEAS.get(tea_name, TEAS["清心茶"])
            cost = int(cfg["cost"])
            mult = float(cfg["mult"])
            fresh_host = await self.db.get_player_by_id(uid)
            if not fresh_host:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，无法开席。"
            if int(fresh_host.gold or 0) < cost:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！【{tea_name}】开席需支付茶资 {cost:,} 灵石。"

            # v3.100.0：仅按真实存在的参会者计算人数与分红，已删除玩家不再抬高奖励基数
            present_members = []
            for member_id in members:
                if member_id == uid:
                    fresh = fresh_host
                else:
                    fresh = await self.db.get_player_by_id(member_id)
                if fresh:
                    present_members.append((member_id, fresh))
            if len(present_members) < 2:
                await self.db.conn.rollback()
                return False, "❌ 至少需要 2 人才能开始灵茶会，请等待群友加入。"

            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (cost, uid, cost),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, f"❌ 灵石不足！【{tea_name}】开席需支付茶资 {cost:,} 灵石。"
            await self._put_raw(host_key, str(host_count + 1), now)

            member_count = len(present_members)
            base_gold = 500 + 200 * member_count
            base_exp = 1000 + 400 * member_count
            for member_id, fresh in present_members:
                art_key = self._tea_art_key(member_id)
                art_points = self._parse_int(await self._get_raw(art_key))
                art_bonus = self.tea_art_bonus(art_points)
                gold_gain = max(1, int(base_gold * mult * (1 + art_bonus)))
                exp_gain = max(1, int(base_exp * mult * (1 + art_bonus)))
                items = {"强化石": 1}
                if member_id == uid:
                    items["洗练石"] = 1
                await self.db.conn.execute(
                    "UPDATE players SET gold = gold + ?, experience = experience + ? WHERE user_id = ?",
                    (gold_gain, exp_gain, member_id),
                )
                ring_items = fresh.get_storage_ring_items()
                if not isinstance(ring_items, dict):
                    ring_items = {}
                for item_name, cnt in items.items():
                    ring_items[item_name] = int(ring_items.get(item_name, 0) or 0) + cnt
                fresh.set_storage_ring_items(ring_items)
                await self.db.update_player_fields(
                    member_id, storage_ring_items=fresh.storage_ring_items, commit=False
                )
                art_gain = self.HOST_ART_GAIN if member_id == uid else self.GUEST_ART_GAIN
                new_art_points = art_points + art_gain
                await self._put_raw(art_key, str(new_art_points), now)
                results.append({
                    "uid": member_id,
                    "name": (members.get(member_id) or {}).get("name", str(member_id)[:8]),
                    "is_host": member_id == uid,
                    "items": items,
                    "gold": gold_gain,
                    "exp": exp_gain,
                    "art_gain": art_gain,
                    "art_level": self.tea_art_level(new_art_points),
                })
            await self._del_raw(self._state_key(group_id))
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[灵茶会] 开席异常: {e}")
            return False, "❌ 灵茶会开席失败，已取消（茶资未扣除），请稍后再试。"

        fresh_after = await self.db.get_player_by_id(uid)
        if fresh_after:
            player.gold = int(fresh_after.gold or 0)
            player.experience = int(fresh_after.experience or 0)
            try:
                player.set_storage_ring_items(fresh_after.get_storage_ring_items())
            except Exception:
                pass

        lines = [
            f"🍵【灵茶会】{tea_name} 开席！茶香四溢，众人论道。",
            "━━━━━━━━━━━━━━━",
            f"举办者：{party.get('host_name', uid[:8])}（支付茶资 {cost:,} 灵石）",
            f"参会人数：{len(results)} 人 · 茶品倍率 ×{mult:g}",
            "参会名单：",
        ]
        for r in results:
            item_text = "、".join(f"{k}x{v}" for k, v in r["items"].items())
            role = "（举办者）" if r["is_host"] else ""
            lines.append(
                f"  · {r['name']}{role}：+{r['gold']:,} 灵石 +{r['exp']:,} 修为 · "
                f"{item_text}（已存入储物戒）· 茶艺 +{r['art_gain']} → Lv.{r['art_level']}"
            )
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 今日已开席，明日可再次举办 /灵茶会 举办 <茶名>")
        return True, "\n".join(lines)

    # ===== 离开 / 取消 =====

    async def leave(self, group_id, player: Player) -> Tuple[bool, str]:
        if not group_id:
            return False, "❌ 灵茶会仅在群聊中开放。"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            party = await self._load_party_in_tx(group_id, now)
            if not party:
                await self.db.conn.rollback()
                return False, "❌ 本群当前没有进行中的灵茶会。"
            members = party.get("members") or {}
            if uid not in members:
                await self.db.conn.rollback()
                return False, "❌ 你不在本场灵茶会中。"
            if party.get("host") == uid:
                await self._del_raw(self._state_key(group_id))
                await self.db.conn.commit()
                return True, "🍵 举办者已取消本场灵茶会（尚未开席，茶资未扣除）。"
            del members[uid]
            party["members"] = members
            await self._put_raw(
                self._state_key(group_id), json.dumps(party, ensure_ascii=False), now
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[灵茶会] 离开异常: {e}")
            return False, "❌ 离开灵茶会失败，请稍后再试。"
        return True, "🍵 你已离开灵茶会。"
