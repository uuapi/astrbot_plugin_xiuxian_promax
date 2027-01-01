# tests/test_new_gameplay_v3_86_0.py
"""v3.86.0 玩法深化与修正（第二十四批）：宗门创建/群灵园收取/丹药图鉴事务与快照同步"""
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
ConfigManager = _imp("config_manager").ConfigManager
SectManager = _imp("managers.sect_manager").SectManager
GroupGardenManager = _imp("managers.group_garden_manager").GroupGardenManager
PillCodexManager = _imp("managers.pill_codex_manager").PillCodexManager


class NewGameplayV3860Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3860.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.sect = SectManager(self.db, None)
        self.garden = GroupGardenManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, level=0, gold=0, exp=0, sect_id=0):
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
            sect_id=sect_id, permanent_bonus="{}",
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 宗门创建：事务内重读境界/余额，不再被过期预检误拒/放行 =====

    async def test_sect_create_rechecks_fresh_level_inside_tx(self):
        await self._mk_player("sect_lv", level=3, gold=20000)
        orig_begin = self.db.begin_immediate

        async def downgrade_then_begin(*args, **kwargs):
            await self.db.update_player_fields("sect_lv", level_index=1)
            return await orig_begin(*args, **kwargs)

        with patch.object(self.db, "begin_immediate", side_effect=downgrade_then_begin):
            ok, msg = await self.sect.create_sect("sect_lv", "降境宗")
        self.assertFalse(ok)
        self.assertIn("境界", msg)
        fresh = await self._fresh("sect_lv")
        self.assertEqual(fresh.gold, 20000, "境界不足不得扣创建灵石")
        self.assertEqual(fresh.sect_id, 0)
        self.assertIsNone(await self.db.ext.get_sect_by_name("降境宗"))

    async def test_sect_create_ignores_stale_low_gold_precheck(self):
        await self._mk_player("sect_gold", level=3, gold=0)
        orig_begin = self.db.begin_immediate

        async def fund_then_begin(*args, **kwargs):
            await self.db.update_player_fields("sect_gold", gold=20000)
            return await orig_begin(*args, **kwargs)

        with patch.object(self.db, "begin_immediate", side_effect=fund_then_begin):
            ok, msg = await self.sect.create_sect("sect_gold", "后补宗")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("sect_gold")
        self.assertEqual(fresh.gold, 10000)
        self.assertIsNotNone(fresh.sect_id)
        self.assertIsNotNone(await self.db.ext.get_sect_by_name("后补宗"))

    # ===== 2. 群灵园：收取后同步调用方灵石，发奖失败整体回滚 =====

    async def test_group_garden_harvest_syncs_caller_gold(self):
        await self._mk_player("gg1", gold=100)
        await self._mk_player("gg2", gold=0)
        ready = {
            "crop": "青凝草", "planted_at": int(time.time()) - 100,
            "planted_by": "gg1", "planted_name": "gg1",
            "contributors": {"gg1": 1, "gg2": 1}, "ready": True,
        }
        await self.db.ext.set_system_config(
            "garden_g86", json.dumps(ready, ensure_ascii=False)
        )
        stale = await self._fresh("gg1")
        stale.gold = 0
        ok, msg = await self.garden.harvest("g86", stale)
        self.assertTrue(ok, msg)
        self.assertIn("丰收", msg)
        fresh1 = await self._fresh("gg1")
        fresh2 = await self._fresh("gg2")
        self.assertEqual(fresh1.gold, 4100)
        self.assertEqual(fresh2.gold, 4000)
        self.assertEqual(stale.gold, 4100, "收取灵园后应同步调用方灵石")
        self.assertIsNone(await self.garden.get_garden("g86"))

    async def test_group_garden_harvest_rolls_back_on_reward_failure(self):
        p1 = await self._mk_player("gg_rb1", gold=0)
        await self._mk_player("gg_rb2", gold=0)
        ready = {
            "crop": "青凝草", "planted_at": int(time.time()) - 100,
            "planted_by": "gg_rb1", "planted_name": "gg_rb1",
            "contributors": {"gg_rb1": 1, "gg_rb2": 1}, "ready": True,
        }
        await self.db.ext.set_system_config(
            "garden_g86rb", json.dumps(ready, ensure_ascii=False)
        )
        with patch.object(self.db, "add_player_gold",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            ok, msg = await self.garden.harvest("g86rb", p1)
        self.assertFalse(ok)
        self.assertIn("失败", msg)
        garden = await self.garden.get_garden("g86rb")
        self.assertTrue(garden and garden.get("ready"), "发奖失败不得清空灵园")
        self.assertEqual((await self._fresh("gg_rb1")).gold, 0)
        self.assertEqual((await self._fresh("gg_rb2")).gold, 0)

    # ===== 3. 丹药图鉴：收录并发不丢档，档位奖励认领与发奖同事务并同步 =====

    async def test_pill_codex_record_concurrent_preserves_all(self):
        p = await self._mk_player("pc_race")
        codex = PillCodexManager(self.db, {}, self.cm)
        await asyncio.gather(
            codex.record(p, "测试丹甲"),
            codex.record(p, "测试丹乙"),
        )
        raw = await self.db.ext.get_system_config("pillcodex_pc_race")
        taken = json.loads(raw)
        self.assertEqual(set(taken), {"测试丹甲", "测试丹乙"},
                         "并发收录不得互相覆盖丢失")

    async def test_pill_codex_tier_rewards_atomic_and_sync(self):
        codex = PillCodexManager(
            self.db,
            {"PILL_CODEX": {"TIER_REWARDS": [[50, 500, 1000], [100, 2000, 3000]]}},
            self.cm,
        )
        codex._catalog_override = ["丹A", "丹B", "丹C", "丹D"]
        await self._mk_player("pc_tier", gold=100, exp=200)
        p = await self._fresh("pc_tier")
        for name in ("丹A", "丹B", "丹C", "丹D"):
            self.assertTrue(await codex.record(p, name))
        stale = await self._fresh("pc_tier")
        stale.gold = 0
        stale.experience = 0
        text = await codex.view(stale)
        self.assertIn("50% 档达成", text)
        self.assertIn("100% 档达成", text)
        fresh = await self._fresh("pc_tier")
        self.assertEqual(fresh.gold, 2600)
        self.assertEqual(fresh.experience, 4200)
        self.assertEqual(stale.gold, 2600, "档位奖励发放后应同步调用方灵石")
        self.assertEqual(stale.experience, 4200, "档位奖励发放后应同步调用方修为")
        self.assertEqual(await self.db.ext.get_system_config("pillcodex_claim_pc_tier_50"), "1")
        self.assertEqual(await self.db.ext.get_system_config("pillcodex_claim_pc_tier_100"), "1")
        text2 = await codex.view(stale)
        self.assertNotIn("档达成", text2)
        fresh2 = await self._fresh("pc_tier")
        self.assertEqual(fresh2.gold, 2600, "档位奖励不得重复发放")
        self.assertEqual(fresh2.experience, 4200)

    async def test_pill_codex_tier_reward_rolls_back_on_exp_failure(self):
        codex = PillCodexManager(
            self.db,
            {"PILL_CODEX": {"TIER_REWARDS": [[50, 500, 1000]]}},
            self.cm,
        )
        codex._catalog_override = ["丹A", "丹B", "丹C", "丹D"]
        await self._mk_player("pc_rb", gold=100, exp=200)
        p = await self._fresh("pc_rb")
        await codex.record(p, "丹A")
        await codex.record(p, "丹B")
        with patch.object(self.db, "add_player_exp",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            text = await codex.view(p)
        self.assertNotIn("档达成", text)
        self.assertIsNone(await self.db.ext.get_system_config("pillcodex_claim_pc_rb_50"),
                          "发奖失败不得占用领取标记")
        fresh = await self._fresh("pc_rb")
        self.assertEqual(fresh.gold, 100, "修为发放失败时灵石奖励也必须回滚")
        self.assertEqual(fresh.experience, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
