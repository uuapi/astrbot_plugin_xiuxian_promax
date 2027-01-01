# tests/test_new_gameplay_v3_88_0.py
"""v3.88.0 玩法深化与修正（第二十六批）：巢穴驰援/秘境扫荡/提前退出事务与快照同步"""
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
Rift = _imp("models_extended").Rift
UserStatus = _imp("models_extended").UserStatus
DataBase = _imp("data.data_manager").DataBase
MigrationManager = _imp("data.migration").MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
NestDefenseManager = _imp("managers.nest_defense_manager").NestDefenseManager
RiftEnhanceManager = _imp("managers.rift_enhance").RiftEnhanceManager
ExitManager = _imp("managers.exit_manager").ExitManager
AdventureManager = _imp("managers.adventure_manager").AdventureManager


class NewGameplayV3880Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3880.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.nest = NestDefenseManager(self.db, None, self.ring)
        self.rift_enhance = RiftEnhanceManager(self.db)
        self.exit_mgr = ExitManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=30, items=None):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        p.permanent_bonus = "{}"
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, level_index=level, gold=gold, experience=exp,
            permanent_bonus="{}",
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _start_nest(self, target=999999):
        ok, msg = await self.nest.start()
        self.assertTrue(ok, msg)
        raw = await self.db.ext.get_system_config(self.nest.STATE_KEY)
        state = json.loads(raw)
        state["target"] = target
        state["end_ts"] = int(time.time()) + 3600
        await self.db.ext.set_system_config(
            self.nest.STATE_KEY, json.dumps(state, ensure_ascii=False)
        )
        await self.db.ext.set_system_config(self.nest.PROGRESS_KEY, "0")
        return state

    async def _mk_rift(self, required_level=0, rewards=None):
        rewards = rewards or {"exp": [1000, 1000], "gold": [1000, 1000]}
        return await self.db.ext.create_rift(Rift(
            0, "测试秘境", 1, required_level, json.dumps(rewards, ensure_ascii=False)
        ))

    # ===== 1. 巢穴驰援：失败/状态变更不吞次数，并发限次与结算原子化 =====

    async def test_nest_failed_combat_does_not_consume_slot(self):
        await self._mk_player("nf1")
        state = await self._start_nest()
        player = await self._fresh("nf1")
        cnt_key = f"nest_cnt_{state['event_id']}_nf1"
        with patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            side_effect=RuntimeError("combat boom"),
        ):
            with self.assertRaises(RuntimeError):
                await self.nest.contribute(player)
        self.assertEqual(await self.db.ext.syscfg_get_number(cnt_key), 0,
                         "战斗异常不得扣除驰援次数")
        self.assertIsNotNone(await self.nest.get_active_state())

    async def test_nest_state_change_does_not_consume_slot(self):
        await self._mk_player("nf2")
        state = await self._start_nest()
        player = await self._fresh("nf2")
        cnt_key = f"nest_cnt_{state['event_id']}_nf2"
        orig_begin = self.db.begin_immediate

        async def close_then_begin(*args, **kwargs):
            closed = dict(state)
            closed["open"] = False
            await self.db.ext.set_system_config(
                self.nest.STATE_KEY, json.dumps(closed, ensure_ascii=False)
            )
            return await orig_begin(*args, **kwargs)

        with patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            lambda self, a, b: {"winner": "nf2", "damage_to_boss": 500},
        ), patch.object(self.db, "begin_immediate", side_effect=close_then_begin):
            ok, msg = await self.nest.contribute(player)
        self.assertTrue(ok)
        self.assertIn("已结算", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(cnt_key), 0,
                         "活动已结算回滚不得吞掉驰援次数")

    async def test_nest_concurrent_contribute_limit_and_damage(self):
        await self._mk_player("nf3", level=10, exp=100000)
        state = await self._start_nest(target=999999)
        player = await self._fresh("nf3")
        wave_hp = 400 + 200 * 10
        damage = int(wave_hp * 1.2)
        with patch(
            f"{PKG}.managers.nest_defense_manager.random.uniform",
            return_value=1.0,
        ), patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            lambda self, a, b: {"winner": "nf3", "damage_to_boss": 500},
        ):
            results = await asyncio.gather(*[
                self.nest.contribute(player) for _ in range(5)
            ])
        ok_results = [r for r in results if r[0]]
        self.assertEqual(len(ok_results), NestDefenseManager.DAILY_HUNTS,
                         "并发驰援最多只能成功每日次数上限")
        cnt_key = f"nest_cnt_{state['event_id']}_nf3"
        self.assertEqual(await self.db.ext.syscfg_get_number(cnt_key),
                         NestDefenseManager.DAILY_HUNTS)
        self.assertEqual(
            await self.db.ext.syscfg_get_number(self.nest.PROGRESS_KEY),
            damage * NestDefenseManager.DAILY_HUNTS,
            "成功次数与镇压进度必须一致",
        )
        self.assertEqual(
            await self.db.ext.syscfg_get_number(self.nest._dmg_prefix(state["event_id"]) + "nf3"),
            damage * NestDefenseManager.DAILY_HUNTS,
            "个人累计镇压必须与成功次数一致",
        )
        failed_msgs = [r[1] for r in results if not r[0]]
        self.assertTrue(all("次数已用尽" in m for m in failed_msgs), failed_msgs)

    async def test_nest_settle_top3_stones_and_repeat_idempotent(self):
        for uid in ("ns_a", "ns_b", "ns_c", "ns_d"):
            await self._mk_player(uid, gold=0, exp=0)
        state = await self._start_nest(target=600)
        for uid, dmg in (("ns_a", 300), ("ns_b", 200), ("ns_c", 100)):
            await self.db.ext.set_system_config(self.nest._dmg_prefix(state["event_id"]) + uid, str(dmg))
        await self.db.ext.set_system_config(self.nest.PROGRESS_KEY, "600")
        msg = await self.nest._settle(state, True)
        self.assertIn("🥇", msg)
        self.assertIn("洗练石x2", msg)
        self.assertIn("洗练石x1", msg)
        self.assertIn("兽潮平定", msg)
        fresh = {uid: await self._fresh(uid) for uid in ("ns_a", "ns_b", "ns_c", "ns_d")}
        for uid in fresh:
            self.assertEqual(fresh[uid].gold, 5000)
            self.assertEqual(fresh[uid].experience, 8000)
        self.assertEqual(json.loads(fresh["ns_a"].storage_ring_items).get("洗练石"), 2)
        self.assertEqual(json.loads(fresh["ns_b"].storage_ring_items).get("洗练石"), 1)
        self.assertEqual(json.loads(fresh["ns_c"].storage_ring_items).get("洗练石"), 1)
        self.assertEqual(json.loads(fresh["ns_d"].storage_ring_items).get("洗练石", 0), 0)
        final_state = await self.nest.get_state()
        self.assertFalse(final_state.get("open", True))
        self.assertIsNone(await self.db.ext.get_system_config(self.nest.PROGRESS_KEY))
        self.assertEqual(
            await self.db.ext.syscfg_get_number(self.nest._dmg_prefix(state["event_id"]) + "ns_a"), 0
        )
        self.assertEqual(await self.nest._settle(state, True), "", "重复结算应被拒绝")
        again = await self._fresh("ns_a")
        self.assertEqual(again.gold, 5000, "重复结算不得重复发奖")
        self.assertEqual(json.loads(again.storage_ring_items).get("洗练石"), 2,
                         "重复结算不得重复发洗练石")

    async def test_nest_settle_rolls_back_all_on_failure(self):
        await self._mk_player("nr1", gold=100, exp=50)
        state = await self._start_nest(target=500)
        await self.db.ext.set_system_config(self.nest._dmg_prefix(state["event_id"]) + "nr1", "500")
        await self.db.ext.set_system_config(self.nest.PROGRESS_KEY, "500")
        old_raw = json.dumps(state, ensure_ascii=False)
        with patch.object(self.db, "get_player_by_id",
                          new=AsyncMock(side_effect=RuntimeError("db boom"))):
            with self.assertRaises(RuntimeError):
                await self.nest._settle(state, True)
        self.assertEqual(await self.db.ext.get_system_config(self.nest.STATE_KEY), old_raw,
                         "结算失败必须回滚活动状态，保留可重试机会")
        self.assertEqual(await self.db.ext.get_system_config(self.nest.PROGRESS_KEY), "500")
        self.assertEqual(
            await self.db.ext.get_system_config(self.nest._dmg_prefix(state["event_id"]) + "nr1"), "500"
        )
        p = await self._fresh("nr1")
        self.assertEqual(p.gold, 100, "结算失败不得发放灵石")
        self.assertEqual(p.experience, 50, "结算失败不得发放修为")
        self.assertEqual(json.loads(p.storage_ring_items).get("洗练石", 0), 0,
                         "结算失败不得发放洗练石")

    async def test_nest_settle_storage_failure_does_not_block(self):
        for uid in ("nc1", "nc2", "nc3"):
            await self._mk_player(uid, gold=0, exp=0)
        state = await self._start_nest(target=600)
        for uid, dmg in (("nc1", 300), ("nc2", 200), ("nc3", 100)):
            await self.db.ext.set_system_config(self.nest._dmg_prefix(state["event_id"]) + uid, str(dmg))
        with patch.object(
            self.ring, "store_item",
            new=AsyncMock(side_effect=[(False, "full"), RuntimeError("ring boom"), (True, "")]),
        ):
            msg = await self.nest._settle(state, True)
        self.assertIn("兽潮平定", msg)
        final_state = await self.nest.get_state()
        self.assertFalse(final_state.get("open", True))
        for uid in ("nc1", "nc2", "nc3"):
            p = await self._fresh(uid)
            self.assertEqual(p.gold, 5000)
            self.assertEqual(p.experience, 8000)
        self.assertEqual(await self.nest._settle(state, True), "", "重复结算应被拒绝")

    # ===== 2. 秘境扫荡：次数/门票/奖励单事务，最新境界校验与快照同步 =====

    async def test_rift_sweep_failure_rolls_back_slot_and_rewards(self):
        rift_id = await self._mk_rift()
        await self._mk_player("rs_rb", gold=10000, exp=100, level=10)
        player = await self._fresh("rs_rb")
        key = self.rift_enhance._sweep_key("rs_rb", rift_id)
        with patch.object(self.db, "add_player_exp",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await self.rift_enhance.sweep(player, rift_id)
        self.assertEqual(await self.db.ext.syscfg_get_number(key), 0,
                         "发奖失败不得占用扫荡次数")
        fresh = await self._fresh("rs_rb")
        self.assertEqual(fresh.gold, 10000, "发奖失败不得扣除门票")
        self.assertEqual(fresh.experience, 100)

    async def test_rift_sweep_insufficient_fee_does_not_consume_slot(self):
        rift_id = await self._mk_rift()
        await self._mk_player("rs_fee", gold=0, exp=0, level=10)
        player = await self._fresh("rs_fee")
        ok, msg = await self.rift_enhance.sweep(player, rift_id)
        self.assertFalse(ok)
        self.assertIn("门票", msg)
        self.assertEqual(
            await self.db.ext.syscfg_get_number(self.rift_enhance._sweep_key("rs_fee", rift_id)), 0
        )

    async def test_rift_sweep_uses_fresh_level_not_caller_snapshot(self):
        rift_id = await self._mk_rift(required_level=0)
        await self._mk_player("rs_high", gold=10000, exp=0, level=10)
        await self._mk_player("rs_low", gold=10000, exp=0, level=0)
        high_stale = await self._fresh("rs_high")
        high_stale.level_index = 0
        ok, msg = await self.rift_enhance.sweep(high_stale, rift_id)
        self.assertTrue(ok, f"调用方过期低境界不应误拒: {msg}")
        low_stale = await self._fresh("rs_low")
        low_stale.level_index = 20
        ok2, msg2 = await self.rift_enhance.sweep(low_stale, rift_id)
        self.assertFalse(ok2)
        self.assertIn("境界", msg2)
        self.assertEqual(
            await self.db.ext.syscfg_get_number(self.rift_enhance._sweep_key("rs_low", rift_id)), 0
        )

    async def test_rift_sweep_concurrent_limit(self):
        rift_id = await self._mk_rift()
        await self._mk_player("rs_race", gold=100000, exp=0, level=10)
        player = await self._fresh("rs_race")
        results = await asyncio.gather(*[
            self.rift_enhance.sweep(player, rift_id) for _ in range(5)
        ])
        ok_results = [r for r in results if r[0]]
        self.assertEqual(len(ok_results), RiftEnhanceManager.SWEEP_DAILY_LIMIT,
                         "并发扫荡最多只能成功每日次数上限")
        key = self.rift_enhance._sweep_key("rs_race", rift_id)
        self.assertEqual(await self.db.ext.syscfg_get_number(key),
                         RiftEnhanceManager.SWEEP_DAILY_LIMIT)
        fresh = await self._fresh("rs_race")
        # 每次净增 (800 - 200) = 600 灵石，修为 +800
        self.assertEqual(fresh.gold, 100000 + 600 * RiftEnhanceManager.SWEEP_DAILY_LIMIT)
        self.assertEqual(fresh.experience, 800 * RiftEnhanceManager.SWEEP_DAILY_LIMIT)
        failed = [r[1] for r in results if not r[0]]
        self.assertTrue(all("已扫荡" in m for m in failed), failed)

    async def test_rift_sweep_syncs_caller_gold_exp(self):
        rift_id = await self._mk_rift()
        await self._mk_player("rs_sync", gold=1000, exp=0, level=10)
        stale = await self._fresh("rs_sync")
        stale.gold = 0
        stale.experience = 0
        ok, msg = await self.rift_enhance.sweep(stale, rift_id)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("rs_sync")
        self.assertEqual(fresh.gold, 1600)
        self.assertEqual(fresh.experience, 800)
        self.assertEqual(stale.gold, 1600, "扫荡后应同步调用方灵石")
        self.assertEqual(stale.experience, 800, "扫荡后应同步调用方修为")
        self.assertIn("今日剩余扫荡次数：2", msg)

    # ===== 3. 提前退出：状态清空与奖励单事务，失败回滚与并发唯一结算 =====

    async def test_early_exit_adventure_transactional_and_sync(self):
        fixed = int(time.time())
        await self._mk_player("ex1", gold=1000, exp=200, level=5)
        await self.db.ext.set_user_busy(
            "ex1", UserStatus.ADVENTURING, fixed + 600,
            extra_data={"route_key": "scout"},
        )
        await self.db.conn.execute(
            "UPDATE user_cd SET create_time = ?, scheduled_time = ? WHERE user_id = ?",
            (fixed - 600, fixed + 600, "ex1"),
        )
        await self.db.conn.commit()
        adv = AdventureManager(self.db, None)
        route = adv.routes.get("scout") or next(iter(adv.routes.values()))
        exp_reward = int(10 * route["base_exp_per_min"] + 5 * route["level_bonus_exp"] * 0.5)
        gold_reward = int(10 * route["base_gold_per_min"] + 5 * route["level_bonus_gold"] * 0.5)
        stale = await self._fresh("ex1")
        stale.gold = 0
        stale.experience = 0
        with patch(f"{PKG}.managers.exit_manager.time.time", return_value=fixed):
            ok, msg = await self.exit_mgr.early_exit(stale)
        self.assertTrue(ok, msg)
        self.assertIn("提前退出历练", msg)
        fresh = await self._fresh("ex1")
        self.assertEqual(fresh.gold, 1000 + gold_reward)
        self.assertEqual(fresh.experience, 200 + exp_reward)
        self.assertEqual(stale.gold, fresh.gold, "提前退出后应同步调用方灵石")
        self.assertEqual(stale.experience, fresh.experience, "提前退出后应同步调用方修为")
        cd = await self.db.ext.get_user_cd("ex1")
        self.assertEqual(cd.type, UserStatus.IDLE)
        ok2, msg2 = await self.exit_mgr.early_exit(await self._fresh("ex1"))
        self.assertFalse(ok2)
        self.assertIn("不支持提前退出", msg2)

    async def test_early_exit_adventure_rollback_on_reward_failure(self):
        fixed = int(time.time())
        await self._mk_player("ex_rb", gold=1000, exp=200, level=5)
        await self.db.ext.set_user_busy(
            "ex_rb", UserStatus.ADVENTURING, fixed + 600,
            extra_data={"route_key": "scout"},
        )
        await self.db.conn.execute(
            "UPDATE user_cd SET create_time = ?, scheduled_time = ? WHERE user_id = ?",
            (fixed - 600, fixed + 600, "ex_rb"),
        )
        await self.db.conn.commit()
        player = await self._fresh("ex_rb")
        with patch(f"{PKG}.managers.exit_manager.time.time", return_value=fixed), \
                patch.object(self.db, "add_player_exp",
                             new=AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await self.exit_mgr.early_exit(player)
        cd = await self.db.ext.get_user_cd("ex_rb")
        self.assertEqual(cd.type, UserStatus.ADVENTURING,
                         "发奖失败必须回滚状态清空，保留重试机会")
        self.assertEqual(cd.create_time, fixed - 600)
        fresh = await self._fresh("ex_rb")
        self.assertEqual(fresh.gold, 1000, "发奖失败不得发放灵石")
        self.assertEqual(fresh.experience, 200, "发奖失败不得发放修为")

    async def test_early_exit_rift_transactional_and_sync(self):
        fixed = int(time.time())
        rift_id = await self._mk_rift(rewards={"exp": [1000, 1000], "gold": [1000, 1000]})
        await self._mk_player("ex2", gold=100, exp=50, level=0)
        await self.db.ext.set_user_busy(
            "ex2", UserStatus.EXPLORING, fixed + 600,
            extra_data={"rift_id": rift_id},
        )
        await self.db.conn.execute(
            "UPDATE user_cd SET create_time = ?, scheduled_time = ? WHERE user_id = ?",
            (fixed - 600, fixed + 600, "ex2"),
        )
        await self.db.conn.commit()
        stale = await self._fresh("ex2")
        stale.gold = 0
        stale.experience = 0
        with patch(f"{PKG}.managers.exit_manager.time.time", return_value=fixed):
            ok, msg = await self.exit_mgr.early_exit(stale)
        self.assertTrue(ok, msg)
        self.assertIn("提前退出秘境", msg)
        fresh = await self._fresh("ex2")
        self.assertEqual(fresh.gold, 600)
        self.assertEqual(fresh.experience, 550)
        self.assertEqual(stale.gold, 600, "秘境提前退出应同步调用方灵石")
        self.assertEqual(stale.experience, 550, "秘境提前退出应同步调用方修为")
        cd = await self.db.ext.get_user_cd("ex2")
        self.assertEqual(cd.type, UserStatus.IDLE)

    async def test_early_exit_concurrent_single_settlement(self):
        fixed = int(time.time())
        await self._mk_player("ex3", gold=1000, exp=200, level=5)
        await self.db.ext.set_user_busy(
            "ex3", UserStatus.ADVENTURING, fixed + 600,
            extra_data={"route_key": "scout"},
        )
        await self.db.conn.execute(
            "UPDATE user_cd SET create_time = ?, scheduled_time = ? WHERE user_id = ?",
            (fixed - 600, fixed + 600, "ex3"),
        )
        await self.db.conn.commit()
        adv = AdventureManager(self.db, None)
        route = adv.routes.get("scout") or next(iter(adv.routes.values()))
        exp_reward = int(10 * route["base_exp_per_min"] + 5 * route["level_bonus_exp"] * 0.5)
        gold_reward = int(10 * route["base_gold_per_min"] + 5 * route["level_bonus_gold"] * 0.5)
        p1 = await self._fresh("ex3")
        p2 = await self._fresh("ex3")
        p3 = await self._fresh("ex3")
        with patch(f"{PKG}.managers.exit_manager.time.time", return_value=fixed):
            results = await asyncio.gather(
                self.exit_mgr.early_exit(p1),
                self.exit_mgr.early_exit(p2),
                self.exit_mgr.early_exit(p3),
            )
        ok_results = [r for r in results if r[0]]
        self.assertEqual(len(ok_results), 1, "并发提前退出只能结算一次")
        fresh = await self._fresh("ex3")
        self.assertEqual(fresh.gold, 1000 + gold_reward, "并发不得重复发奖")
        self.assertEqual(fresh.experience, 200 + exp_reward, "并发不得重复发奖")


if __name__ == "__main__":
    unittest.main(verbosity=2)
