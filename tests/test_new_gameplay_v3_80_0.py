# tests/test_new_gameplay_v3_80_0.py
"""v3.80.0 玩法深化与修正（第十八批）：幸运罗盘/天道盘/科举事务化与调用方快照同步"""
import asyncio
import json
import os
import random
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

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
LuckyWheelManager = _imp("managers.lucky_wheel_manager").LuckyWheelManager
DaoBetManager = _imp("managers.dao_bet_manager").DaoBetManager
QuizManager = _imp("managers.quiz_manager").QuizManager
TribulationBetManager = _imp("managers.tribulation_bet").TribulationBetManager


class NewGameplayV3800Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3800.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 幸运罗盘：次数/扣款/发奖单事务，失败整体回滚，成功同步调用方 =====

    async def test_wheel_reward_failure_rolls_back_slot_and_gold(self):
        mgr = LuckyWheelManager(self.db)
        p = await self._mk_player("wh_rb", gold=1000, exp=0)
        gold_slot = LuckyWheelManager.SLOTS[1]  # 100 灵石
        async def boom(*args, **kwargs):
            raise RuntimeError("reward boom")

        with patch.object(random, "choices", return_value=[gold_slot]), \
                patch.object(self.db, "add_player_gold", new=boom):
            ok, msg = await mgr.spin(p, paid=True)
        self.assertFalse(ok, msg)
        fresh = await self._fresh("wh_rb")
        self.assertEqual(fresh.gold, 1000, "发奖失败不得扣掉付费灵石")
        self.assertEqual(p.gold, 1000, "失败回滚后调用方余额不应被改坏")
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._paid_key("wh_rb")), 0,
                         "发奖失败不得白扣付费次数")

        with patch.object(random, "choices", return_value=[gold_slot]):
            ok, msg = await mgr.spin(p, paid=True)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("wh_rb")
        self.assertEqual(fresh.gold, 100, "1000 扣款后抽中 100 灵石应余 100")
        self.assertEqual(p.gold, fresh.gold, "付费抽奖后应同步调用方灵石")
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._paid_key("wh_rb")), 1)

    async def test_wheel_free_spin_syncs_exp_and_limits(self):
        mgr = LuckyWheelManager(self.db)
        p = await self._mk_player("wh_free", gold=0, exp=10)
        p.experience = 0  # 过期快照
        exp_slot = LuckyWheelManager.SLOTS[4]  # 3000 修为
        with patch.object(random, "choices", return_value=[exp_slot]):
            ok, msg = await mgr.spin(p, paid=False)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("wh_free")
        self.assertEqual(fresh.experience, 3010)
        self.assertEqual(p.experience, 3010, "免费抽奖后应同步调用方修为")
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._free_key("wh_free")), 1)
        ok2, msg2 = await mgr.spin(p, paid=False)
        self.assertFalse(ok2)
        self.assertIn("免费转动已用完", msg2)
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._free_key("wh_free")), 1)

    async def test_wheel_paid_insufficient_uses_fresh_balance_and_keeps_slot(self):
        mgr = LuckyWheelManager(self.db)
        p = await self._mk_player("wh_poor", gold=500)
        p.gold = 999999  # 过期快照不应误导提示/放行
        ok, msg = await mgr.spin(p, paid=True)
        self.assertFalse(ok)
        self.assertIn("500", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._paid_key("wh_poor")), 0)
        self.assertEqual((await self._fresh("wh_poor")).gold, 500)

    # ===== 2. 天道盘：押注单事务回滚、并发守恒、调用方同步、奖金入账原子 =====

    async def test_dao_bet_write_failure_rolls_back_deduction(self):
        mgr = DaoBetManager(self.db)
        p = await self._mk_player("db_rb", gold=10000)
        orig_set = self.db.ext.set_system_config

        async def boom(*args, **kwargs):
            raise RuntimeError("write boom")

        with patch.object(self.db.ext, "set_system_config", new=boom):
            ok, msg = await mgr.bet(p, "红", 1000)
        self.assertFalse(ok, msg)
        self.assertEqual((await self._fresh("db_rb")).gold, 10000, "落盘失败必须回滚扣款")
        self.assertIsNone(await self.db.ext.get_system_config(mgr._key(mgr._today())))
        self.assertIsNotNone(orig_set)

        ok, msg = await mgr.bet(p, "红", 1000)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("db_rb")
        self.assertEqual(fresh.gold, 9000)
        self.assertEqual(p.gold, 9000, "押注成功后应同步调用方灵石")
        _, state = await mgr._get_or_create()
        self.assertEqual(int(state["red_pool"]), 1000)

    async def test_dao_bet_uses_db_balance_not_stale_snapshot(self):
        mgr = DaoBetManager(self.db)
        p = await self._mk_player("db_stale", gold=5000)
        p.gold = 0  # 过期快照显示余额不足，但 DB 余额充足
        ok, msg = await mgr.bet(p, "玄", 1000)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("db_stale")
        self.assertEqual(fresh.gold, 4000)
        self.assertEqual(p.gold, 4000, "押注后应同步调用方最新余额")
        _, state = await mgr._get_or_create()
        self.assertEqual(int(state["blue_pool"]), 1000)
        ok2, msg2 = await mgr.bet(p, "红", 1000)
        self.assertFalse(ok2)
        self.assertIn("三心二意", msg2)
        self.assertEqual((await self._fresh("db_stale")).gold, 4000)

    async def test_dao_bet_payout_rollback_then_recovery_pays_once(self):
        mgr = DaoBetManager(self.db)
        await self._mk_player("db_win", gold=0)
        yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        key = mgr._key(yesterday)
        state = {
            "date": yesterday, "red_pool": 1000, "blue_pool": 0, "bets": {},
            "settled": True, "win_side": "red", "win_pool": 1000, "prize_pool": 1800,
            "pending_payouts": {"db_win": {"amount": 1000, "name": "甲"}},
            "paid": {}, "sweep_ts": 0,
        }
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))

        async def boom(*args, **kwargs):
            raise RuntimeError("payout ledger boom")

        with patch.object(self.db.ext, "set_system_config", new=boom):
            await mgr._settle_if_due()
        self.assertEqual((await self._fresh("db_win")).gold, 0,
                         "记账失败时奖金入账必须随事务回滚，不能先发钱")
        raw = await self.db.ext.get_system_config(key)
        st = json.loads(raw)
        self.assertIn("db_win", st.get("pending_payouts") or {})
        self.assertEqual(st.get("paid") or {}, {})

        st["sweep_ts"] = 0
        await self.db.ext.set_system_config(key, json.dumps(st, ensure_ascii=False))
        await mgr._settle_if_due()
        self.assertEqual((await self._fresh("db_win")).gold, 1800)
        await mgr._settle_if_due()
        self.assertEqual((await self._fresh("db_win")).gold, 1800, "补发必须幂等")

    # ===== 3. 科举：开考次数/会话单事务，作答/发修为/清场单事务并同步 =====

    async def test_quiz_start_rolls_back_slot_when_session_save_fails(self):
        mgr = QuizManager(self.db)
        await self._mk_player("qz_start", gold=0, exp=0)
        orig_set = self.db.ext.set_system_config
        calls = {"n": 0}

        async def flaky_set(key, value, commit=True):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("session save boom")
            return await orig_set(key, value, commit=commit)

        with patch.object(self.db.ext, "set_system_config", new=flaky_set):
            ok, msg = await mgr.start(await self._fresh("qz_start"))
        self.assertFalse(ok, msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._cnt_key("qz_start")), 0,
                         "会话保存失败不得白扣开考次数")
        self.assertIsNone(await self.db.ext.get_system_config(mgr._session_key("qz_start")))

        ok, msg = await mgr.start(await self._fresh("qz_start"))
        self.assertTrue(ok, msg)
        self.assertIn("第 1/3 场", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._cnt_key("qz_start")), 1)
        # 已有未答完会话时再次开考应续答且不扣次数
        ok2, msg2 = await mgr.start(await self._fresh("qz_start"))
        self.assertTrue(ok2, msg2)
        self.assertIn("继续作答", msg2)
        self.assertEqual(await self.db.ext.syscfg_get_number(mgr._cnt_key("qz_start")), 1)

    async def test_quiz_answer_rolls_back_on_reward_failure_and_syncs(self):
        mgr = QuizManager(self.db)
        p = await self._mk_player("qz_ans", gold=0, exp=10)
        q = QuizManager.QUIZ_BANK[0]
        session = {
            "questions": [
                {"q": q["q"], "options": q["options"], "answer": q["answer"], "exp": q["exp"]},
                {"q": q["q"], "options": q["options"], "answer": q["answer"], "exp": q["exp"]},
            ],
            "answers_given": {}, "results": {}, "start_ts": int(time.time()),
        }
        skey = mgr._session_key("qz_ans")
        await self.db.ext.set_system_config(skey, json.dumps(session, ensure_ascii=False))
        p.experience = 0  # 过期快照

        async def boom(*args, **kwargs):
            raise RuntimeError("exp boom")

        with patch.object(self.db, "add_player_exp", new=boom):
            ok, msg = await mgr.answer(p, 1, "B")
        self.assertFalse(ok, msg)
        raw = await self.db.ext.get_system_config(skey)
        st = json.loads(raw)
        self.assertEqual(st.get("answers_given"), {}, "发修为失败时作答记录必须回滚")
        self.assertEqual((await self._fresh("qz_ans")).experience, 10)

        ok, msg = await mgr.answer(p, 1, "B")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("qz_ans")
        self.assertEqual(fresh.experience, 10 + q["exp"])
        self.assertEqual(p.experience, fresh.experience, "答题后应同步调用方修为")
        st = json.loads(await self.db.ext.get_system_config(skey))
        self.assertEqual(st["answers_given"], {"1": "B"})

        # 末题：作答、修为、清场同事务
        ok, msg = await mgr.answer(p, 2, "B")
        self.assertTrue(ok, msg)
        self.assertIn("科举放榜", msg)
        self.assertEqual(await self.db.ext.get_system_config(skey), "")
        fresh = await self._fresh("qz_ans")
        self.assertEqual(fresh.experience, 10 + 2 * q["exp"])
        self.assertEqual(p.experience, fresh.experience)
        self.assertEqual(
            await self.db.ext.syscfg_get_number(f"weekly_quiz_qz_ans_{time.strftime('%G-W%V')}"), 1
        )

    # ===== 4. 渡劫观礼竞猜：以 DB 余额扣款并同步调用方，重复下注拦截 =====

    async def test_tribulation_bet_uses_db_balance_and_syncs(self):
        mgr = TribulationBetManager(self.db)
        target = await self._mk_player("tb_target", gold=0, level=31)
        better = await self._mk_player("tb_better", gold=5000)
        self.assertTrue(await mgr.open_pool(target, 0.5, True))
        better.gold = 0  # 过期快照不应拦截 DB 余额充足的下注
        ok, msg = await mgr.place_bet(better, 1000, "success")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("tb_better")
        self.assertEqual(fresh.gold, 4000)
        self.assertEqual(better.gold, 4000, "下注后应同步调用方灵石")
        ok2, msg2 = await mgr.place_bet(better, 100, "success")
        self.assertFalse(ok2)
        self.assertIn("已下注", msg2)

        poor = await self._mk_player("tb_poor", gold=500)
        poor.gold = 999999  # 过期快照虚高不得放行
        ok3, msg3 = await mgr.place_bet(poor, 1000, "success")
        self.assertFalse(ok3)
        self.assertIn("500", msg3)
        self.assertEqual((await self._fresh("tb_poor")).gold, 500)

    async def test_quiz_concurrent_same_question_rewards_once(self):
        mgr = QuizManager(self.db)
        p = await self._mk_player("qz_race", gold=0, exp=0)
        q = QuizManager.QUIZ_BANK[0]
        session = {
            "questions": [
                {"q": q["q"], "options": q["options"], "answer": q["answer"], "exp": q["exp"]},
                {"q": q["q"], "options": q["options"], "answer": q["answer"], "exp": q["exp"]},
            ],
            "answers_given": {}, "results": {}, "start_ts": int(time.time()),
        }
        skey = mgr._session_key("qz_race")
        await self.db.ext.set_system_config(skey, json.dumps(session, ensure_ascii=False))
        r = await asyncio.gather(mgr.answer(p, 1, "B"), mgr.answer(p, 1, "B"))
        self.assertEqual(sum(1 for ok, _ in r if ok), 1, "同一题并发作答只能成功一次")
        fresh = await self._fresh("qz_race")
        self.assertEqual(fresh.experience, q["exp"], "同一题奖励不得重复发放")
        self.assertEqual(p.experience, fresh.experience)


if __name__ == "__main__":
    unittest.main(verbosity=2)
