# tests/test_new_gameplay_v3_75_0.py
"""v3.75.0 玩法深化与修正（第十三批）：登仙台/灵根品阶/轮回宝阁/仙缘商店/轮回天赋事务与快照同步"""
import json
import os
import sys
import tempfile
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
AscensionProjectManager = _imp("managers.ascension_project_manager").AscensionProjectManager
RootGradeManager = _imp("managers.root_grade_manager").RootGradeManager
SamsaraManager = _imp("managers.samsara_manager").SamsaraManager
ReincarnationManager = _imp("managers.reincarnation_manager").ReincarnationManager


class _FakeEvent:
    def plain_result(self, text):
        return text


class NewGameplayV3750Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3750.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.ascension = AscensionProjectManager(self.db)
        self.root = RootGradeManager(self.db)
        self.samsara = SamsaraManager(self.db)
        self.reinc = ReincarnationManager(self.db, None, None)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, hp=1000, level=5, fate=0, reinc=0):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp, fate_points=fate, reincarnation_count=reinc,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 登仙台：单事务扣款/累加/进阶发奖，过期快照不误拒且同步调用方 =====

    async def test_ascension_donate_transactional_and_sync(self):
        await self._mk_player("asc1", gold=200000, exp=0)
        stale = await self._fresh("asc1")
        stale.gold = 0
        stale.experience = 0
        ok, msg = await self.ascension.donate(stale, 150000)
        self.assertTrue(ok, msg)
        self.assertEqual(await self.db.ext.syscfg_get_number("ascension_stage"), 2)
        self.assertEqual(await self.db.ext.syscfg_get_number("ascension_funds"), 150000)
        fresh = await self._fresh("asc1")
        expected_gold = 200000 - 150000 + 300 + 800
        expected_exp = 500 + 1500
        self.assertEqual(fresh.gold, expected_gold)
        self.assertEqual(fresh.experience, expected_exp)
        self.assertEqual(stale.gold, expected_gold, "登仙台捐献/阶段奖励后应同步调用方灵石")
        self.assertEqual(stale.experience, expected_exp, "登仙台捐献后应同步调用方修为")

        await self._mk_player("asc2", gold=100)
        stale2 = await self._fresh("asc2")
        stale2.gold = 999999
        ok2, msg2 = await self.ascension.donate(stale2, 1000)
        self.assertFalse(ok2)
        self.assertIn("100", msg2)
        self.assertEqual((await self._fresh("asc2")).gold, 100, "余额不足不得扣款")

    # ===== 2. 灵根品阶：过期低余额不误拒，事务内判定并同步最新灵石/永久加成 =====

    async def test_root_grade_upgrade_syncs_caller(self):
        await self._mk_player("rg1", gold=60000)
        stale = await self._fresh("rg1")
        stale.gold = 0
        with patch(f"{PKG}.managers.root_grade_manager.random.random", return_value=0.0):
            ok, msg = await self.root.upgrade(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("rg1")
        self.assertEqual(fresh.gold, 10000)
        self.assertEqual(stale.gold, 10000, "洗髓成功后应同步调用方最新余额")
        self.assertEqual(json.loads(fresh.permanent_bonus).get("root_grade"), 1)
        self.assertEqual(json.loads(stale.permanent_bonus).get("root_grade"), 1)

        await self.db.update_player_fields("rg1", gold=100000)
        stale.gold = 0
        with patch(f"{PKG}.managers.root_grade_manager.random.random", return_value=0.99):
            ok2, msg2 = await self.root.upgrade(stale)
        self.assertFalse(ok2)
        self.assertIn("洗髓失败", msg2)
        fresh2 = await self._fresh("rg1")
        self.assertEqual(fresh2.gold, 0)
        self.assertEqual(stale.gold, 0, "洗髓失败扣款后也应同步调用方余额")
        self.assertEqual(json.loads((await self._fresh("rg1")).permanent_bonus).get("root_grade"), 1)

        await self.db.update_player_fields("rg1", gold=100)
        stale.gold = 999999
        ok3, msg3 = await self.root.upgrade(stale)
        self.assertFalse(ok3)
        self.assertIn("洗髓费用不足", msg3)
        self.assertEqual((await self._fresh("rg1")).gold, 100, "余额不足不得扣款")

    # ===== 3. 轮回宝阁：按 DB 最新周目校验，兑换后同步调用方灵石/修为 =====

    async def test_samsara_buy_syncs_caller_and_uses_fresh_reincarnation(self):
        await self._mk_player("sa1", gold=0, exp=0, reinc=1)
        await self.db.ext.set_system_config("samsara_jade_sa1", "100")
        stale = await self._fresh("sa1")
        stale.reincarnation_count = 0  # 过期低周目快照
        stale.experience = 0
        out = [m async for m in self.samsara.handle_buy(stale, _FakeEvent(), "1")]
        self.assertIn("兑换成功", out[0])
        fresh = await self._fresh("sa1")
        self.assertEqual(fresh.experience, 100000)
        self.assertEqual(stale.experience, 100000, "轮回兑换后应同步调用方修为")
        self.assertEqual(await self.samsara.get_jade("sa1"), 0)

        await self.db.ext.set_system_config("samsara_jade_sa1", "100")
        await self.db.update_player_fields("sa1", gold=0)
        stale.gold = 0
        out2 = [m async for m in self.samsara.handle_buy(stale, _FakeEvent(), "2")]
        self.assertIn("兑换成功", out2[0])
        fresh2 = await self._fresh("sa1")
        self.assertEqual(fresh2.gold, 50000)
        self.assertEqual(stale.gold, 50000, "轮回兑换灵石后应同步调用方灵石")

        await self._mk_player("sa2", reinc=0)
        await self.db.ext.set_system_config("samsara_jade_sa2", "100")
        stale2 = await self._fresh("sa2")
        stale2.reincarnation_count = 3  # 过期高周目快照
        out3 = [m async for m in self.samsara.handle_buy(stale2, _FakeEvent(), "1")]
        self.assertIn("尚未经历轮回", out3[0])
        self.assertEqual(await self.samsara.get_jade("sa2"), 100, "非轮回修士不得扣玉")

    # ===== 4. 仙缘商店：各商品分支同步调用方灵石/仙缘点/永久加成 =====

    async def test_fate_shop_syncs_caller_for_all_items(self):
        await self._mk_player("fs1", gold=0, fate=100)
        stale = await self._fresh("fs1")
        stale.gold = 0
        stale.fate_points = 0
        ok, msg = await self.reinc.buy_fate_shop_item(stale, 2)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("fs1")
        self.assertEqual(fresh.fate_points, 50)
        self.assertEqual(fresh.gold, 10000)
        self.assertEqual(stale.fate_points, 50, "兑换后应同步调用方仙缘点")
        self.assertEqual(stale.gold, 10000, "兑换初始灵石后应同步调用方灵石")

        await self.db.update_player_fields("fs1", fate_points=150)
        stale.fate_points = 150
        ok2, msg2 = await self.reinc.buy_fate_shop_item(stale, 1)
        self.assertTrue(ok2, msg2)
        self.assertAlmostEqual(
            json.loads(stale.permanent_bonus).get("global_cultivation_multiplier", 0), 0.1
        )
        self.assertEqual(stale.fate_points, 50)

        await self._mk_player("fs2", fate=50)
        stale2 = await self._fresh("fs2")
        stale2.fate_points = 999
        ok3, msg3 = await self.reinc.buy_bt_charge(stale2)
        self.assertFalse(ok3)
        self.assertIn("50", msg3, "余额不足提示应显示 DB 最新仙缘点")
        self.assertNotIn("999", msg3)

    # ===== 5. 轮回天赋：按事务内最新周目/仙缘点/天赋等级校验并同步调用方 =====

    async def test_upgrade_talent_uses_fresh_state_and_syncs(self):
        await self._mk_player("tl1", fate=100, reinc=2)
        stale = await self._fresh("tl1")
        base_damage = stale.physical_damage
        stale.reincarnation_count = 0
        stale.fate_points = 0
        stale.permanent_bonus = "{}"
        ok, msg = await self.reinc.upgrade_talent(stale, "破煞")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("tl1")
        self.assertEqual(fresh.fate_points, 80)
        self.assertEqual(fresh.physical_damage, base_damage + 25)
        self.assertEqual(stale.fate_points, 80, "参悟天赋后应同步调用方仙缘点")
        self.assertEqual(stale.physical_damage, base_damage + 25, "参悟天赋后应同步调用方属性")
        self.assertEqual(json.loads(stale.permanent_bonus).get("talents", {}).get("破煞"), 1)

        await self._mk_player("tl2", fate=1000, reinc=0)
        stale2 = await self._fresh("tl2")
        stale2.reincarnation_count = 2
        ok2, msg2 = await self.reinc.upgrade_talent(stale2, "破煞")
        self.assertFalse(ok2)
        self.assertIn("飞升", msg2)
        self.assertEqual((await self._fresh("tl2")).fate_points, 1000, "未转生不得扣仙缘点")


if __name__ == "__main__":
    unittest.main()
