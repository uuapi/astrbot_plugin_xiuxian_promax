# tests/test_new_gameplay_v3_78_0.py
"""v3.78.0 玩法深化与修正（第十六批）：宗门任务/大比/协作/产业/灵潮事务与快照同步"""
import asyncio
import json
import os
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
UserStatus = _imp("models_extended").UserStatus
SectManager = _imp("managers.sect_manager").SectManager
SectIndustryManager = _imp("managers.sect_industry_manager").SectIndustryManager
SectCoopManager = _imp("managers.sect_coop").SectCoopManager
SpiritTideManager = _imp("managers.spirit_tide_manager").SpiritTideManager


class NewGameplayV3780Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3780.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_sect(self, name="青云宗", owner="owner", materials=100):
        cursor = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, 0, 0, ?, '0', '0', 0, '{}')",
            (name, owner, materials),
        )
        await self.db.conn.commit()
        return cursor.lastrowid

    async def _mk_player(self, uid, gold=0, exp=0, sect_id=0, sect_position=4):
        p = Player(
            user_id=uid, user_name=uid, level_index=5, gold=gold,
            experience=exp, hp=1000, sect_id=sect_id, sect_position=sect_position,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 宗门任务：接取/完成状态与奖励原子化，并发仅结算一次 =====

    async def test_sect_task_perform_and_finish_transaction(self):
        sid = await self._mk_sect("青云宗", "s1")
        await self._mk_player("s1", sect_id=sid, sect_position=0)
        mgr = SectManager(self.db)

        r1, r2 = await asyncio.gather(
            mgr.perform_sect_task("s1"),
            mgr.perform_sect_task("s1"),
        )
        self.assertEqual(sum(1 for r in (r1, r2) if r[0]), 1, "并发接取宗门任务只应成功一次")
        cd = await self.db.ext.get_user_cd("s1")
        self.assertEqual(cd.type, UserStatus.SECT_TASK)
        self.assertGreater(cd.scheduled_time, int(time.time()))

        # 冷却中再次接取应被拒绝
        ok, msg = await mgr.perform_sect_task("s1")
        self.assertFalse(ok)
        self.assertIn("冷却", msg)

        # 模拟任务到点，并发完成只结算一次
        await self.db.conn.execute(
            "UPDATE user_cd SET scheduled_time = ? WHERE user_id = ?",
            (int(time.time()) - 10, "s1"),
        )
        await self.db.conn.commit()
        with patch("random.randint", return_value=15):
            f1, f2 = await asyncio.gather(
                mgr.finish_sect_task("s1"),
                mgr.finish_sect_task("s1"),
            )
        self.assertEqual(sum(1 for r in (f1, f2) if r[0]), 1, "并发完成宗门任务只应结算一次")
        fresh = await self._fresh("s1")
        self.assertEqual(fresh.sect_contribution, 15)
        async with self.db.conn.execute(
            "SELECT sect_materials FROM sects WHERE sect_id = ?", (sid,)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 100 + 150)
        cd2 = await self.db.ext.get_user_cd("s1")
        self.assertEqual(cd2.type, UserStatus.IDLE)

        # 非宗门任务状态调用完成不得清除闭关状态
        await self.db.ext.set_user_busy("s1", UserStatus.CULTIVATING, int(time.time()) + 3600)
        ok, msg = await mgr.finish_sect_task("s1")
        self.assertFalse(ok)
        self.assertIn("闭关中", msg)
        cd3 = await self.db.ext.get_user_cd("s1")
        self.assertEqual(cd3.type, UserStatus.CULTIVATING, "非任务状态不得被顺手清空")

    # ===== 2. 宗门大比：开启/结束并发互斥；战果称号/贡献/积分原子化 =====

    async def test_sect_battle_toggle_and_result_transaction(self):
        sid = await self._mk_sect("青云宗", "b1")
        await self._mk_player("b1", sect_id=sid, sect_position=0)
        mgr = SectManager(self.db)

        start_results = await asyncio.gather(mgr.start_sect_battle(), mgr.start_sect_battle())
        self.assertEqual(sum(1 for ok, _ in start_results if ok), 1, "并发开启大比只应成功一次")
        self.assertEqual(await self.db.ext.get_system_config("sect_battle_active"), "1")
        end_results = await asyncio.gather(mgr.end_sect_battle(), mgr.end_sect_battle())
        self.assertEqual(sum(1 for ok, _ in end_results if ok), 1, "并发结束大比只应成功一次")
        self.assertEqual(await self.db.ext.get_system_config("sect_battle_active"), "0")

        msg = await mgr.record_battle_result("b1", is_winner=True)
        self.assertIn("贡献+100", msg)
        fresh = await self._fresh("b1")
        self.assertEqual(fresh.sect_contribution, 100)
        self.assertEqual(await self.db.ext.syscfg_get_number(f"sect_score_{sid}"), 10)
        self.assertEqual(await self.db.ext.syscfg_get_number("sect_battle_wins_b1"), 1)
        owned = json.loads(fresh.permanent_bonus or "{}").get("titles", {})
        self.assertIn("初露锋芒", owned, "大比首胜应录入称号图鉴")

        msg2 = await mgr.record_battle_result("b1", is_winner=False)
        self.assertEqual(msg2, "")
        fresh2 = await self._fresh("b1")
        self.assertEqual(fresh2.sect_contribution, 120)
        self.assertEqual(await self.db.ext.syscfg_get_number(f"sect_score_{sid}"), 12)

    # ===== 3. 宗门协作分：宗门分与个人分原子累加 =====

    async def test_sect_coop_bump_atomic(self):
        sid = await self._mk_sect("青云宗", "c1")
        p = await self._mk_player("c1", sect_id=sid, sect_position=0)
        mgr = SectCoopManager(self.db)
        await asyncio.gather(*[mgr.bump_sect_progress(p, 1) for _ in range(10)])
        week = time.strftime("%G-W%V")
        self.assertEqual(await self.db.ext.syscfg_get_number(f"sect_coop_{sid}_{week}"), 10)
        self.assertEqual(
            await self.db.ext.syscfg_get_number(f"sect_coop_p_{sid}_{week}_c1"), 10
        )

    # ===== 4. 宗门产业：过期快照不再误拒；领取后同步最新余额/贡献 =====

    async def test_sect_industry_claim_and_invest_with_stale_sect_snapshot(self):
        sid = await self._mk_sect("青云宗", "i1")
        await self.db.ext.set_system_config(
            SectIndustryManager._data_key(sid),
            json.dumps({"灵矿场": 1, "灵药园": 1, "百宝坊": 0}),
        )
        await self._mk_player("i1", gold=20000, sect_id=sid, sect_position=0)
        stale = await self._fresh("i1")
        stale.sect_id = 0  # 过期快照误报散修，不应拦截实际在宗玩家

        mgr = SectIndustryManager(self.db)
        ok, msg = await mgr.claim(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("i1")
        self.assertEqual(fresh.gold, 20000 + mgr._mine_gold(1))
        self.assertEqual(fresh.experience, mgr._herb_exp(1))
        self.assertEqual(stale.gold, fresh.gold, "产业领取后应同步调用方最新灵石")
        self.assertEqual(stale.experience, fresh.experience)
        self.assertEqual(stale.sect_contribution, fresh.sect_contribution)

        stale2 = await self._fresh("i1")
        stale2.sect_id = 0
        cost = mgr.next_cost("灵矿场", 1)
        ok, msg = await mgr.invest(stale2, "灵矿场", cost)
        self.assertTrue(ok, msg)
        fresh2 = await self._fresh("i1")
        self.assertEqual(fresh2.gold, fresh.gold - cost)
        self.assertEqual(stale2.gold, fresh2.gold, "产业投资后应同步调用方最新灵石")

    # ===== 5. 灵潮：并发判定仅一次开启，时段占位与开启单事务 =====

    async def test_spirit_tide_concurrent_single_start(self):
        mgr = SpiritTideManager(self.db)
        with patch("random.random", return_value=0.01):
            results = await asyncio.gather(*[mgr.maybe_start() for _ in range(5)])
        self.assertEqual(sum(1 for r in results if r), 1, "同一时段并发只应开启一次灵潮")
        self.assertTrue(await mgr.is_active())
        with patch("random.random", return_value=0.99):
            self.assertEqual(await mgr.maybe_start(), "")

    # ===== 6. 宗主死亡：传位/解散单事务 =====

    async def test_handle_owner_death_transfer_and_disband(self):
        mgr = SectManager(self.db)
        sid = await self._mk_sect("青云宗", "d1")
        await self._mk_player("d1", sect_id=sid, sect_position=0)
        await self._mk_player("d2", sect_id=sid, sect_position=4)
        ok, msg = await mgr.handle_owner_death(sid, "d1")
        self.assertTrue(ok, msg)
        async with self.db.conn.execute(
            "SELECT sect_owner FROM sects WHERE sect_id = ?", (sid,)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], "d2")
        p2 = await self._fresh("d2")
        self.assertEqual(p2.sect_position, 0)

        sid2 = await self._mk_sect("孤宗", "e1")
        await self._mk_player("e1", sect_id=sid2, sect_position=0)
        ok, msg = await mgr.handle_owner_death(sid2, "e1")
        self.assertTrue(ok, msg)
        self.assertIsNone(await self.db.ext.get_sect_by_id(sid2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
