# tests/test_new_gameplay_v3_95_0.py
"""v3.95.0 玩法深化与修正（第三十三批）：Boss掉落同事务 · 天材地宝原子刷新 · 银行快照同步 · 历练最新结算"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
PKG = ROOT.name

_astrbot = types.ModuleType("astrbot")
_api = types.ModuleType("astrbot.api")
_api.logger = types.SimpleNamespace(
    info=lambda *a: None, warning=lambda *a: None,
    error=lambda *a: None, exception=lambda *a: None,
)
_api.AstrBotConfig = dict
_event = types.ModuleType("astrbot.api.event")
_event.AstrMessageEvent = object
_api.event = _event
_all = types.ModuleType("astrbot.api.all")
_all.At = object
_all.Plain = object
_api.all = _all
sys.modules["astrbot"] = _astrbot
sys.modules["astrbot.api"] = _api
sys.modules["astrbot.api.event"] = _event
sys.modules["astrbot.api.all"] = _all


def _imp(mod):
    return __import__(f"{PKG}.{mod}", fromlist=["x"])


Player = _imp("models").Player
UserStatus = _imp("models_extended").UserStatus
DataBase = _imp("data.data_manager").DataBase
MigrationManager = _imp("data.migration").MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
CombatManager = _imp("managers.combat_manager").CombatManager
BossManager = _imp("managers.boss_manager").BossManager
TreasureHuntManager = _imp("managers.treasure_hunt_manager").TreasureHuntManager
BankManager = _imp("managers.bank_manager").BankManager
AdventureManager = _imp("managers.adventure_manager").AdventureManager


class NewGameplayV3950Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3950.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.combat = CombatManager()
        self.boss = BossManager(self.db, self.combat, self.cm, self.ring)
        self.treasure = TreasureHuntManager(self.db)
        self.bank = BankManager(self.db, {})
        self.adventure = AdventureManager(self.db, None)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=1, hp=1000):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        p.permanent_bonus = "{}"
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, gold=gold, experience=exp, level_index=level,
            permanent_bonus="{}",
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_boss(self, name="测试妖王", hp=100, max_hp=100, reward=500):
        cur = await self.db.conn.execute(
            "INSERT INTO boss (boss_name, boss_level, hp, max_hp, atk, defense, stone_reward, create_time, status) "
            "VALUES (?, '练气', ?, ?, 10, 0, ?, ?, 1)",
            (name, hp, max_hp, reward, int(time.time())),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _set_bank(self, uid, balance, last_time):
        await self.db.conn.execute(
            "INSERT INTO bank_accounts (user_id, balance, last_interest_time) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET balance = excluded.balance, "
            "last_interest_time = excluded.last_interest_time",
            (uid, balance, last_time),
        )
        await self.db.conn.commit()

    async def _mk_loan(self, uid, principal=1000, rate=0.0):
        now = int(time.time())
        cur = await self.db.conn.execute(
            "INSERT INTO bank_loans (user_id, principal, interest_rate, borrowed_at, due_at, status, loan_type) "
            "VALUES (?, ?, ?, ?, ?, 'active', 'normal')",
            (uid, principal, rate, now, now + 3 * 86400),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _set_adventure(self, uid, create_time, scheduled_time, route_key="scout"):
        await self.db.ext.set_user_busy(
            uid, UserStatus.ADVENTURING, scheduled_time,
            extra_data={"route_key": route_key},
        )
        await self.db.conn.execute(
            "UPDATE user_cd SET create_time = ?, scheduled_time = ? WHERE user_id = ?",
            (create_time, scheduled_time, uid),
        )
        await self.db.conn.commit()

    # ===== 1. 世界Boss：掉落骰取与储物戒入库并入击杀事务 =====

    async def test_boss_drop_storage_atomic_with_kill(self):
        boss_id = await self._mk_boss(hp=100, max_hp=100, reward=500)
        await self._mk_player("bd1", gold=100, exp=10000, hp=1000)
        battle = lambda a, b: {  # noqa: E731
            "winner": "bd1", "reward": 500, "rounds": 2,
            "player_final_hp": 500, "player_final_mp": 200,
            "boss_final_hp": 0, "combat_log": ["你击败了Boss"],
        }
        drops = [("灵兽内丹", 1), ("玄铁", 2)]
        with patch.object(self.combat, "player_vs_boss", battle), \
                patch.object(self.boss, "_roll_boss_drops", new=AsyncMock(return_value=drops)):
            ok, msg, result = await self.boss.challenge_boss("bd1")
        self.assertTrue(ok, msg)
        self.assertIsNotNone(result)
        self.assertEqual((await self.db.ext.get_boss_by_id(boss_id)).status, 0)
        fresh = await self._fresh("bd1")
        self.assertEqual(fresh.gold, 600)
        self.assertEqual(fresh.get_storage_ring_items().get("灵兽内丹"), 1)
        self.assertEqual(fresh.get_storage_ring_items().get("玄铁"), 2)
        self.assertIn("获得物品", msg)
        self.assertIn("灵兽内丹", msg)
        self.assertIn("玄铁", msg)

    async def test_boss_drop_storage_failure_rolls_back_kill(self):
        boss_id = await self._mk_boss(hp=100, max_hp=100, reward=500)
        await self._mk_player("bd2", gold=100, exp=10000, hp=1000)
        battle = lambda a, b: {  # noqa: E731
            "winner": "bd2", "reward": 500, "rounds": 2,
            "player_final_hp": 500, "player_final_mp": 200,
            "boss_final_hp": 0, "combat_log": ["你击败了Boss"],
        }
        with patch.object(self.combat, "player_vs_boss", battle), \
                patch.object(self.boss, "_roll_boss_drops",
                             new=AsyncMock(return_value=[("灵兽内丹", 1)])), \
                patch.object(self.ring, "store_item",
                             new=AsyncMock(side_effect=RuntimeError("ring boom"))):
            with self.assertRaises(RuntimeError):
                await self.boss.challenge_boss("bd2")
        self.assertEqual((await self.db.ext.get_boss_by_id(boss_id)).status, 1,
                         "掉落入库异常必须回滚 Boss 击杀状态")
        fresh = await self._fresh("bd2")
        self.assertEqual(fresh.gold, 100, "掉落入库异常不得发放击杀灵石")
        self.assertEqual(fresh.get_storage_ring_items(), {})

    # ===== 2. 天材地宝：幽灵玩家不得消耗宝物；并发刷新只成功一次 =====

    async def test_treasure_grab_missing_player_does_not_consume(self):
        now = int(time.time())
        active = {
            "name": "千年灵芝", "desc": "测试宝物", "exp": 30000, "gold": 5000,
            "spawn_ts": now, "expire_ts": now + 3600, "claimed": False,
        }
        await self.db.ext.set_system_config(
            "treasure_active", json.dumps(active, ensure_ascii=False)
        )
        ghost = Player(user_id="th_ghost", user_name="幽灵道友")
        ok, msg = await self.treasure.grab(ghost)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        state = json.loads(await self.db.ext.get_system_config("treasure_active"))
        self.assertFalse(state.get("claimed"), "不存在的玩家不得把宝物标记为已抢")

    async def test_treasure_try_spawn_concurrent_single_spawn(self):
        with patch("random.random", return_value=0.0), \
                patch("random.randint", return_value=1):
            results = await asyncio.gather(
                self.treasure.try_spawn(),
                self.treasure.try_spawn(),
            )
        winners = [r for r in results if r[0]]
        self.assertEqual(len(winners), 1, "并发定时刷新只能生成一份宝物")
        state = json.loads(await self.db.ext.get_system_config("treasure_active"))
        self.assertFalse(state.get("claimed"))
        self.assertIn(state["name"], winners[0][1])

    # ===== 3. 灵石银行：提交后按最新 DB 余额同步调用方，覆盖并发余额变动 =====

    async def test_bank_deposit_syncs_after_concurrent_gold_change(self):
        await self._mk_player("bk_dep", gold=5000)
        stale = await self._fresh("bk_dep")
        orig_add = self.db.add_player_gold

        async def add_with_concurrent(uid, delta, commit=True):
            await self.db.conn.execute(
                "UPDATE players SET gold = gold + 100 WHERE user_id = ?", (uid,)
            )
            return await orig_add(uid, delta, commit=commit)

        with patch.object(self.db, "add_player_gold", new=add_with_concurrent):
            ok, msg = await self.bank.deposit(stale, 1000)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("bk_dep")
        self.assertEqual(fresh.gold, 4100)
        self.assertEqual(stale.gold, 4100, "存款后应同步提交后的最新余额")

    async def test_bank_withdraw_syncs_after_concurrent_gold_change(self):
        await self._mk_player("bk_wd", gold=5000)
        await self._set_bank("bk_wd", 2000, int(time.time()))
        stale = await self._fresh("bk_wd")
        orig_add = self.db.add_player_gold

        async def add_with_concurrent(uid, delta, commit=True):
            await self.db.conn.execute(
                "UPDATE players SET gold = gold + 100 WHERE user_id = ?", (uid,)
            )
            return await orig_add(uid, delta, commit=commit)

        with patch.object(self.db, "add_player_gold", new=add_with_concurrent):
            ok, msg = await self.bank.withdraw(stale, 500)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("bk_wd")
        self.assertEqual(fresh.gold, 5600)
        self.assertEqual(stale.gold, 5600, "取款后应同步提交后的最新余额")

    async def test_bank_borrow_syncs_after_concurrent_gold_change(self):
        await self._mk_player("bk_br", gold=1000)
        stale = await self._fresh("bk_br")
        orig_add = self.db.add_player_gold

        async def add_with_concurrent(uid, delta, commit=True):
            await self.db.conn.execute(
                "UPDATE players SET gold = gold + 100 WHERE user_id = ?", (uid,)
            )
            return await orig_add(uid, delta, commit=commit)

        with patch.object(self.db, "add_player_gold", new=add_with_concurrent):
            ok, msg = await self.bank.borrow(stale, 1000, "normal")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("bk_br")
        self.assertEqual(fresh.gold, 2100)
        self.assertEqual(stale.gold, 2100, "放款后应同步提交后的最新余额")

    async def test_bank_repay_syncs_after_concurrent_gold_change(self):
        await self._mk_player("bk_rp", gold=2000)
        await self._mk_loan("bk_rp", principal=1000, rate=0.0)
        stale = await self._fresh("bk_rp")
        orig_deduct = self.db.deduct_player_gold_if

        async def deduct_with_concurrent(uid, amount, commit=True):
            await self.db.conn.execute(
                "UPDATE players SET gold = gold + 100 WHERE user_id = ?", (uid,)
            )
            return await orig_deduct(uid, amount, commit=commit)

        with patch.object(self.db, "deduct_player_gold_if", new=deduct_with_concurrent):
            ok, msg = await self.bank.repay(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("bk_rp")
        self.assertEqual(fresh.gold, 1100)
        self.assertEqual(stale.gold, 1100, "还款后应同步提交后的最新余额")

    # ===== 4. 历练完成：事务内按最新境界重算奖励，旧请求不误清新历练 =====

    async def test_adventure_finish_uses_fresh_level_rewards(self):
        fixed = int(time.time())
        await self._mk_player("adv_lv", gold=0, exp=0, level=1)
        await self._set_adventure("adv_lv", fixed - 1801, fixed - 1)
        route = self.adventure.routes.get("scout") or next(iter(self.adventure.routes.values()))
        event = {
            "key": "test", "desc": "测试事件",
            "exp_mult": 1.0, "gold_mult": 1.0,
            "item_chance": 0, "bonus_progress": 0,
        }
        expected_exp = (
            30 * route.get("base_exp_per_min", 40)
            + 10 * route.get("level_bonus_exp", 10)
            + route.get("completion_bonus", {}).get("exp", 0)
        )
        expected_gold = (
            30 * route.get("base_gold_per_min", 10)
            + 10 * route.get("level_bonus_gold", 2)
            + route.get("completion_bonus", {}).get("gold", 0)
        )
        orig_begin = self.db.begin_immediate

        async def level_then_begin(*args, **kwargs):
            await self.db.conn.execute(
                "UPDATE players SET level_index = 10 WHERE user_id = ?", ("adv_lv",)
            )
            await self.db.conn.commit()
            return await orig_begin(*args, **kwargs)

        with patch.object(self.db, "begin_immediate", side_effect=level_then_begin), \
                patch.object(self.adventure, "_trigger_route_event", return_value=event):
            ok, msg, data = await self.adventure.finish_adventure("adv_lv")
        self.assertTrue(ok, msg)
        self.assertIsNotNone(data)
        self.assertEqual(data["exp_reward"], expected_exp, "应按事务内最新境界计算历练奖励")
        self.assertEqual(data["gold_reward"], expected_gold)
        fresh = await self._fresh("adv_lv")
        self.assertEqual(fresh.experience, expected_exp)
        self.assertEqual(fresh.gold, expected_gold)

    async def test_adventure_finish_rejects_replaced_adventure_state(self):
        fixed = int(time.time())
        await self._mk_player("adv_swap", gold=0, exp=0, level=1)
        await self._set_adventure("adv_swap", fixed - 1801, fixed - 1)
        new_scheduled = fixed + 1800
        orig_begin = self.db.begin_immediate

        async def replace_then_begin(*args, **kwargs):
            await self.db.conn.execute(
                "UPDATE user_cd SET type = ?, create_time = ?, scheduled_time = ?, extra_data = ? "
                "WHERE user_id = ?",
                (UserStatus.ADVENTURING, fixed, new_scheduled,
                 json.dumps({"route_key": "scout"}, ensure_ascii=False), "adv_swap"),
            )
            await self.db.conn.commit()
            return await orig_begin(*args, **kwargs)

        with patch.object(self.db, "begin_immediate", side_effect=replace_then_begin):
            ok, msg, data = await self.adventure.finish_adventure("adv_swap")
        self.assertFalse(ok)
        self.assertIsNone(data)
        fresh = await self._fresh("adv_swap")
        self.assertEqual(fresh.experience, 0, "旧结算请求不得发放奖励")
        self.assertEqual(fresh.gold, 0)
        cd = await self.db.ext.get_user_cd("adv_swap")
        self.assertEqual(cd.type, UserStatus.ADVENTURING, "不得误清并发新开的历练状态")
        self.assertEqual(cd.scheduled_time, new_scheduled)


if __name__ == "__main__":
    unittest.main()
