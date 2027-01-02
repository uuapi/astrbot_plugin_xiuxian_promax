# managers/pet_breed_manager.py
"""灵兽繁育 v3.60.0 - 两名道友以灵兽配对繁育，提升双方灵兽资质

玩法：
- /灵兽繁育：查看灵兽资质、今日剩余次数与待处理请求
- /灵兽繁育 @道友：向对方发起繁育请求（双方灵兽均需 Lv.10+，资质未满）
- /灵兽繁育 接受 <道友>：接受请求；发起者支付 30,000 灵石 + 洗练石x2 + 强化石x1
- /灵兽繁育 拒绝 <道友>：拒绝请求
- /灵兽繁育 取消 <道友>：撤回自己发出的繁育请求
- 繁育成功后双方灵兽资质各 +1（0~5 阶，每阶全属性 +5%）

约定：
- 状态存 system_config，不建新表、无需数据库迁移
  pet_breed_reqs_<target_uid>（JSON：from_uid → 请求详情，10 分钟过期）
  pet_breed_daily_<uid>_<YYYYMMDD>（双方每日各 1 次，随日键清理）
  pet_breed_<uid>（资质阶数 0~5，由 PetManager 读取并计入灵兽加成）
- 接受请求在 BEGIN IMMEDIATE 事务内完成校验、扣发起者资源、双升资质与扣双方日键
"""

import json
import time
from typing import Dict, Optional, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["PetBreedManager"]


