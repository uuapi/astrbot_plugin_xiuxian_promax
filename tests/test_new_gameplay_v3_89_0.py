# tests/test_new_gameplay_v3_89_0.py
"""v3.89.0 玩法深化与修正（第二十七批）：天骄榜赛季结算/斗法台开赛恢复/传承PK事务化"""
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
DataBase = _imp("data.data_manager").DataBase
MigrationManager = _imp("data.migration").MigrationManager
SeasonManager = _imp("managers.season_manager").SeasonManager
TournamentManager = _imp("managers.tournament_manager").TournamentManager
ImpartPkManager = _imp("managers.impart_pk_manager").ImpartPkManager


class FakeCombat:
    """可控战斗桩：经验 >= 5000 的一方攻击力碾压"""

    def calculate_hp_mp(self, exp):
        return 100, 50

    def calculate_atk(self, exp, atkpractice, *args):
        return 1000 if exp >= 5000 else 10

    def player_vs_player_balanced(self, s1, s2):
        return {"winner": s1.user_id}


class NewGameplayV3890Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3890.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.season = SeasonManager(self.db)
        self.tournament = TournamentManager(self.db)
        self.impart = ImpartPkManager(self.db, FakeCombat())

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items({})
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

    async def _expire_season(self, season_no=1):
        now = int(time.time())
        state = {"season_no": season_no, "start_ts": now - 1000, "end_ts": now - 10}
        await self.db.ext.set_system_config(
            "season_state", json.dumps(state, ensure_ascii=False)
        )
        return state

    async def _mk_impart(self, uid, atk_per=0.0):
        await self.db.ext.create_impart_info(uid)
        await self.db.conn.execute(
            "UPDATE impart_info SET impart_atk_per = ? WHERE user_id = ?", (atk_per, uid)
        )
        await self.db.conn.commit()

    # ===== 1. 天骄榜赛季：结算/标记/清旧数据/开新赛季单事务，失败回滚可重试 =====

    async def test_season_settle_rewards_titles_and_clears_old_data(self):
        for uid in ("se1", "se2", "se3", "se4"):
            await self._mk_player(uid)
        await self._expire_season(1)
        for uid, gain in (("se1", 400), ("se2", 300), ("se3", 200), ("se4", 100)):
            await self.db.ext.set_system_config(f"season_exp_1_{uid}", str(gain))
        summary = await self.season.ensure_season()
        self.assertIsNotNone(summary)
        self.assertIn("第 1 届天骄榜结算", summary)
        self.assertIn("当代天骄", summary)
        fresh = {uid: await self._fresh(uid) for uid in ("se1", "se2", "se3", "se4")}
        self.assertEqual(fresh["se1"].gold, 50000)
        self.assertEqual(fresh["se2"].gold, 20000)
        self.assertEqual(fresh["se3"].gold, 20000)
        self.assertEqual(fresh["se4"].gold, 8000)
        bonus = json.loads(fresh["se1"].permanent_bonus)
        self.assertIn("当代天骄", bonus.get("titles", {}))
        self.assertNotIn("当代天骄", json.loads(fresh["se2"].permanent_bonus).get("titles", {}))
        state = json.loads(await self.db.ext.get_system_config("season_state"))
        self.assertEqual(state["season_no"], 2)
        self.assertGreater(state["end_ts"], int(time.time()))
        self.assertEqual(await self.db.ext.get_system_config("season_settled_1"), "1")
        for uid in ("se1", "se2", "se3", "se4"):
            self.assertIsNone(await self.db.ext.get_system_config(f"season_exp_1_{uid}"),
                              "结算后旧赛季增量键必须清理")

    async def test_season_settle_rollback_on_reward_failure_then_retry(self):
        await self._mk_player("sr1", gold=100, exp=50)
        old_state = await self._expire_season(1)
        await self.db.ext.set_system_config("season_exp_1_sr1", "500")
        with patch.object(self.db, "add_player_gold",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            summary = await self.season.ensure_season()
        self.assertIsNone(summary)
        state = json.loads(await self.db.ext.get_system_config("season_state"))
        self.assertEqual(state, old_state, "发奖失败不得推进赛季")
        self.assertIsNone(await self.db.ext.get_system_config("season_settled_1"),
                          "发奖失败不得占用结算标记")
        self.assertEqual(await self.db.ext.get_system_config("season_exp_1_sr1"), "500",
                         "发奖失败不得清理旧赛季数据")
        p = await self._fresh("sr1")
        self.assertEqual(p.gold, 100, "发奖失败不得发放灵石")
        self.assertEqual(p.experience, 50)
        self.assertEqual(json.loads(p.permanent_bonus).get("titles", {}), {},
                         "发奖失败不得落库称号")
        # 重试可正常结算并发放奖励
        summary2 = await self.season.ensure_season()
        self.assertIsNotNone(summary2)
        fresh = await self._fresh("sr1")
        self.assertEqual(fresh.gold, 50100)
        self.assertIn("当代天骄", json.loads(fresh.permanent_bonus).get("titles", {}))
        state2 = json.loads(await self.db.ext.get_system_config("season_state"))
        self.assertEqual(state2["season_no"], 2)

    async def test_season_concurrent_ensure_settles_once(self):
        await self._mk_player("sc1", gold=0)
        await self._expire_season(1)
        await self.db.ext.set_system_config("season_exp_1_sc1", "300")
        results = await asyncio.gather(
            self.season.ensure_season(), self.season.ensure_season()
        )
        summaries = [r for r in results if r]
        self.assertEqual(len(summaries), 1, "并发赛季检查只能结算一次")
        fresh = await self._fresh("sc1")
        self.assertEqual(fresh.gold, 50000, "并发不得重复发奖")
        state = json.loads(await self.db.ext.get_system_config("season_state"))
        self.assertEqual(state["season_no"], 2)

    # ===== 2. 斗法台：开赛/发奖失败回退 running 为 signup，下次可重试 =====

    async def test_tournament_bracket_failure_reverts_to_signup_and_retries(self):
        await self._mk_player("tn1", gold=100000, exp=100000, level=20)
        await self._mk_player("tn2", gold=100000, exp=100000, level=20)
        with patch.object(TournamentManager, "_weekday", return_value=0):
            ok1, msg1 = await self.tournament.signup(await self._fresh("tn1"))
            ok2, msg2 = await self.tournament.signup(await self._fresh("tn2"))
        self.assertTrue(ok1, msg1)
        self.assertTrue(ok2, msg2)
        week_key = self.tournament._week_key()

        with patch.object(TournamentManager, "_weekday", return_value=4), \
                patch.object(self.db, "add_player_gold",
                             new=AsyncMock(side_effect=RuntimeError("payout boom"))):
            result = await self.tournament.run()
        self.assertEqual(result, "")
        state = json.loads(await self.db.ext.get_system_config(week_key))
        self.assertEqual(state.get("phase"), "signup",
                         "发奖失败必须回退报名态，避免届次卡在 running")
        self.assertEqual(set(state.get("players", [])), {"tn1", "tn2"})
        self.assertEqual((await self._fresh("tn1")).gold, 95000, "失败不得重复扣费或发奖")
        self.assertEqual((await self._fresh("tn2")).gold, 95000)

        # 下一次 tick 重试成功，奖励只发一次
        with patch.object(TournamentManager, "_weekday", return_value=4), \
                patch.object(TournamentManager, "_combat", return_value=FakeCombat()):
            msg = await self.tournament.run()
        self.assertIn("斗法台锦标赛", msg)
        self.assertIn("落幕", msg)
        state2 = json.loads(await self.db.ext.get_system_config(week_key))
        self.assertEqual(state2.get("phase"), "done")
        champion = state2.get("champion")
        runner_up = state2.get("runner_up")
        self.assertIn(champion, {"tn1", "tn2"})
        self.assertIn(runner_up, {"tn1", "tn2"})
        self.assertNotEqual(champion, runner_up)
        champ_fresh = await self._fresh(champion)
        runner_fresh = await self._fresh(runner_up)
        self.assertEqual(champ_fresh.gold, 95000 + TournamentManager.CHAMPION_GOLD)
        self.assertEqual(champ_fresh.experience, 100000 + TournamentManager.CHAMPION_EXP)
        self.assertEqual(runner_fresh.gold, 95000 + TournamentManager.RUNNER_UP_GOLD)
        with patch.object(TournamentManager, "_weekday", return_value=4):
            again = await self.tournament.run()
        self.assertEqual(again, "", "已结束届次不得重复开赛")
        self.assertEqual((await self._fresh(champion)).gold, 95000 + TournamentManager.CHAMPION_GOLD)

    # ===== 3. 传承PK：胜负结算单事务，事务内最新修为扣减与回滚 =====

    async def test_impart_pk_win_updates_both_sides_atomically(self):
        await self._mk_player("ip_w1", exp=5000)
        await self._mk_player("ip_w2", exp=0)
        await self._mk_impart("ip_w1", 0.10)
        await self._mk_impart("ip_w2", 0.20)
        attacker = await self._fresh("ip_w1")
        defender = await self._fresh("ip_w2")
        with patch("random.uniform", return_value=0.04):
            wins, log, rewards = await self.impart.challenge_impart(attacker, defender)
        self.assertTrue(wins)
        self.assertAlmostEqual(rewards.get("impart_atk_gain"), 0.04, places=6)
        self.assertAlmostEqual(rewards.get("defender_loss"), 0.02, places=6)
        a_info = await self.db.ext.get_impart_info("ip_w1")
        d_info = await self.db.ext.get_impart_info("ip_w2")
        self.assertAlmostEqual(a_info.impart_atk_per, 0.14, places=6)
        self.assertAlmostEqual(d_info.impart_atk_per, 0.18, places=6)

    async def test_impart_pk_win_rolls_back_when_defender_update_fails(self):
        await self._mk_player("ip_r1", exp=5000)
        await self._mk_player("ip_r2", exp=0)
        await self._mk_impart("ip_r1", 0.10)
        await self._mk_impart("ip_r2", 0.20)
        attacker = await self._fresh("ip_r1")
        defender = await self._fresh("ip_r2")
        a_info = await self.db.ext.get_impart_info("ip_r1")
        with patch("random.uniform", return_value=0.04), \
                patch.object(
                    self.db.ext, "get_impart_info",
                    new=AsyncMock(side_effect=[a_info, RuntimeError("defender read boom")]),
                ):
            with self.assertRaises(RuntimeError):
                await self.impart.challenge_impart(attacker, defender)
        a_after = await self.db.ext.get_impart_info("ip_r1")
        d_after = await self.db.ext.get_impart_info("ip_r2")
        self.assertAlmostEqual(a_after.impart_atk_per, 0.10, places=6,
                               msg="防守方读取失败必须回滚攻方传承增加")
        self.assertAlmostEqual(d_after.impart_atk_per, 0.20, places=6)

    async def test_impart_pk_loss_uses_fresh_exp_and_syncs_caller(self):
        await self._mk_player("ip_l1", exp=10000)
        await self._mk_player("ip_l2", exp=5000)
        attacker = await self._fresh("ip_l1")
        defender = await self._fresh("ip_l2")
        attacker.experience = 0  # 调用方过期快照，不应作为扣减基数
        with patch("random.uniform", return_value=0.04):
            wins, log, rewards = await self.impart.challenge_impart(attacker, defender)
        self.assertFalse(wins)
        self.assertEqual(rewards.get("exp_loss"), 100, "应按 DB 最新修为 10000 的 1% 扣减")
        fresh = await self._fresh("ip_l1")
        self.assertEqual(fresh.experience, 9900)
        self.assertEqual(attacker.experience, 9900, "失败扣修为后应同步调用方修为")

    async def test_impart_pk_loss_rolls_back_on_exp_failure(self):
        await self._mk_player("ip_lr", exp=10000)
        await self._mk_player("ip_lr2", exp=5000)
        attacker = await self._fresh("ip_lr")
        defender = await self._fresh("ip_lr2")
        attacker.experience = 0  # 用低战力快照保证战败，DB 最新修为仍为 10000
        with patch("random.uniform", return_value=0.04), \
                patch.object(self.db, "add_player_exp",
                             new=AsyncMock(side_effect=RuntimeError("exp boom"))):
            with self.assertRaises(RuntimeError):
                await self.impart.challenge_impart(attacker, defender)
        fresh = await self._fresh("ip_lr")
        self.assertEqual(fresh.experience, 10000, "扣修为失败不得产生部分扣减")


if __name__ == "__main__":
    unittest.main(verbosity=2)
