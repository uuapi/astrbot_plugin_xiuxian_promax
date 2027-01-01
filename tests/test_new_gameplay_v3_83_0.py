# tests/test_new_gameplay_v3_83_0.py
"""v3.83.0 玩法深化与修正（第二十一批）：镇妖塔/除妖/心魔挑战/顿悟单事务与快照同步"""
import json
import os
import random
import sys
import tempfile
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
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
CombatStats = _imp("managers.combat_manager").CombatStats
TowerManager = _imp("managers.tower_manager").TowerManager
HuntManager = _imp("managers.hunt_manager").HuntManager
XinmoManager = _imp("managers.xinmo_manager").XinmoManager
EnlightenManager = _imp("managers.enlighten_manager").EnlightenManager


class NewGameplayV3830Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3830.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.tower = TowerManager(self.db, self.cm, self.ring)
        self.hunt = HuntManager(self.db, self.cm, self.ring)
        self.xinmo = XinmoManager(self.db)
        self.enlighten = EnlightenManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, level=1, gold=0, exp=0, items=None):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.atk = 100
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 镇妖塔挑战：层数/奖励/里程碑/全服记录单事务，失败回滚并同步 =====

    async def test_tower_challenge_transactional_rollback_and_sync(self):
        p = await self._mk_player("tw_tx", level=1, gold=0, exp=100000)
        await self.db.ext.set_system_config("tower_best_tw_tx", "2")
        win = lambda self_, a, b: {"winner": "tw_tx", "rounds": 2}  # noqa: E731
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", win), \
                patch.object(self.db, "add_player_gold", new=AsyncMock(side_effect=RuntimeError("gold boom"))):
            ok, msg, rec = await self.tower.challenge(p)
        self.assertFalse(ok)
        self.assertIn("失败", msg)
        self.assertFalse(rec)
        self.assertEqual(await self.tower.get_best("tw_tx"), 2, "发奖失败不得推进层数")
        self.assertEqual(await self.db.ext.syscfg_get_number(self.tower._challenge_key("tw_tx")), 0,
                         "发奖失败不得吞挑战次数")
        fresh = await self._fresh("tw_tx")
        self.assertEqual(fresh.experience, 100000)
        self.assertEqual(fresh.get_storage_ring_items(), {})
        self.assertIsNone(await self.db.ext.get_system_config("tower_record"))

        p.gold = 0
        p.experience = 0
        p.set_storage_ring_items({})
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", win):
            ok, msg, rec = await self.tower.challenge(p)
        self.assertTrue(ok, msg)
        self.assertTrue(rec)
        self.assertIn("第 3 层通关", msg)
        self.assertEqual(await self.tower.get_best("tw_tx"), 3)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.tower._challenge_key("tw_tx")), 1)
        fresh = await self._fresh("tw_tx")
        self.assertGreater(fresh.experience, 100000)
        self.assertEqual(p.experience, fresh.experience, "通关后应同步调用方修为")
        self.assertEqual(p.gold, fresh.gold, "通关后应同步调用方灵石")
        self.assertEqual(fresh.get_storage_ring_items(), {"引雷符": 1})
        self.assertEqual(p.get_storage_ring_items(), {"引雷符": 1}, "里程碑奖励应同步调用方储物戒")
        self.assertEqual(await self.db.ext.get_system_config("tower_record"), "3")

        lose = lambda self_, a, b: {"winner": "boss", "rounds": 1}  # noqa: E731
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", lose):
            ok, msg, rec = await self.tower.challenge(p)
        self.assertTrue(ok, msg)
        self.assertIn("挑战失败", msg)
        self.assertEqual(await self.tower.get_best("tw_tx"), 3, "战败不得推进层数")
        self.assertEqual(await self.db.ext.syscfg_get_number(self.tower._challenge_key("tw_tx")), 2)
        fresh2 = await self._fresh("tw_tx")
        self.assertEqual(fresh2.hp, 333)
        self.assertEqual(p.hp, 333, "战败后应同步调用方气血")
        self.assertGreater(fresh2.experience, fresh.experience)

    async def test_tower_sweep_transactional_rollback_and_sync(self):
        p = await self._mk_player("tw_sw", level=1, gold=0, exp=1000)
        await self.db.ext.set_system_config("tower_best_tw_sw", "1")
        with patch.object(self.db, "add_player_gold", new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await self.tower.sweep(p)
        self.assertFalse(ok)
        self.assertEqual((await self._fresh("tw_sw")).experience, 1000, "扫荡失败不得发修为")
        self.assertEqual((await self._fresh("tw_sw")).gold, 0)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.tower._sweep_key("tw_sw")), 0,
                         "扫荡失败不得吞次数")

        p.gold = 0
        p.experience = 0
        ok, msg = await self.tower.sweep(p)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("tw_sw")
        self.assertGreater(fresh.experience, 1000)
        self.assertGreater(fresh.gold, 0)
        self.assertEqual(p.experience, fresh.experience, "扫荡后应同步调用方修为")
        self.assertEqual(p.gold, fresh.gold, "扫荡后应同步调用方灵石")
        self.assertEqual(await self.db.ext.syscfg_get_number(self.tower._sweep_key("tw_sw")), 1)

    # ===== 2. 除妖：次数/奖励/累计/掉落/图鉴单事务，失败回滚并同步 =====

    async def test_hunt_win_transactional_rollback_and_sync(self):
        p = await self._mk_player("hn_tx", level=1, gold=0, exp=100000)
        win = lambda self_, a, b: {"winner": "hn_tx", "rounds": 2}  # noqa: E731
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", win), \
                patch.object(self.db, "add_player_gold", new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg, won = await self.hunt.hunt(p)
        self.assertFalse(ok)
        self.assertFalse(won)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.hunt._cnt_key("hn_tx")), 0,
                         "发奖失败不得吞除妖次数")
        self.assertEqual(await self.db.ext.syscfg_get_number(self.hunt._total_key("hn_tx")), 0)
        self.assertEqual((await self._fresh("hn_tx")).experience, 100000)
        self.assertIsNone(await self.db.ext.get_system_config(self.hunt._bestiary_key("hn_tx")))
        self.assertEqual((await self._fresh("hn_tx")).get_storage_ring_items(), {})

        p.gold = 0
        p.experience = 0
        p.set_storage_ring_items({})
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", win), \
                patch.object(random, "choice", side_effect=["残暴的", "野猪妖"]), \
                patch.object(random, "uniform", return_value=1.0), \
                patch.object(random, "random", return_value=0.0):
            ok, msg, won = await self.hunt.hunt(p)
        self.assertTrue(ok, msg)
        self.assertTrue(won)
        self.assertIn("斩杀", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.hunt._cnt_key("hn_tx")), 1)
        self.assertEqual(await self.hunt.get_total("hn_tx"), 1)
        fresh = await self._fresh("hn_tx")
        self.assertGreater(fresh.experience, 100000)
        self.assertGreater(fresh.gold, 0)
        self.assertEqual(p.experience, fresh.experience, "除妖后应同步调用方修为")
        self.assertEqual(p.gold, fresh.gold, "除妖后应同步调用方灵石")
        self.assertEqual(fresh.get_storage_ring_items(), {"引雷符": 1})
        self.assertEqual(p.get_storage_ring_items(), {"引雷符": 1}, "掉落应同步调用方储物戒")
        seen = json.loads(await self.db.ext.get_system_config(self.hunt._bestiary_key("hn_tx")))
        self.assertEqual(seen, ["野猪妖"])
        self.assertIn("图鉴收录新物种：【野猪妖】", msg)

    async def test_hunt_loss_transactional_rollback_and_sync(self):
        p = await self._mk_player("hn_lose", level=1, gold=0, exp=100000)
        lose = lambda self_, a, b: {"winner": "hunt", "rounds": 2}  # noqa: E731
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", lose), \
                patch.object(random, "choice", side_effect=["残暴的", "野猪妖"]), \
                patch.object(random, "uniform", return_value=1.0), \
                patch.object(self.db, "add_player_exp", new=AsyncMock(side_effect=RuntimeError("exp boom"))):
            ok, msg, won = await self.hunt.hunt(p)
        self.assertFalse(ok)
        self.assertFalse(won)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.hunt._cnt_key("hn_lose")), 0,
                         "战败落盘失败不得吞次数")
        fresh = await self._fresh("hn_lose")
        self.assertEqual(fresh.hp, 1000, "战败落盘失败不得扣气血")
        self.assertEqual(fresh.experience, 100000)
        self.assertIsNone(await self.db.ext.get_system_config(self.hunt._bestiary_key("hn_lose")))

        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", lose), \
                patch.object(random, "choice", side_effect=["残暴的", "野猪妖"]), \
                patch.object(random, "uniform", return_value=1.0):
            ok, msg, won = await self.hunt.hunt(p)
        self.assertTrue(ok, msg)
        self.assertFalse(won)
        self.assertIn("击退", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.hunt._cnt_key("hn_lose")), 1)
        fresh = await self._fresh("hn_lose")
        self.assertEqual(fresh.hp, 333)
        self.assertEqual(p.hp, 333, "战败后应同步调用方气血")
        self.assertGreater(fresh.experience, 100000)
        self.assertEqual(p.experience, fresh.experience, "战败保底修为应同步调用方")
        seen = json.loads(await self.db.ext.get_system_config(self.hunt._bestiary_key("hn_lose")))
        self.assertEqual(seen, ["野猪妖"])

    # ===== 3. 顿悟：每日名额与道心单事务，失败不吞机会 =====

    async def test_enlighten_roll_transactional_rollback_and_limit(self):
        p = await self._mk_player("en_tx", level=1, gold=0, exp=0)
        daily_key = self.enlighten._daily_key("en_tx")
        daoxin_key = self.enlighten._daoxin_key("en_tx")
        with patch.object(random, "random", return_value=0.0), \
                patch.object(random, "choices", return_value=[2.0]), \
                patch.object(self.db.ext, "set_system_config", new=AsyncMock(side_effect=RuntimeError("boom"))):
            mult, note = await self.enlighten.roll_enlighten(p)
        self.assertEqual(mult, 1.0)
        self.assertEqual(note, "")
        self.assertEqual(await self.db.ext.syscfg_get_number(daily_key), 0, "落盘失败不得吞顿悟机会")
        self.assertEqual(await self.db.ext.syscfg_get_number(daoxin_key), 0)

        with patch.object(random, "random", return_value=0.0), \
                patch.object(random, "choices", return_value=[2.0]):
            mult, note = await self.enlighten.roll_enlighten(p)
        self.assertEqual(mult, 2.0)
        self.assertIn("顿悟", note)
        self.assertEqual(await self.db.ext.syscfg_get_number(daily_key), 1)
        self.assertEqual(await self.db.ext.syscfg_get_number(daoxin_key), 1)
        with patch.object(random, "random", return_value=0.0):
            mult2, note2 = await self.enlighten.roll_enlighten(p)
        self.assertEqual(mult2, 1.0)
        self.assertEqual(note2, "")
        self.assertEqual(await self.db.ext.syscfg_get_number(daoxin_key), 1, "每日仅可顿悟一次")

    # ===== 4. 心魔挑战：次数/奖惩/胜场单事务，失败回滚并同步 =====

    def _strong_stats(self, uid="xm_win"):
        return CombatStats(
            user_id=uid, name="道友甲", hp=999999, max_hp=999999, mp=100, max_mp=100,
            atk=999999, defense=50, crit_rate=0, exp=10000, effects={}, element="水",
        )

    def _weak_stats(self, uid="xm_lose"):
        return CombatStats(
            user_id=uid, name="道友乙", hp=5, max_hp=5, mp=100, max_mp=100,
            atk=1, defense=0, crit_rate=0, exp=10000, effects={}, element="水",
        )

    async def test_xinmo_win_transactional_rollback_and_sync(self):
        p = await self._mk_player("xm_win", level=5, gold=0, exp=10000)
        stats = self._strong_stats("xm_win")
        win = lambda a, b: {  # noqa: E731
            "winner": "xm_win", "rounds": 2, "combat_log": ["道友甲 斩落心魔"], "reward": 1800,
        }
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", win), \
                patch.object(self.db, "add_player_exp", new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await self.xinmo.challenge(p, stats)
        self.assertFalse(ok)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.xinmo._cnt_key("xm_win")), 0,
                         "落盘失败不得吞心魔次数")
        self.assertEqual(await self.db.ext.syscfg_get_number("xinmo_wins_xm_win"), 0)
        self.assertEqual((await self._fresh("xm_win")).experience, 10000)

        p.experience = 0
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", win):
            ok, msg = await self.xinmo.challenge(p, stats)
        self.assertTrue(ok, msg)
        self.assertIn("心魔被斩落", msg)
        fresh = await self._fresh("xm_win")
        self.assertEqual(fresh.experience, 11800)
        self.assertEqual(p.experience, 11800, "心魔胜利后应同步调用方修为")
        self.assertEqual(await self.db.ext.syscfg_get_number("xinmo_wins_xm_win"), 1)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.xinmo._cnt_key("xm_win")), 1)
        ok2, msg2 = await self.xinmo.challenge(p, stats)
        self.assertFalse(ok2)
        self.assertIn("每日 1 次", msg2)

    async def test_xinmo_loss_transactional_rollback_and_sync(self):
        p = await self._mk_player("xm_lose", level=5, gold=0, exp=10000)
        stats = self._weak_stats("xm_lose")
        lose = lambda a, b: {  # noqa: E731
            "winner": "inner_demon", "rounds": 1, "combat_log": ["心魔反噬"],
        }
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", lose), \
                patch.object(self.db, "add_player_exp", new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await self.xinmo.challenge(p, stats)
        self.assertFalse(ok)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.xinmo._cnt_key("xm_lose")), 0,
                         "战败落盘失败不得吞次数")
        self.assertEqual((await self._fresh("xm_lose")).experience, 10000)

        p.experience = 0
        with patch(f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss", lose):
            ok, msg = await self.xinmo.challenge(p, stats)
        self.assertTrue(ok, msg)
        self.assertIn("不敌心魔", msg)
        fresh = await self._fresh("xm_lose")
        self.assertEqual(fresh.experience, 9800)
        self.assertEqual(p.experience, 9800, "心魔战败后应同步调用方修为")
        self.assertEqual(await self.db.ext.syscfg_get_number(self.xinmo._cnt_key("xm_lose")), 1)
        ok2, msg2 = await self.xinmo.challenge(p, stats)
        self.assertFalse(ok2)
        self.assertIn("每日 1 次", msg2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
