# managers/brotherhood_raid_manager.py
"""结义副本 v3.61.0 - 结义兄弟共同讨伐周常妖王

玩法：
- /结义副本：查看本周妖王血量、参与者伤害与领取状态
- /结义副本 挑战：每名结义成员每日 2 次，按境界造成伤害，共同削减妖王血量
- /结义副本 领取：妖王伏诛后，所有参与者可领取一次奖励（按结义等级结算）
- /结义副本 兑换 <物品>：每次挑战得 1 枚妖王令，可在兑换商店换取强化石/洗练石/空间石
- 每周一自动刷新妖王（周标识变化时重建）；无结义无法参与

约定：
- 状态存 system_config，不建新表、无需数据库迁移
  brotherhood_raid_<bh_id>（JSON：week/boss_name/level/max_hp/hp/participants/claimed/status）
  brotherhood_raid_daily_<uid>_<YYYYMMDD>（每人每日 2 次，随日键清理）
  brotherhood_raid_token_<uid>（妖王令，永久累计）
- 挑战与领取均在 BEGIN IMMEDIATE 事务内重读结义成员/妖王状态/日键，
  伤害与领奖不会因并发而重复或丢失
- 奖励物品全部使用真实配置物品（强化石/洗练石）
"""

import json
import random
import time
from typing import Optional, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["BrotherhoodRaidManager"]


