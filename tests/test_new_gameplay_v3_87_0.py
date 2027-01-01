# tests/test_new_gameplay_v3_87_0.py
"""v3.87.0 玩法深化与修正（第二十五批）：宗门秘境讨伐次数与斩杀结算原子化"""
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
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
SectRaidManager = _imp("managers.sect_raid_manager").SectRaidManager


class NewGameplayV3870Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3870.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.mgr = SectRaidManager(self.db, None, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=30, sect_id=0):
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

    async def _setup_boss(self, sect_id, max_hp=10000, name="测试妖王"):
        state = {
            "name": name,
            "max_hp": max_hp,
            "end_ts": int(time.time()) + 3600,
        }
        await self.db.ext.set_system_config(
            self.mgr._active_key(sect_id), json.dumps(state, ensure_ascii=False)
        )
        await self.db.ext.set_system_config(self.mgr._hp_key(sect_id), str(max_hp))
        return state

    # ===== 1. 讨伐失败/状态变更/过期不吞每日次数 =====

    async def test_sect_raid_failed_combat_does_not_consume_slot(self):
        await self._mk_player("sr_fail")
        await self._setup_boss(4, max_hp=5000)
        player = await self._fresh("sr_fail")
        with patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            side_effect=RuntimeError("combat boom"),
        ):
            with self.assertRaises(RuntimeError):
                await self.mgr.challenge(player, 4)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.mgr._cnt_key("sr_fail")), 0,
                         "战斗异常不得扣除每日讨伐次数")
        self.assertEqual(await self.db.ext.syscfg_get_number(self.mgr._hp_key(4)), 5000)

    async def test_sect_raid_state_change_does_not_consume_slot(self):
        await self._mk_player("sr_state")
        state = await self._setup_boss(4, max_hp=5000)
        player = await self._fresh("sr_state")
        orig_begin = self.db.begin_immediate

        async def change_then_begin(*args, **kwargs):
            changed = dict(state)
            changed["name"] = "已被替换的妖王"
            await self.db.ext.set_system_config(
                self.mgr._active_key(4), json.dumps(changed, ensure_ascii=False)
            )
            return await orig_begin(*args, **kwargs)

        with patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            lambda self, a, b: {"damage_to_boss": 100},
        ), patch.object(self.db, "begin_immediate", side_effect=change_then_begin):
            ok, msg, killed = await self.mgr.challenge(player, 4)
        self.assertFalse(ok)
        self.assertFalse(killed)
        self.assertIn("状态已变更", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.mgr._cnt_key("sr_state")), 0,
                         "状态变更回滚不得吞掉讨伐次数")
        self.assertEqual(await self.db.ext.syscfg_get_number(self.mgr._hp_key(4)), 5000)

    async def test_sect_raid_expired_in_tx_does_not_consume_slot(self):
        await self._mk_player("sr_exp")
        state = await self._setup_boss(4, max_hp=5000)
        player = await self._fresh("sr_exp")
        orig_begin = self.db.begin_immediate

        async def expire_then_begin(*args, **kwargs):
            expired = dict(state)
            expired["end_ts"] = int(time.time()) - 10
            await self.db.ext.set_system_config(
                self.mgr._active_key(4), json.dumps(expired, ensure_ascii=False)
            )
            return await orig_begin(*args, **kwargs)

        with patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            lambda self, a, b: {"damage_to_boss": 100},
        ), patch.object(self.db, "begin_immediate", side_effect=expire_then_begin):
            ok, msg, killed = await self.mgr.challenge(player, 4)
        self.assertFalse(ok)
        self.assertFalse(killed)
        self.assertIn("遁走", msg)
        self.assertEqual(await self.db.ext.syscfg_get_number(self.mgr._cnt_key("sr_exp")), 0,
                         "妖王过期回滚不得吞掉讨伐次数")
        self.assertIsNone(await self.mgr.get_active(4))
        self.assertIsNone(await self.db.ext.get_system_config(self.mgr._hp_key(4)))

    # ===== 2. 并发讨伐：每日次数上限严格生效，伤害与次数一致 =====

    async def test_sect_raid_concurrent_challenges_respect_daily_limit(self):
        await self._mk_player("sr_race")
        await self._setup_boss(5, max_hp=10000)
        player = await self._fresh("sr_race")
        with patch(
            f"{PKG}.managers.combat_manager.CombatManager.player_vs_boss",
            lambda self, a, b: {"damage_to_boss": 10},
        ):
            results = await asyncio.gather(*[
                self.mgr.challenge(player, 5) for _ in range(5)
            ])
        ok_results = [r for r in results if r[0]]
        self.assertEqual(len(ok_results), SectRaidManager.DAILY_HUNTS,
                         "并发讨伐最多只能成功每日次数上限")
        self.assertEqual(
            await self.db.ext.syscfg_get_number(self.mgr._cnt_key("sr_race")),
            SectRaidManager.DAILY_HUNTS,
        )
        self.assertEqual(
            await self.db.ext.syscfg_get_number(self.mgr._hp_key(5)),
            10000 - 10 * SectRaidManager.DAILY_HUNTS,
            "成功次数与扣血量必须一致",
        )
        self.assertEqual(
            await self.db.ext.syscfg_get_number(self.mgr._dmg_prefix(5) + "sr_race"),
            10 * SectRaidManager.DAILY_HUNTS,
            "个人累计伤害必须与成功次数一致",
        )
        failed_msgs = [r[1] for r in results if not r[0]]
        self.assertTrue(all("次数已用尽" in m for m in failed_msgs), failed_msgs)

    # ===== 3. 斩杀结算：Top3 洗练石与全宗奖励同事务，失败回滚/异常不阻断 =====

    async def test_sect_raid_settle_awards_top3_stones_and_rewards(self):
        for uid in ("ra1", "ra2", "ra3", "ra4"):
            await self._mk_player(uid, sect_id=7)
        state = await self._setup_boss(7, max_hp=600)
        for uid, dmg in (("ra1", 600), ("ra2", 300), ("ra3", 100)):
            await self.db.ext.set_system_config(self.mgr._dmg_prefix(7) + uid, str(dmg))
        msg = await self.mgr._settle(7, state, "ra1")
        self.assertIn("🥇", msg)
        self.assertIn("洗练石x2", msg)
        self.assertIn("洗练石x1", msg)
        self.assertIn("全宗每位修士", msg)
        fresh = {uid: await self._fresh(uid) for uid in ("ra1", "ra2", "ra3", "ra4")}
        self.assertEqual(fresh["ra1"].gold, 8000)
        self.assertEqual(fresh["ra1"].experience, 8000)
        self.assertEqual(json.loads(fresh["ra1"].storage_ring_items).get("洗练石"), 2)
        self.assertEqual(fresh["ra2"].gold, 6000)
        self.assertEqual(json.loads(fresh["ra2"].storage_ring_items).get("洗练石"), 1)
        self.assertEqual(fresh["ra3"].gold, 5000)
        self.assertEqual(json.loads(fresh["ra3"].storage_ring_items).get("洗练石"), 1)
        self.assertEqual(fresh["ra4"].gold, 3000)
        self.assertEqual(fresh["ra4"].experience, 8000)
        self.assertEqual(json.loads(fresh["ra4"].storage_ring_items).get("洗练石", 0), 0)
        self.assertIsNone(await self.mgr.get_active(7))
        self.assertIsNone(await self.db.ext.get_system_config(self.mgr._hp_key(7)))
        self.assertEqual(await self.db.ext.syscfg_get_number(self.mgr._dmg_prefix(7) + "ra1"), 0)
        self.assertEqual(await self.mgr._settle(7, state, "ra1"), "", "重复结算应被拒绝")
        again = await self._fresh("ra1")
        self.assertEqual(again.gold, 8000, "重复结算不得重复发奖")
        self.assertEqual(json.loads(again.storage_ring_items).get("洗练石"), 2,
                         "重复结算不得重复发洗练石")

    async def test_sect_raid_settle_rolls_back_all_on_failure(self):
        for uid in ("rb1", "rb2"):
            await self._mk_player(uid, sect_id=8)
        state = await self._setup_boss(8, max_hp=500)
        await self.db.ext.set_system_config(self.mgr._dmg_prefix(8) + "rb1", "500")
        await self.db.ext.set_system_config(self.mgr._dmg_prefix(8) + "rb2", "200")
        with patch.object(self.db, "get_player_by_id",
                          new=AsyncMock(side_effect=RuntimeError("db boom"))):
            with self.assertRaises(RuntimeError):
                await self.mgr._settle(8, state, "rb1")
        self.assertEqual(await self.db.ext.get_system_config(self.mgr._active_key(8)),
                         json.dumps(state, ensure_ascii=False),
                         "结算失败必须回滚妖王状态，保留可重试机会")
        self.assertEqual(await self.db.ext.get_system_config(self.mgr._hp_key(8)), "500")
        self.assertEqual(await self.db.ext.get_system_config(self.mgr._dmg_prefix(8) + "rb1"), "500")
        self.assertEqual(await self.db.ext.get_system_config(self.mgr._dmg_prefix(8) + "rb2"), "200")
        for uid in ("rb1", "rb2"):
            p = await self._fresh(uid)
            self.assertEqual(p.gold, 0, "结算失败不得发放灵石")
            self.assertEqual(p.experience, 0, "结算失败不得发放修为")
            self.assertEqual(json.loads(p.storage_ring_items).get("洗练石", 0), 0,
                             "结算失败不得发放洗练石")

    async def test_sect_raid_settle_storage_failure_does_not_block_or_repeat(self):
        for uid in ("rc1", "rc2", "rc3"):
            await self._mk_player(uid, sect_id=9)
        state = await self._setup_boss(9, max_hp=600)
        for uid, dmg in (("rc1", 600), ("rc2", 300), ("rc3", 100)):
            await self.db.ext.set_system_config(self.mgr._dmg_prefix(9) + uid, str(dmg))
        with patch.object(
            self.ring, "store_item",
            new=AsyncMock(side_effect=[(False, "full"), RuntimeError("ring boom"), (True, "")]),
        ):
            msg = await self.mgr._settle(9, state, "rc1")
        self.assertIn("全宗每位修士", msg)
        self.assertIsNone(await self.mgr.get_active(9))
        fresh = {uid: await self._fresh(uid) for uid in ("rc1", "rc2", "rc3")}
        self.assertEqual(fresh["rc1"].gold, 8000)
        self.assertEqual(fresh["rc2"].gold, 6000)
        self.assertEqual(fresh["rc3"].gold, 5000)
        self.assertEqual(fresh["rc1"].experience, 8000)
        self.assertEqual(await self.mgr._settle(9, state, "rc1"), "", "重复结算应被拒绝")
        self.assertEqual((await self._fresh("rc1")).gold, 8000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