class PetBreedManager:
    """灵兽繁育管理器"""

    MAX_BREED = 5
    MIN_LEVEL = 10
    DAILY_LIMIT = 1
    REQUEST_TTL = 600
    COST_GOLD = 30000
    COST_ITEMS = {"洗练石": 2, "强化石": 1}

    REQ_PREFIX = "pet_breed_reqs_"
    DAILY_PREFIX = "pet_breed_daily_"

    def __init__(self, db: DataBase, pet_mgr, storage_ring_mgr=None):
        self.db = db
        self.pet_mgr = pet_mgr
        self.storage_ring_mgr = storage_ring_mgr

    # ===== 键与工具 =====

    @classmethod
    def _req_key(cls, user_id: str) -> str:
        return f"{cls.REQ_PREFIX}{user_id}"

    @classmethod
    def _daily_key(cls, user_id: str, day: str = None) -> str:
        day = day or time.strftime("%Y%m%d", time.localtime())
        return f"{cls.DAILY_PREFIX}{user_id}_{day}"

    @staticmethod
    def _parse_reqs(raw) -> Dict[str, dict]:
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in data.items() if isinstance(v, dict)}

    @staticmethod
    def _clean_reqs(reqs: Dict[str, dict], now: int) -> Dict[str, dict]:
        cleaned = {}
        for uid, req in (reqs or {}).items():
            try:
                expires = int(req.get("expires", 0) or 0)
            except (TypeError, ValueError):
                continue
            if expires > now:
                cleaned[str(uid)] = req
        return cleaned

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

    async def _save_reqs_in_tx(self, target_uid: str, reqs: Dict[str, dict], now: int):
        key = self._req_key(target_uid)
        if reqs:
            await self._put_raw(key, json.dumps(reqs, ensure_ascii=False), now)
        else:
            await self._del_raw(key)

    async def _load_requests_clean(self, target_uid: str) -> Dict[str, dict]:
        """非事务读取并清理过期请求（CAS 重试，避免覆盖并发新到的请求）"""
        key = self._req_key(target_uid)
        try:
            await self.db.ext.ensure_system_config_table()
        except Exception:
            return {}
        cleaned = {}
        for _ in range(5):
            try:
                raw = await self.db.ext.get_system_config(key)
            except Exception:
                return {}
            reqs = self._parse_reqs(raw)
            cleaned = self._clean_reqs(reqs, int(time.time()))
            if len(cleaned) == len(reqs):
                return cleaned
            if not raw:
                return cleaned
            new_raw = json.dumps(cleaned, ensure_ascii=False) if cleaned else ""
            try:
                if await self.db.ext.syscfg_cas(key, new_raw, raw):
                    return cleaned
            except Exception:
                return cleaned
        return cleaned

    async def _load_outgoing_clean(self, uid: str) -> list:
        """扫描其他道友待处理请求中由 uid 发出的请求（非事务只读）"""
        outgoing = []
        try:
            await self.db.ext.ensure_system_config_table()
            async with self.db.conn.execute(
                "SELECT key, value FROM system_config WHERE key LIKE ?",
                (f"{self.REQ_PREFIX}%",),
            ) as cur:
                rows = await cur.fetchall()
        except Exception:
            return outgoing
        now = int(time.time())
        for key, value in rows:
            target_uid = key[len(self.REQ_PREFIX):]
            reqs = self._parse_reqs(value)
            req = reqs.get(str(uid))
            if not isinstance(req, dict):
                continue
            try:
                expires = int(req.get("expires", 0) or 0)
            except (TypeError, ValueError):
                continue
            if expires <= now:
                continue
            outgoing.append({
                "target": target_uid,
                "target_name": req.get("target_name") or target_uid[:8],
                "pet_name": req.get("pet_name", "灵兽"),
                "remaining": max(0, expires - now),
            })
        outgoing.sort(key=lambda x: x["remaining"], reverse=True)
        return outgoing

    async def _daily_used(self, uid: str, day: str = None) -> int:
        try:
            return await self.db.ext.syscfg_get_number(self._daily_key(uid, day))
        except Exception:
            return 0

    def _pet_check(self, pet: Optional[dict], owner_label: str) -> Tuple[bool, str]:
        if not pet:
            return False, f"❌ {owner_label}还没有契约灵兽。"
        try:
            level = int(pet.get("level", 1) or 1)
        except (TypeError, ValueError):
            level = 1
        if level < self.MIN_LEVEL:
            return False, f"❌ {owner_label}的灵兽等级不足（需 Lv.{self.MIN_LEVEL}，当前 Lv.{level}）。"
        try:
            breed = int(pet.get("breed", 0) or 0)
        except (TypeError, ValueError):
            breed = 0
        if breed >= self.MAX_BREED:
            return False, f"❌ {owner_label}的灵兽繁育资质已满（{self.MAX_BREED}/{self.MAX_BREED}）。"
        return True, ""

    # ===== 面板 =====

    async def get_panel(self, player: Player) -> str:
        pet = await self.pet_mgr.get_pet(player.user_id)
        if not pet:
            return "❌ 你还没有契约灵兽，无法参与繁育。\n💡 先 /孵化灵兽 <名> 契约一只。"
        breed = int(pet.get("breed", 0) or 0)
        used = await self._daily_used(player.user_id)
        remaining = max(0, self.DAILY_LIMIT - used)
        reqs = await self._load_requests_clean(player.user_id)
        outgoing = await self._load_outgoing_clean(player.user_id)
        now = int(time.time())

        lines = [
            f"🐾【灵兽繁育】{pet['pet_name']}（Lv.{pet['level']}）",
            "━━━━━━━━━━━━━━━",
            f"繁育资质：{breed}/{self.MAX_BREED} 阶（全属性 +{breed * 5}%）",
            f"今日剩余次数：{remaining}/{self.DAILY_LIMIT}",
            "━━━━━━━━━━━━━━━",
        ]
        if reqs:
            lines.append("待处理的繁育请求：")
            for from_uid, req in list(reqs.items())[:5]:
                remain = max(0, int(req.get("expires", 0) or 0) - now)
                lines.append(
                    f"  · 来自 {req.get('from_name', from_uid)} 的【{req.get('pet_name', '灵兽')}】"
                    f"（剩余 {remain // 60} 分钟）"
                )
                lines.append(f"    接受：/灵兽繁育 接受 {from_uid} · 拒绝：/灵兽繁育 拒绝 {from_uid}")
        else:
            lines.append("待处理的繁育请求：暂无")
        if outgoing:
            lines.append("我发出的请求：")
            for req in outgoing[:5]:
                lines.append(
                    f"  · 发给 {req['target_name']} 的【{req['pet_name']}】"
                    f"（剩余 {req['remaining'] // 60} 分钟）"
                )
                lines.append(f"    撤回：/灵兽繁育 取消 {req['target']}")
        else:
            lines.append("我发出的请求：暂无")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 发起：/灵兽繁育 @道友（双方灵兽需 Lv.10+，请求 10 分钟有效）")
        lines.append(
            f"💡 接受后由发起者支付 {self.COST_GOLD:,} 灵石 + 洗练石x2 + 强化石x1，双方灵兽资质各 +1"
        )
        return "\n".join(lines)

    # ===== 发起请求 =====

    async def send_request(self, player: Player, target_id: str) -> Tuple[bool, str]:
        uid = player.user_id
        target_id = str(target_id or "").strip()
        if not target_id:
            return False, "用法：/灵兽繁育 @道友"
        if target_id == uid:
            return False, "❌ 不能与自己繁育灵兽，请 @另一位道友。"

        sender_pet = await self.pet_mgr.get_pet(uid)
        ok, msg = self._pet_check(sender_pet, "你")
        if not ok:
            return False, msg
        target = await self.db.get_player_by_id(target_id)
        if not target:
            return False, "❌ 对方道友尚未踏入仙途。"
        target_pet = await self.pet_mgr.get_pet(target_id)
        ok, msg = self._pet_check(target_pet, "对方")
        if not ok:
            return False, msg
        if await self._daily_used(uid) >= self.DAILY_LIMIT:
            return False, "❌ 你今日已繁育过灵兽，明日再来。"
        if await self._daily_used(target_id) >= self.DAILY_LIMIT:
            return False, "❌ 对方今日已繁育过灵兽，明日再来。"

        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            sender_fresh = await self.db.get_player_by_id(uid)
            if not sender_fresh:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            sender_pet = await self.pet_mgr.get_pet(uid)
            ok, msg = self._pet_check(sender_pet, "你")
            if not ok:
                await self.db.conn.rollback()
                return False, msg
            target_pet = await self.pet_mgr.get_pet(target_id)
            ok, msg = self._pet_check(target_pet, "对方")
            if not ok:
                await self.db.conn.rollback()
                return False, msg
            target_fresh = await self.db.get_player_by_id(target_id)
            if not target_fresh:
                await self.db.conn.rollback()
                return False, "❌ 对方道友尚未踏入仙途。"
            if await self._daily_used(uid) >= self.DAILY_LIMIT:
                await self.db.conn.rollback()
                return False, "❌ 你今日已繁育过灵兽，明日再来。"
            if await self._daily_used(target_id) >= self.DAILY_LIMIT:
                await self.db.conn.rollback()
                return False, "❌ 对方今日已繁育过灵兽，明日再来。"

            raw = await self._get_raw(self._req_key(target_id))
            reqs = self._clean_reqs(self._parse_reqs(raw), now)
            reqs[uid] = {
                "from": uid,
                "from_name": sender_fresh.user_name or uid[:8],
                "target_name": target_fresh.user_name or target_id[:8],
                "pet_name": sender_pet["pet_name"],
                "target_pet": target_pet["pet_name"],
                "created": now,
                "expires": now + self.REQUEST_TTL,
            }
            await self._save_reqs_in_tx(target_id, reqs, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[灵兽繁育] 发起请求异常: {e}")
            return False, "❌ 发起繁育请求失败，请稍后再试。"

        return True, (
            f"💌 已向【{target_fresh.user_name or target_id[:8]}】发出灵兽繁育请求！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"你的灵兽：{sender_pet['pet_name']}（Lv.{sender_pet['level']}）\n"
            f"对方灵兽：{target_pet['pet_name']}（Lv.{target_pet['level']}）\n"
            f"请求有效期：{self.REQUEST_TTL // 60} 分钟\n"
            f"💡 对方发送 /灵兽繁育 接受 {uid} 后，由你支付 {self.COST_GOLD:,} 灵石 + 洗练石x2 + 强化石x1，双方资质各 +1。"
        )

    # ===== 接受请求 =====

    async def accept_request(self, player: Player, from_uid: str) -> Tuple[bool, str]:
        target_uid = player.user_id
        from_uid = str(from_uid or "").strip()
        if not from_uid:
            return False, "用法：/灵兽繁育 接受 <道友>"
        if from_uid == target_uid:
            return False, "❌ 不能接受自己的繁育请求。"
        if not self.storage_ring_mgr:
            return False, "❌ 储物戒系统不可用，无法繁育灵兽。"

        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        await self.db.begin_immediate()
        try:
            target_fresh = await self.db.get_player_by_id(target_uid)
            if target_fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            raw = await self._get_raw(self._req_key(target_uid))
            reqs = self._parse_reqs(raw)
            cleaned = self._clean_reqs(reqs, now)
            if from_uid not in cleaned:
                if len(cleaned) != len(reqs) or (raw and not cleaned):
                    await self._save_reqs_in_tx(target_uid, cleaned, now)
                    await self.db.conn.commit()
                else:
                    await self.db.conn.rollback()
                return False, "❌ 繁育请求不存在或已过期，请让对方重新发起。"

            initiator = await self.db.get_player_by_id(from_uid)
            if not initiator:
                await self.db.conn.rollback()
                return False, "❌ 发起繁育的道友已不存在。"
            from_pet = await self.pet_mgr.get_pet(from_uid)
            ok, msg = self._pet_check(from_pet, "对方")
            if not ok:
                await self.db.conn.rollback()
                return False, msg
            target_pet = await self.pet_mgr.get_pet(target_uid)
            ok, msg = self._pet_check(target_pet, "你")
            if not ok:
                await self.db.conn.rollback()
                return False, msg

            from_key = self._daily_key(from_uid, day)
            target_key = self._daily_key(target_uid, day)
            from_used = await self._get_raw(from_key)
            target_used = await self._get_raw(target_key)
            if from_used and str(from_used).isdigit() and int(from_used) >= self.DAILY_LIMIT:
                await self.db.conn.rollback()
                return False, "❌ 对方今日已繁育过灵兽，请明日再约。"
            if target_used and str(target_used).isdigit() and int(target_used) >= self.DAILY_LIMIT:
                await self.db.conn.rollback()
                return False, "❌ 你今日已繁育过灵兽，明日再来。"

            fresh = await self.db.get_player_by_id(from_uid)
            if not fresh:
                await self.db.conn.rollback()
                return False, "❌ 发起繁育的道友已不存在。"
            if int(fresh.gold or 0) < self.COST_GOLD:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 发起者【{fresh.user_name or from_uid[:8]}】灵石不足"
                    f"（需 {self.COST_GOLD:,}，当前 {int(fresh.gold or 0):,}），无法完成繁育。"
                )
            items = fresh.get_storage_ring_items()
            if not isinstance(items, dict):
                items = {}
            missing = []
            for item_name, need in self.COST_ITEMS.items():
                have = int(items.get(item_name, 0) or 0)
                if have < need:
                    missing.append(f"{item_name} 需{need}/有{have}")
            if missing:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 发起者【{fresh.user_name or from_uid[:8]}】繁育材料不足：{'、'.join(missing)}。"
                )
            for item_name, need in self.COST_ITEMS.items():
                ok, msg = await self.storage_ring_mgr.retrieve_item(
                    fresh, item_name, need, external_transaction=True
                )
                if not ok:
                    await self.db.conn.rollback()
                    return False, f"❌ 扣除发起者【{item_name}】失败：{msg}"
            cursor = await self.db.conn.execute(
                "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                (self.COST_GOLD, from_uid, self.COST_GOLD),
            )
            if cursor.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ 发起者灵石不足，繁育取消。"

            new_from_breed = min(self.MAX_BREED, int(from_pet.get("breed", 0) or 0) + 1)
            new_target_breed = min(self.MAX_BREED, int(target_pet.get("breed", 0) or 0) + 1)
            await self._put_raw(
                f"pet_breed_{from_uid}", str(new_from_breed), now
            )
            await self._put_raw(
                f"pet_breed_{target_uid}", str(new_target_breed), now
            )
            from_count = int(from_used) if from_used and str(from_used).isdigit() else 0
            target_count = int(target_used) if target_used and str(target_used).isdigit() else 0
            await self._put_raw(from_key, str(from_count + 1), now)
            await self._put_raw(target_key, str(target_count + 1), now)

            del cleaned[from_uid]
            await self._save_reqs_in_tx(target_uid, cleaned, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[灵兽繁育] 接受请求异常: {e}")
            return False, "❌ 灵兽繁育失败，已取消（资源未扣除），请稍后再试。"

        return True, (
            f"🐾【灵兽繁育】成功！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"灵兽配对：{from_pet['pet_name']} × {target_pet['pet_name']}\n"
            f"发起者【{initiator.user_name or from_uid[:8]}】支付：{self.COST_GOLD:,} 灵石 + 洗练石x2 + 强化石x1\n"
            f"双方灵兽资质各 +1：\n"
            f"  · {from_pet['pet_name']} → {new_from_breed}/{self.MAX_BREED} 阶（全属性 +{new_from_breed * 5}%）\n"
            f"  · {target_pet['pet_name']} → {new_target_breed}/{self.MAX_BREED} 阶（全属性 +{new_target_breed * 5}%）\n"
            f"💡 资质计入灵兽战斗特效、协战与灵石加成；每日每方 1 次。"
        )

    # ===== 取消（撤回）请求 =====

    async def cancel_request(self, player: Player, target_uid: str) -> Tuple[bool, str]:
        from_uid = player.user_id
        target_uid = str(target_uid or "").strip()
        if not target_uid:
            return False, "用法：/灵兽繁育 取消 <道友>"
        if target_uid == from_uid:
            return False, "❌ 不能取消发给自己的繁育请求。"
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(from_uid)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            raw = await self._get_raw(self._req_key(target_uid))
            reqs = self._parse_reqs(raw)
            cleaned = self._clean_reqs(reqs, now)
            if from_uid not in cleaned:
                if len(cleaned) != len(reqs) or (raw and not cleaned):
                    await self._save_reqs_in_tx(target_uid, cleaned, now)
                    await self.db.conn.commit()
                else:
                    await self.db.conn.rollback()
                return False, "❌ 没有找到你发给该道友的繁育请求（可能已过期或已处理）。"
            del cleaned[from_uid]
            await self._save_reqs_in_tx(target_uid, cleaned, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[灵兽繁育] 取消请求异常: {e}")
            return False, "❌ 撤回繁育请求失败，请稍后再试。"
        return True, "✅ 已撤回你发出的灵兽繁育请求。"

    # ===== 拒绝请求 =====

    async def reject_request(self, player: Player, from_uid: str) -> Tuple[bool, str]:
        target_uid = player.user_id
        from_uid = str(from_uid or "").strip()
        if not from_uid:
            return False, "用法：/灵兽繁育 拒绝 <道友>"
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(target_uid)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            raw = await self._get_raw(self._req_key(target_uid))
            reqs = self._parse_reqs(raw)
            cleaned = self._clean_reqs(reqs, now)
            if from_uid not in cleaned:
                if len(cleaned) != len(reqs) or (raw and not cleaned):
                    await self._save_reqs_in_tx(target_uid, cleaned, now)
                    await self.db.conn.commit()
                else:
                    await self.db.conn.rollback()
                return False, "❌ 没有找到该道友的繁育请求（可能已过期）。"
            del cleaned[from_uid]
            await self._save_reqs_in_tx(target_uid, cleaned, now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[灵兽繁育] 拒绝请求异常: {e}")
            return False, "❌ 拒绝繁育请求失败，请稍后再试。"
        return True, "✅ 已拒绝该灵兽繁育请求。"
