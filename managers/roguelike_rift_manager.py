# managers/roguelike_rift_manager.py
"""肉鸽秘境 v3.59.0 - 5 层随机抉择，气血/灵蕴与真实掉落

玩法：
- /肉鸽秘境 开始：进入 5 层秘境（每日 1 次），初始 100 气血
- /肉鸽秘境 选择 <1-3>：每层从 3 个随机事件中选 1 个，结算气血/灵蕴/战利品
- /肉鸽秘境 放弃：提前结算并带走已积攒奖励（无通关奖励）
- 气血归零提前结算；踏破第 5 层获得通关额外奖励

约定：
- 状态全部存 system_config，不建新表、无需数据库迁移
  roguelike_run_<uid>（JSON：floor/hp/score/loot/options/day/created）
  roguelike_daily_<uid>_<YYYYMMDD>（每日次数，随日键清理）
- 选择与结算在同一 BEGIN IMMEDIATE 事务内完成，奖励发放后删除运行状态
- 掉落全部使用真实配置物品（强化石/洗练石/空间石）
"""

import json
import random
import time
from typing import Dict, Optional, Tuple

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["RoguelikeRiftManager"]


class RoguelikeRiftManager:
    """肉鸽秘境管理器"""

    MAX_FLOOR = 5
    DAILY_LIMIT = 1
    BASE_HP = 100
    CLEAR_BONUS_EXP = 2000
    CLEAR_BONUS_GOLD = 1000
    CLEAR_BONUS_ITEM = "空间石"

    RUN_PREFIX = "roguelike_run_"
    DAILY_PREFIX = "roguelike_daily_"

    EVENTS = [
        {
            "key": "spring",
            "name": "灵泉洗涤",
            "desc": "饮下灵泉，恢复 15 气血并悟得 10 灵蕴（安全）",
            "risk": "低",
        },
        {
            "key": "insight",
            "name": "古碑参悟",
            "desc": "参悟古碑，获得 15 灵蕴与 500 修为（安全）",
            "risk": "低",
        },
        {
            "key": "chest",
            "name": "遗宝秘匣",
            "desc": "70% 得 20 灵蕴 + 800 灵石 + 强化石；30% 触发禁制 -15 气血",
            "risk": "中",
        },
        {
            "key": "battle",
            "name": "妖兽拦路",
            "desc": "60% 胜得 25 灵蕴 + 1000 修为 + 洗练石；败 -20 气血",
            "risk": "高",
        },
        {
            "key": "trap",
            "name": "杀阵迷途",
            "desc": "50% 破阵得 30 灵蕴 + 1200 灵石；50% -10 气血",
            "risk": "中",
        },
        {
            "key": "gamble",
            "name": "秘境赌坊",
            "desc": "50% 得 35 灵蕴；50% -20 气血",
            "risk": "高",
        },
        {
            "key": "relic",
            "name": "古修洞府",
            "desc": "60% 得 25 灵蕴 + 空间石；40% -15 气血",
            "risk": "中",
        },
        {
            "key": "pills",
            "name": "药圃遗珍",
            "desc": "70% 得 15 灵蕴 + 500 灵石 + 强化石；30% -10 气血",
            "risk": "中",
        },
    ]

    def __init__(self, db: DataBase):
        self.db = db

    # ===== 键与工具 =====

    @classmethod
    def _run_key(cls, user_id: str) -> str:
        return f"{cls.RUN_PREFIX}{user_id}"

    @classmethod
    def _daily_key(cls, user_id: str, day: str = None) -> str:
        day = day or time.strftime("%Y%m%d", time.localtime())
        return f"{cls.DAILY_PREFIX}{user_id}_{day}"

    @staticmethod
    def _parse_run(raw) -> Optional[dict]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if not isinstance(data.get("options"), list):
            return None
        loot = data.get("loot")
        if not isinstance(loot, dict):
            loot = {}
        if not isinstance(loot.get("items"), dict):
            loot["items"] = {}
        data["loot"] = loot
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

    def _roll_options(self) -> list:
        picks = random.sample(self.EVENTS, 3)
        return [dict(e) for e in picks]

    @staticmethod
    def _add_item(run: dict, item_name: str, count: int = 1):
        loot = run.setdefault("loot", {})
        items = loot.setdefault("items", {})
        items[item_name] = int(items.get(item_name, 0) or 0) + int(count)

    @staticmethod
    def _items_text(items: dict) -> str:
        if not items:
            return "无"
        return "、".join(f"{k}x{v}" for k, v in items.items())

    def _format_run(self, run: dict) -> str:
        floor = int(run.get("floor", 1) or 1)
        max_floor = int(run.get("max_floor", self.MAX_FLOOR) or self.MAX_FLOOR)
        hp = int(run.get("hp", 0) or 0)
        max_hp = int(run.get("max_hp", self.BASE_HP) or self.BASE_HP)
        score = int(run.get("score", 0) or 0)
        loot = run.get("loot") or {}
        items = loot.get("items") or {}
        lines = [
            f"🌀【肉鸽秘境】第 {floor}/{max_floor} 层",
            "━━━━━━━━━━━━━━━",
            f"气血：{hp}/{max_hp} · 灵蕴：{score}",
            f"已积攒：修为 {int(loot.get('exp', 0) or 0):,} · 灵石 {int(loot.get('gold', 0) or 0):,} · 物品 {self._items_text(items)}",
            "━━━━━━━━━━━━━━━",
            "请选择前路：",
        ]
        for idx, opt in enumerate(run.get("options") or [], 1):
            lines.append(f"  [{idx}] {opt.get('name', '未知')}（{opt.get('risk', '?')}风险）")
            lines.append(f"      {opt.get('desc', '')}")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 /肉鸽秘境 选择 <1-3> · /肉鸽秘境 放弃（提前结算）")
        return "\n".join(lines)

    # ===== 开始 =====

    async def start_run(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        run = None
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            raw_run = await self._get_raw(self._run_key(uid))
            if raw_run:
                existing = self._parse_run(raw_run)
                if existing and str(existing.get("day", "")) == day:
                    await self.db.conn.rollback()
                    return False, "❌ 你已有进行中的肉鸽秘境，请先 /肉鸽秘境 选择 <1-3> 或 /肉鸽秘境 放弃。"
                await self._del_raw(self._run_key(uid))

            daily_key = self._daily_key(uid, day)
            raw_count = await self._get_raw(daily_key)
            count = int(raw_count) if raw_count and str(raw_count).isdigit() else 0
            if count >= self.DAILY_LIMIT:
                await self.db.conn.rollback()
                return False, f"❌ 今日肉鸽秘境次数已用完（每日 {self.DAILY_LIMIT} 次），明日再来。"

            await self._put_raw(daily_key, str(count + 1), now)
            run = {
                "floor": 1,
                "max_floor": self.MAX_FLOOR,
                "hp": self.BASE_HP,
                "max_hp": self.BASE_HP,
                "score": 0,
                "loot": {"exp": 0, "gold": 0, "items": {}},
                "options": self._roll_options(),
                "created": now,
                "day": day,
            }
            await self._put_raw(self._run_key(uid), json.dumps(run, ensure_ascii=False), now)
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[肉鸽秘境] 开始异常: {e}")
            return False, "❌ 进入肉鸽秘境失败，请稍后再试。"

        return True, "🌀 你踏入了变幻莫测的肉鸽秘境！\n\n" + self._format_run(run)

    # ===== 事件结算 =====

    def _resolve_option(self, run: dict, option: dict) -> str:
        key = option.get("key")
        hp = int(run.get("hp", self.BASE_HP) or 0)
        score = int(run.get("score", 0) or 0)
        loot = run.setdefault("loot", {"exp": 0, "gold": 0, "items": {}})
        loot_exp = int(loot.get("exp", 0) or 0)
        loot_gold = int(loot.get("gold", 0) or 0)
        roll = random.random()
        name = option.get("name", "未知事件")

        if key == "spring":
            hp = min(int(run.get("max_hp", self.BASE_HP) or self.BASE_HP), hp + 15)
            score += 10
            loot_exp += 300
            msg = f"💧【{name}】灵泉入体，气血恢复，灵蕴 +10，修为 +300。"
        elif key == "insight":
            score += 15
            loot_exp += 500
            msg = f"📜【{name}】古碑真意入心，灵蕴 +15，修为 +500。"
        elif key == "chest":
            if roll < 0.70:
                score += 20
                loot_gold += 800
                self._add_item(run, "强化石", 1)
                msg = f"🎁【{name}】秘匣开启！灵蕴 +20，灵石 +800，强化石 x1。"
            else:
                hp -= 15
                score += 5
                msg = f"⚠️【{name}】禁制反噬！气血 -15，勉强领悟 5 灵蕴。"
        elif key == "battle":
            if roll < 0.60:
                score += 25
                loot_exp += 1000
                self._add_item(run, "洗练石", 1)
                msg = f"⚔️【{name}】妖兽伏诛！灵蕴 +25，修为 +1000，洗练石 x1。"
            else:
                hp -= 20
                score += 5
                msg = f"🩸【{name}】妖兽凶猛，你负伤而退：气血 -20，灵蕴 +5。"
        elif key == "trap":
            if roll < 0.50:
                score += 30
                loot_gold += 1200
                msg = f"🧩【{name}】破阵而出！灵蕴 +30，灵石 +1200。"
            else:
                hp -= 10
                score += 5
                msg = f"🌀【{name}】杀阵困身：气血 -10，灵蕴 +5。"
        elif key == "gamble":
            if roll < 0.50:
                score += 35
                msg = f"🎲【{name}】赌运亨通！灵蕴 +35。"
            else:
                hp -= 20
                score += 5
                msg = f"🎲【{name}】赌运不佳：气血 -20，灵蕴 +5。"
        elif key == "relic":
            if roll < 0.60:
                score += 25
                self._add_item(run, "空间石", 1)
                msg = f"🏛️【{name}】洞府遗泽！灵蕴 +25，空间石 x1。"
            else:
                hp -= 15
                score += 5
                msg = f"🏛️【{name}】守护禁制触发：气血 -15，灵蕴 +5。"
        elif key == "pills":
            if roll < 0.70:
                score += 15
                loot_gold += 500
                self._add_item(run, "强化石", 1)
                msg = f"🌿【{name}】药圃残藏！灵蕴 +15，灵石 +500，强化石 x1。"
            else:
                hp -= 10
                score += 5
                msg = f"🌿【{name}】毒瘴弥漫：气血 -10，灵蕴 +5。"
        else:
            score += 5
            msg = f"🌫️【{name}】你在迷雾中摸索前行，灵蕴 +5。"

        loot["exp"] = loot_exp
        loot["gold"] = loot_gold
        run["loot"] = loot
        run["hp"] = max(0, hp)
        run["score"] = score
        return msg

    async def _settle_in_tx(self, uid: str, run: dict, cleared: bool):
        """事务内发放结算奖励并删除运行状态；返回 (fresh, exp_total, gold_total, items_total)"""
        fresh = await self.db.get_player_by_id(uid)
        if not fresh:
            return None
        loot = run.get("loot") or {}
        score = max(0, int(run.get("score", 0) or 0))
        exp_total = max(0, int(loot.get("exp", 0) or 0)) + score * 100
        gold_total = max(0, int(loot.get("gold", 0) or 0)) + score * 50
        items_total: Dict[str, int] = {}
        for name, count in (loot.get("items") or {}).items():
            try:
                cnt = int(count)
            except (TypeError, ValueError):
                continue
            if cnt > 0:
                items_total[name] = items_total.get(name, 0) + cnt
        if cleared:
            exp_total += self.CLEAR_BONUS_EXP
            gold_total += self.CLEAR_BONUS_GOLD
            items_total[self.CLEAR_BONUS_ITEM] = items_total.get(self.CLEAR_BONUS_ITEM, 0) + 1

        await self.db.conn.execute(
            "UPDATE players SET experience = experience + ?, gold = gold + ? WHERE user_id = ?",
            (exp_total, gold_total, uid),
        )
        if items_total:
            items = fresh.get_storage_ring_items()
            if not isinstance(items, dict):
                items = {}
            for name, cnt in items_total.items():
                items[name] = int(items.get(name, 0) or 0) + cnt
            fresh.set_storage_ring_items(items)
            await self.db.update_player_fields(
                uid, storage_ring_items=fresh.storage_ring_items, commit=False
            )
        await self._del_raw(self._run_key(uid))
        # v3.81.0：事务内重读玩家，确保返回的 gold/experience 为已入账后的最新值，
        # 供调用方同步快照（原实现返回更新前的旧快照，导致调用方余额倒退）。
        updated = await self.db.get_player_by_id(uid)
        return updated or fresh, exp_total, gold_total, items_total

    # ===== 选择 =====

    async def choose(self, player: Player, idx: int) -> Tuple[bool, str]:
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            return False, "❌ 请选择 1-3 之间的编号。"
        if idx <= 0:
            return False, "❌ 请选择 1-3 之间的编号。"
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        now = int(time.time())
        today = time.strftime("%Y%m%d", time.localtime(now))
        await self.db.begin_immediate()
        try:
            fresh = await self.db.get_player_by_id(uid)
            if fresh is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            raw_run = await self._get_raw(self._run_key(uid))
            run = self._parse_run(raw_run)
            if not run:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有进行中的肉鸽秘境。先 /肉鸽秘境 开始 吧！"
            run_day = str(run.get("day", "") or "")
            if run_day and run_day != today:
                await self._del_raw(self._run_key(uid))
                await self.db.conn.commit()
                return False, "❌ 本次肉鸽秘境已跨日过期，已自动清除，请重新 /肉鸽秘境 开始。"
            options = run.get("options") or []
            if idx > len(options):
                await self.db.conn.rollback()
                return False, f"❌ 编号超出范围，请选择 1-{len(options)}。"
            option = options[idx - 1]
            if not isinstance(option, dict):
                await self.db.conn.rollback()
                return False, "❌ 秘境事件异常，请重试。"

            old_floor = int(run.get("floor", 1) or 1)
            max_floor = int(run.get("max_floor", self.MAX_FLOOR) or self.MAX_FLOOR)
            result_text = self._resolve_option(run, option)
            hp = int(run.get("hp", 0) or 0)
            cleared = hp > 0 and old_floor >= max_floor
            finished = hp <= 0 or cleared

            if finished:
                settled = await self._settle_in_tx(uid, run, cleared)
                if settled is None:
                    await self.db.conn.rollback()
                    return False, "❌ 玩家数据不存在，无法结算。"
                fresh, exp_total, gold_total, items_total = settled
                await self.db.conn.commit()
            else:
                run["floor"] = old_floor + 1
                run["options"] = self._roll_options()
                await self._put_raw(self._run_key(uid), json.dumps(run, ensure_ascii=False), now)
                await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[肉鸽秘境] 选择异常: {e}")
            return False, "❌ 秘境抉择失败，已取消本次操作，请稍后再试。"

        if finished:
            player.gold = int(fresh.gold or 0)
            player.experience = int(fresh.experience or 0)
            if items_total:
                try:
                    player.set_storage_ring_items(fresh.get_storage_ring_items())
                except Exception:
                    pass
            score = int(run.get("score", 0) or 0)
            head = "🎉 踏破肉鸽秘境！" if cleared else "💀 气血耗尽，秘境探索结束"
            lines = [
                head,
                "━━━━━━━━━━━━━━━",
                result_text,
                f"抵达层数：{min(old_floor, max_floor)}/{max_floor} · 灵蕴：{score}",
                f"📈 修为：+{exp_total:,}",
                f"💰 灵石：+{gold_total:,}",
                f"📦 物品：{self._items_text(items_total)}（已存入储物戒）",
            ]
            if cleared:
                lines.append(
                    f"🏆 通关奖励：+{self.CLEAR_BONUS_EXP:,} 修为 +{self.CLEAR_BONUS_GOLD:,} 灵石 +{self.CLEAR_BONUS_ITEM} x1"
                )
            lines.append("━━━━━━━━━━━━━━━")
            lines.append("💡 明日可再次挑战 /肉鸽秘境 开始")
            return True, "\n".join(lines)

        return True, result_text + "\n\n" + self._format_run(run)

    # ===== 放弃 =====

    async def abandon(self, player: Player) -> Tuple[bool, str]:
        uid = player.user_id
        await self.db.ext.ensure_system_config_table()
        today = time.strftime("%Y%m%d", time.localtime())
        await self.db.begin_immediate()
        try:
            raw_run = await self._get_raw(self._run_key(uid))
            run = self._parse_run(raw_run)
            if not run:
                await self.db.conn.rollback()
                return False, "❌ 你当前没有进行中的肉鸽秘境。"
            run_day = str(run.get("day", "") or "")
            if run_day and run_day != today:
                await self._del_raw(self._run_key(uid))
                await self.db.conn.commit()
                return False, "❌ 本次肉鸽秘境已跨日过期，已自动清除，请重新 /肉鸽秘境 开始。"
            settled = await self._settle_in_tx(uid, run, False)
            if settled is None:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，无法结算。"
            fresh, exp_total, gold_total, items_total = settled
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"[肉鸽秘境] 放弃结算异常: {e}")
            return False, "❌ 放弃秘境失败，请稍后再试。"

        player.gold = int(fresh.gold or 0)
        player.experience = int(fresh.experience or 0)
        if items_total:
            try:
                player.set_storage_ring_items(fresh.get_storage_ring_items())
            except Exception:
                pass
        return True, (
            "🚪 你放弃了本次肉鸽秘境，带着已积攒的收获离开。\n"
            "━━━━━━━━━━━━━━━\n"
            f"灵蕴：{int(run.get('score', 0) or 0)}\n"
            f"📈 修为：+{exp_total:,}\n"
            f"💰 灵石：+{gold_total:,}\n"
            f"📦 物品：{self._items_text(items_total)}（已存入储物戒）\n"
            "（未通关，不享受通关额外奖励）"
        )

    # ===== 面板 =====

    async def get_run(self, user_id: str) -> Optional[dict]:
        try:
            await self.db.ext.ensure_system_config_table()
            raw = await self.db.ext.get_system_config(self._run_key(user_id))
            return self._parse_run(raw)
        except Exception:
            return None

    async def get_status_text(self, player: Player) -> str:
        run = await self.get_run(player.user_id)
        if run:
            return self._format_run(run)
        used = await self.db.ext.syscfg_get_number(self._daily_key(player.user_id))
        remaining = max(0, self.DAILY_LIMIT - used)
        return (
            "🌀【肉鸽秘境】5 层随机抉择\n"
            "━━━━━━━━━━━━━━━\n"
            "每层从 3 个随机事件中选择前路：灵泉/古碑/秘匣/妖兽/杀阵/赌坊。\n"
            "气血归零则提前结算；踏破第 5 层额外获得：\n"
            f"  +{self.CLEAR_BONUS_EXP:,} 修为 · +{self.CLEAR_BONUS_GOLD:,} 灵石 · {self.CLEAR_BONUS_ITEM} x1\n"
            "━━━━━━━━━━━━━━━\n"
            f"今日剩余次数：{remaining}/{self.DAILY_LIMIT}\n"
            "💡 /肉鸽秘境 开始 · /肉鸽秘境 选择 <1-3> · /肉鸽秘境 放弃"
        )