class BrotherhoodRaidManager:
    """结义副本管理器"""

    MAX_ATTACKS_PER_DAY = 2
    RAID_PREFIX = "brotherhood_raid_"
    DAILY_PREFIX = "brotherhood_raid_daily_"
    TOKEN_PREFIX = "brotherhood_raid_token_"
    TOKEN_PER_ATTACK = 1
    OF_PREFIX = "brotherhood_of_"
    DATA_PREFIX = "brotherhood_data_"

    EXCHANGE_SHOP = {
        "强化石": {"cost": 3, "count": 1},
        "洗练石": {"cost": 6, "count": 1},
        "空间石": {"cost": 12, "count": 1},
    }

    def __init__(self, db: DataBase):
        self.db = db

    # ===== 键与工具 =====

    @classmethod
    def _raid_key(cls, bh_id: str) -> str:
        return f"{cls.RAID_PREFIX}{bh_id}"

    @classmethod
    def _daily_key(cls, uid: str, day: str = None) -> str:
        day = day or time.strftime("%Y%m%d", time.localtime())
        return f"{cls.DAILY_PREFIX}{uid}_{day}"

    @classmethod
    def _token_key(cls, uid: str) -> str:
        return f"{cls.TOKEN_PREFIX}{uid}"

    @staticmethod
    def _parse_int(raw) -> int:
        try:
            return int(raw) if raw is not None and str(raw).strip() else 0
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _week() -> str:
        return time.strftime("%Y-W%W")

    @staticmethod
    def _parse(raw) -> Optional[dict]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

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

    @staticmethod
    def _bh_level(data: dict) -> int:
        try:
            yixi = max(0, int((data or {}).get("yixi", 0) or 0))
        except (TypeError, ValueError):
            yixi = 0
        return min(10, 1 + yixi // 100)

    def _new_raid(self, data: dict, now: int) -> dict:
        level = self._bh_level(data)
        member_count = max(1, len((data or {}).get("members") or {}))
        max_hp = 8000 * level + 2000 * member_count
        return {
            "week": self._week(),
            "boss_name": f"义盟妖王·Lv.{level}",
            "level": level,
            "max_hp": max_hp,
            "hp": max_hp,
            "participants": {},
            "claimed": {},
            "status": "active",
            "created": now,
            "defeated_at": 0,
        }

    def _ensure_raid_dicts(self, raid: dict):
        if not isinstance(raid.get("participants"), dict):
            raid["participants"] = {}
        if not isinstance(raid.get("claimed"), dict):
            raid["claimed"] = {}
        try:
            raid["max_hp"] = max(1, int(raid.get("max_hp", 1) or 1))
            raid["hp"] = max(0, int(raid.get("hp", 0) or 0))
            raid["level"] = max(1, int(raid.get("level", 1) or 1))
        except (TypeError, ValueError):
            raid["max_hp"] = max(1, int(raid.get("max_hp", 1) or 1))
            raid["hp"] = max(0, int(raid.get("hp", 0) or 0))
            raid["level"] = 1

    @staticmethod
    def _hp_bar(hp: int, max_hp: int, width: int = 10) -> str:
        ratio = (hp / max_hp) if max_hp > 0 else 0
        filled = max(0, min(width, int(round(ratio * width))))
        return f"[{'█' * filled}{'░' * (width - filled)}] {hp:,}/{max_hp:,}"

    async def _load_mine(self, uid: str) -> Tuple[Optional[str], Optional[dict]]:
        try:
            await self.db.ext.ensure_system_config_table()
            bh_id = await self.db.ext.get_system_config(f"{self.OF_PREFIX}{uid}")
            if not bh_id:
                return None, None
            data = self._parse(await self.db.ext.get_system_config(f"{self.DATA_PREFIX}{bh_id}"))
            if not data or uid not in (data.get("members") or {}):
                return None, None
            return bh_id, data
        except Exception:
            return None, None

    async def _load_or_create_raid(self, bh_id: str, data: dict) -> Optional[dict]:
        """读取或按周重建妖王（事务保护，面板与挑战共用）"""
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            raid = self._parse(await self._get_raw(self._raid_key(bh_id)))
            if not raid or raid.get("week") != self._week():
                raid = self._new_raid(data, now)
                await self._put_raw(
                    self._raid_key(bh_id), json.dumps(raid, ensure_ascii=False), now
                )
            self._ensure_raid_dicts(raid)
            await self.db.conn.commit()
            return raid
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[结义副本] 读取/创建妖王异常: {e}")
            return None

    # ===== 面板 =====

    async def get_panel(self, player: Player) -> str:
        bh_id, data = await self._load_mine(player.user_id)
        if not bh_id or not data:
            return (
                "❌ 你尚未结义，无法开启结义副本。\n"
                "💡 /结义创建 <名称> 或 /结义加入 <名称> 后再来讨伐妖王。"
            )
        raid = await self._load_or_create_raid(bh_id, data)
        if not raid:
            return "❌ 结义副本状态读取失败，请稍后再试。"
        today = time.strftime("%Y%m%d")
        used = await self.db.ext.syscfg_get_number(self._daily_key(player.user_id, today))
        attacks_left = max(0, self.MAX_ATTACKS_PER_DAY - used)
        tokens = await self.db.ext.syscfg_get_number(self._token_key(player.user_id))
        participants = raid.get("participants") or {}
        my = participants.get(player.user_id) or {}
        claimed = player.user_id in (raid.get("claimed") or {})
        status = "已伏诛 ✅" if raid.get("status") == "defeated" or raid.get("hp", 0) <= 0 else "讨伐中"

        lines = [
            f"⚔️【结义副本】{raid.get('boss_name', '义盟妖王')}",
            "━━━━━━━━━━━━━━━",
            f"结义：{data.get('name', '')} · 本周：{raid.get('week', self._week())}",
            f"妖王状态：{status}",
            f"妖王气血：{self._hp_bar(int(raid.get('hp', 0)), int(raid.get('max_hp', 1)))}",
            f"我的伤害：{int(my.get('damage', 0) or 0):,} · 今日剩余挑战：{attacks_left}/{self.MAX_ATTACKS_PER_DAY}",
            f"🎫 妖王令：{tokens} 枚（/结义副本 兑换 <物品> 换取强化石/洗练石/空间石）",
        ]
        if participants:
            lines.append("参与者伤害榜：")
            ordered = sorted(
                participants.items(),
                key=lambda kv: int((kv[1] or {}).get("damage", 0) or 0),
                reverse=True,
            )
            for idx, (m_uid, info) in enumerate(ordered[:5], 1):
                info = info or {}
                mark = "（我）" if m_uid == player.user_id else ""
                lines.append(
                    f"  {idx}. {info.get('name', str(m_uid)[:8])}{mark} · "
                    f"伤害 {int(info.get('damage', 0) or 0):,} · 出手 {int(info.get('attacks', 0) or 0)} 次"
                )
        else:
            lines.append("参与者伤害榜：暂无（发送 /结义副本 挑战 唤醒妖王）")
        lines.append("━━━━━━━━━━━━━━━")
        if raid.get("status") == "defeated" or raid.get("hp", 0) <= 0:
            if claimed:
                lines.append("✅ 本周结义副本奖励已领取，下周妖王重置后再战。")
            elif player.user_id in participants:
                lines.append("🎁 妖王已伏诛！发送 /结义副本 领取 领取奖励（每人 1 次）")
            else:
                lines.append("⚔️ 你未参与本周讨伐，无法领取奖励；下周记得先挑战妖王。")
        else:
            lines.append("💡 /结义副本 挑战（每人每日 2 次，按境界造成伤害）")
            lines.append("💡 妖王伏诛后参与者可 /结义副本 领取 奖励")
        return "\n".join(lines)

    # ===== 挑战 =====

    async def challenge(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        week = self._week()
        await self.db.begin_immediate()
        try:
            bh_id = await self._get_raw(f"{self.OF_PREFIX}{uid}")
            if not bh_id:
                await self.db.conn.rollback()
                return False, "❌ 你尚未结义，无法参与结义副本。"
            data = self._parse(await self._get_raw(f"{self.DATA_PREFIX}{bh_id}"))
            if not data or uid not in (data.get("members") or {}):
                await self.db.conn.rollback()
                return False, "❌ 结义信息异常，请 /结义信息 查看。"
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"

            raid = self._parse(await self._get_raw(self._raid_key(bh_id)))
            if not raid or raid.get("week") != week:
                raid = self._new_raid(data, now)
            self._ensure_raid_dicts(raid)
            if raid.get("status") == "defeated" or int(raid.get("hp", 0)) <= 0:
                await self.db.conn.rollback()
                return False, "⚔️ 本周妖王已被击败，请等待下周重置或发送 /结义副本 领取。"

            daily_key = self._daily_key(uid, day)
            raw_count = await self._get_raw(daily_key)
            count = int(raw_count) if raw_count and str(raw_count).isdigit() else 0
            if count >= self.MAX_ATTACKS_PER_DAY:
                await self.db.conn.rollback()
                return False, f"❌ 今日挑战次数已用完（每日 {self.MAX_ATTACKS_PER_DAY} 次），明日再来。"

            bh_level = max(1, int(raid.get("level", 1) or 1))
            damage = (
                600
                + int(fresh.level_index or 0) * 250
                + bh_level * 100
                + random.randint(0, 300)
            )
            hp_before = int(raid.get("hp", 0) or 0)
            hp_after = max(0, hp_before - damage)
            actual = hp_before - hp_after
            participants = raid.setdefault("participants", {})
            entry = participants.get(uid)
            if not isinstance(entry, dict):
                entry = {"name": fresh.user_name or uid[:8], "damage": 0, "attacks": 0}
            entry["name"] = fresh.user_name or uid[:8]
            entry["damage"] = int(entry.get("damage", 0) or 0) + actual
            entry["attacks"] = int(entry.get("attacks", 0) or 0) + 1
            participants[uid] = entry
            raid["participants"] = participants
            raid["hp"] = hp_after
            defeated = hp_after <= 0
            if defeated:
                raid["status"] = "defeated"
                raid["defeated_at"] = now
            await self._put_raw(daily_key, str(count + 1), now)
            token_key = self._token_key(uid)
            tokens_before = self._parse_int(await self._get_raw(token_key))
            tokens_after = tokens_before + self.TOKEN_PER_ATTACK
            await self._put_raw(token_key, str(tokens_after), now)
            await self._put_raw(
                self._raid_key(bh_id), json.dumps(raid, ensure_ascii=False), now
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[结义副本] 挑战异常: {e}")
            return False, "❌ 挑战结义副本失败，已取消，请稍后再试。"

        remaining_attacks = max(0, self.MAX_ATTACKS_PER_DAY - (count + 1))
        lines = [
            f"⚔️ 你对【{raid.get('boss_name', '义盟妖王')}】造成了 {actual:,} 点伤害！",
            "━━━━━━━━━━━━━━━",
            f"妖王气血：{self._hp_bar(hp_after, int(raid.get('max_hp', 1)))}",
            f"今日剩余挑战：{remaining_attacks}/{self.MAX_ATTACKS_PER_DAY}",
            f"🎫 妖王令 +{self.TOKEN_PER_ATTACK}（当前 {tokens_after} 枚）",
        ]
        if defeated:
            lines.append("🎉 妖王伏诛！全体参与者可发送 /结义副本 领取 领取奖励。")
        else:
            lines.append("💡 继续 /结义副本 挑战，或等待结义兄弟协力讨伐。")
        return True, "\n".join(lines)

    # ===== 领取奖励 =====

    async def claim(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        week = self._week()
        await self.db.begin_immediate()
        try:
            bh_id = await self._get_raw(f"{self.OF_PREFIX}{uid}")
            if not bh_id:
                await self.db.conn.rollback()
                return False, "❌ 你尚未结义，无法领取结义副本奖励。"
            data = self._parse(await self._get_raw(f"{self.DATA_PREFIX}{bh_id}"))
            if not data or uid not in (data.get("members") or {}):
                await self.db.conn.rollback()
                return False, "❌ 结义信息异常，请 /结义信息 查看。"
            raid = self._parse(await self._get_raw(self._raid_key(bh_id)))
            if not raid or raid.get("week") != week:
                await self.db.conn.rollback()
                return False, "❌ 本周妖王尚未现世，请先 /结义副本 挑战。"
            self._ensure_raid_dicts(raid)
            if raid.get("status") != "defeated" and int(raid.get("hp", 0)) > 0:
                await self.db.conn.rollback()
                return False, "⚔️ 妖王尚未伏诛，暂时无法领取奖励。"
            participants = raid.get("participants") or {}
            if uid not in participants or int((participants.get(uid) or {}).get("damage", 0) or 0) <= 0:
                await self.db.conn.rollback()
                return False, "❌ 你未参与本周妖王讨伐，无法领取奖励。"
            claimed = raid.setdefault("claimed", {})
            if uid in claimed:
                await self.db.conn.rollback()
                return False, "✅ 本周结义副本奖励已领取，下周妖王重置后再战。"

            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，无法领取奖励。"
            bh_level = max(1, int(raid.get("level", self._bh_level(data)) or 1))
            gold = 3000 + 2000 * bh_level
            exp = 5000 + 3000 * bh_level
            items = {"强化石": 1}
            top_uid = max(
                participants,
                key=lambda k: int((participants.get(k) or {}).get("damage", 0) or 0),
            )
            if uid == top_uid:
                items["洗练石"] = 1

            await self.db.conn.execute(
                "UPDATE players SET experience = experience + ?, gold = gold + ? WHERE user_id = ?",
                (exp, gold, uid),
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
            claimed[uid] = now
            raid["claimed"] = claimed
            await self._put_raw(
                self._raid_key(bh_id), json.dumps(raid, ensure_ascii=False), now
            )
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[结义副本] 领取奖励异常: {e}")
            return False, "❌ 领取结义副本奖励失败，请稍后再试。"

        fresh_after = await self.db.get_player_by_id(uid)
        if fresh_after:
            player.gold = int(fresh_after.gold or 0)
            player.experience = int(fresh_after.experience or 0)
            try:
                player.set_storage_ring_items(fresh_after.get_storage_ring_items())
            except Exception:
                pass
        item_text = "、".join(f"{k}x{v}" for k, v in items.items())
        rank_note = "（伤害榜首额外获得洗练石）" if uid == top_uid else ""
        return True, (
            f"🎁【结义副本】奖励领取成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"📈 修为：+{exp:,}\n"
            f"💰 灵石：+{gold:,}\n"
            f"📦 物品：{item_text}（已存入储物戒）{rank_note}\n"
            f"💡 本周奖励已领取，下周妖王重置后可再次挑战。"
        )

    # ===== 妖王令兑换 =====

    async def get_exchange_text(self, player: Player) -> str:
        try:
            await self.db.ext.ensure_system_config_table()
            tokens = await self.db.ext.syscfg_get_number(self._token_key(player.user_id))
        except Exception:
            tokens = 0
        lines = [
            "🎫【结义副本·妖王令兑换】",
            "━━━━━━━━━━━━━━━",
            f"我的妖王令：{tokens} 枚",
            "兑换列表：",
        ]
        for item_name, cfg in self.EXCHANGE_SHOP.items():
            lines.append(f"  · {item_name}：{cfg['cost']} 枚妖王令 → {item_name}x{cfg['count']}")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append(f"💡 每次 /结义副本 挑战 可获得 {self.TOKEN_PER_ATTACK} 枚妖王令（每日 {self.MAX_ATTACKS_PER_DAY} 次）")
        lines.append("💡 兑换：/结义副本 兑换 <物品名>")
        return "\n".join(lines)

    async def exchange(self, player: Player, item_name: str) -> Tuple[bool, str]:
        uid = player.user_id
        item_name = (item_name or "").strip()
        if item_name not in self.EXCHANGE_SHOP:
            shop_text = await self.get_exchange_text(player)
            if item_name:
                return False, f"❌ 未找到兑换项【{item_name}】。\n" + shop_text
            return False, shop_text
        cfg = self.EXCHANGE_SHOP[item_name]
        cost = int(cfg["cost"])
        count = int(cfg["count"])
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            token_key = self._token_key(uid)
            have = self._parse_int(await self._get_raw(token_key))
            if have < cost:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 妖王令不足！兑换【{item_name}】需 {cost} 枚，当前 {have} 枚。\n"
                    f"💡 每次 /结义副本 挑战 可得 {self.TOKEN_PER_ATTACK} 枚妖王令。"
                )
            ring_items = fresh.get_storage_ring_items()
            if not isinstance(ring_items, dict):
                ring_items = {}
            ring_items[item_name] = int(ring_items.get(item_name, 0) or 0) + count
            fresh.set_storage_ring_items(ring_items)
            await self.db.update_player_fields(
                uid, storage_ring_items=fresh.storage_ring_items, commit=False
            )
            remaining = have - cost
            await self._put_raw(token_key, str(remaining), now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[结义副本] 兑换异常: {e}")
            return False, "❌ 兑换妖王令奖励失败，请稍后再试。"
        fresh_after = await self.db.get_player_by_id(uid)
        if fresh_after:
            try:
                player.set_storage_ring_items(fresh_after.get_storage_ring_items())
            except Exception:
                pass
        return True, (
            f"🎫【结义副本·兑换】成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"消耗妖王令：{cost} 枚（剩余 {remaining} 枚）\n"
            f"获得：{item_name}x{count}（已存入储物戒）"
        )

