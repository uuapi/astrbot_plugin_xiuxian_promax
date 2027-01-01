# tests/test_new_gameplay_v3_77_0.py
"""v3.77.0 玩法深化与修正（第十五批）：新手/七日/图鉴收集/签到里程碑/灵眼/天气事务与快照同步"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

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
TutorialManager = _imp("managers.tutorial_manager").TutorialManager
FirstWeekManager = _imp("managers.first_week").FirstWeekManager
TitleManager = _imp("managers.title_manager").TitleManager
CollectionManager = _imp("managers.collection_manager").CollectionManager
CheckinMilestoneManager = _imp("managers.checkin_milestone").CheckinMilestoneManager
SpiritEyeManager = _imp("managers.spirit_eye_manager").SpiritEyeManager
WeatherManager = _imp("managers.weather_manager").WeatherManager
TITLES = _imp("managers.title_data").TITLES


class NewGameplayV3770Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3770.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, step=0, permanent_bonus=""):
        p = Player(
            user_id=uid, user_name=uid, level_index=5, gold=gold,
            experience=exp, hp=1000, tutorial_step=step,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        p.permanent_bonus = permanent_bonus
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 新手引导：事务内重读步数，并发只发一次，同步调用方 =====

    async def test_tutorial_check_and_advance_transaction_and_sync(self):
        mgr = TutorialManager(self.db)
        await self._mk_player("tu1", gold=0, exp=0, step=1)
        stale = await self._fresh("tu1")
        stale.tutorial_step = 1
        r1, r2 = await asyncio.gather(
            mgr.check_and_advance(stale, "cultivate"),
            mgr.check_and_advance(stale, "cultivate"),
        )
        self.assertEqual(sum(1 for r in (r1, r2) if r), 1, "同一步骤并发只应推进一次")
        fresh = await self._fresh("tu1")
        self.assertEqual(fresh.tutorial_step, 2)
        self.assertEqual(fresh.experience, 5000, "并发不得重复发放引导修为")
        self.assertEqual(stale.experience, 5000, "引导奖励后应同步调用方修为")
        self.assertEqual(stale.tutorial_step, 2)

        p2 = await self._mk_player("tu2", gold=0, exp=0, step=0)
        ok_msg = await mgr.check_and_advance(p2, "create")
        self.assertIn("新手引导", ok_msg)
        fresh2 = await self._fresh("tu2")
        self.assertEqual(fresh2.gold, 1000)
        self.assertEqual(p2.gold, 1000, "引导灵石应同步调用方")
        self.assertEqual(await mgr.check_and_advance(p2, "create"), "")

    # ===== 2. 新手七日：领奖后同步调用方灵石/修为/永久加成 =====

    async def test_first_week_claim_syncs_caller(self):
        mgr = FirstWeekManager(self.db)
        await self._mk_player("fw1", gold=0, exp=0)
        start = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
        state = {
            "start": start,
            "claimed": [],
            "acts": {
                "created": 1, "cultivate": 1, "adventure": 1,
                "good": 1, "rift": 1, "breakthrough": 1,
            },
        }
        await self.db.ext.set_system_config(mgr._key("fw1"), json.dumps(state, ensure_ascii=False))
        stale = await self._fresh("fw1")
        stale.gold = 0
        stale.experience = 0
        ok, msg = await mgr.claim(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("fw1")
        self.assertEqual(fresh.gold, 12000)
        self.assertEqual(fresh.experience, 34500)
        self.assertEqual(stale.gold, 12000, "七日领奖后应同步调用方灵石")
        self.assertEqual(stale.experience, 34500, "七日领奖后应同步调用方修为")
        self.assertIn("仙途新星", json.loads(fresh.permanent_bonus).get("titles", {}))

    # ===== 3. 图鉴收集：按 DB 最新灵石同步，不再基于旧快照相加 =====

    async def test_collection_check_and_grant_syncs_latest_gold(self):
        tm = TitleManager(self.db)
        cm = CollectionManager(self.db, tm)
        names = [t["name"] for t in TITLES[:10]]
        bonus = json.dumps({"titles": {n: 1.0 for n in names}}, ensure_ascii=False)
        await self._mk_player("cl1", gold=100, exp=0, permanent_bonus=bonus)
        stale = await self._fresh("cl1")
        stale.gold = 100
        await self.db.update_player_fields("cl1", gold=600)  # 模拟其他途径已增加余额
        msg = await cm.check_and_grant(stale)
        self.assertIn("图鉴里程碑", msg)
        fresh = await self._fresh("cl1")
        self.assertEqual(fresh.gold, 5600)
        self.assertEqual(stale.gold, 5600, "图鉴奖励后应同步 DB 最新灵石而非旧快照相加")
        self.assertEqual(
            json.loads(fresh.permanent_bonus).get("collect_bonus"), 0.02
        )
        self.assertEqual(stale.permanent_bonus, fresh.permanent_bonus)

    # ===== 4. 签到里程碑：事务内累计发奖并同步调用方 =====

    async def test_checkin_milestone_on_checkin_syncs_caller(self):
        mgr = CheckinMilestoneManager(self.db)
        await self._mk_player("ck1", gold=100, exp=0)
        tag = mgr._month_tag()
        await self.db.ext.set_system_config(f"ckms_ck1_{tag}", "6")
        stale = await self._fresh("ck1")
        stale.gold = 100
        msg = await mgr.on_checkin(stale)
        self.assertIn("签到里程碑", msg)
        fresh = await self._fresh("ck1")
        self.assertEqual(fresh.gold, 3100)
        self.assertEqual(stale.gold, 3100, "签到里程碑发奖后应同步调用方灵石")
        self.assertEqual(await self.db.ext.get_system_config(f"ckms_ck1_{tag}"), "7")
        # 第 8 天不重复发 7 天档
        msg2 = await mgr.on_checkin(stale)
        self.assertEqual(msg2, "")
        self.assertEqual((await self._fresh("ck1")).gold, 3100)

    # ===== 5. 灵眼：收取同步最新修为；释放事务化并清理计时字段 =====

    async def test_spirit_eye_collect_and_release_transaction(self):
        mgr = SpiritEyeManager(self.db)
        await self._mk_player("se1", gold=0, exp=0)
        ok, _ = await mgr.spawn_spirit_eye()
        self.assertTrue(ok)
        async with self.db.conn.execute(
            "SELECT eye_id, exp_per_hour FROM spirit_eyes LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        eye_id, exp_per_hour = row[0], row[1]
        ok, msg = await mgr.claim_spirit_eye(await self._fresh("se1"), eye_id)
        self.assertTrue(ok, msg)
        await self.db.conn.execute(
            "UPDATE spirit_eyes SET last_collect_time = ? WHERE eye_id = ?",
            (int(time.time()) - 2 * 3600 - 5, eye_id),
        )
        await self.db.conn.commit()
        stale = await self._fresh("se1")
        stale.experience = 0
        ok, msg = await mgr.collect_spirit_eye(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("se1")
        self.assertEqual(fresh.experience, exp_per_hour * 2)
        self.assertEqual(stale.experience, fresh.experience, "灵眼收取后应同步调用方最新修为")

        ok, msg = await mgr.release_spirit_eye("se1")
        self.assertTrue(ok, msg)
        async with self.db.conn.execute(
            "SELECT owner_id, owner_name, claim_time, last_collect_time FROM spirit_eyes WHERE eye_id = ?",
            (eye_id,),
        ) as cur:
            row = await cur.fetchone()
        self.assertIsNone(row[0])
        self.assertIsNone(row[1])
        self.assertIsNone(row[2])
        self.assertIsNone(row[3])
        ok2, _ = await mgr.release_spirit_eye("se1")
        self.assertFalse(ok2)

    # ===== 6. 天气：缺失/腐化值走 CAS 自愈，写入与返回一致 =====

    async def test_weather_ensure_today_repairs_corrupt_value(self):
        wm = WeatherManager(self.db)
        key = wm._today_key()
        await self.db.ext.set_system_config(key, "{corrupt")
        today = await wm.ensure_today()
        self.assertEqual(today.get("date"), time.strftime("%Y%m%d"))
        raw = await self.db.ext.get_system_config(key)
        self.assertEqual(json.loads(raw), today)
        # 并发自愈仍只产生一份
        results = await asyncio.gather(*[wm.ensure_today() for _ in range(5)])
        self.assertTrue(all(r == results[0] for r in results))


if __name__ == "__main__":
    unittest.main(verbosity=2)
