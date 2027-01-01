# tests/test_new_gameplay_v3_93_0.py
"""v3.93.0 玩法深化与修正（第三十一批）：群史广播原子化 · 新手七日/师门威望称号同事务 · 双修请求原子替换"""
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
GroupChronicleManager = _imp("managers.group_chronicle_manager").GroupChronicleManager
FirstWeekManager = _imp("managers.first_week").FirstWeekManager
SocialManager = _imp("managers.social_manager").SocialManager
DualCultivationManager = _imp("managers.dual_cultivation_manager").DualCultivationManager


class NewGameplayV3930Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3930.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.chronicle = GroupChronicleManager(self.db)
        self.first_week = FirstWeekManager(self.db)
        self.social = SocialManager(self.db)
        self.dual = DualCultivationManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, permanent_bonus="{}"):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        p.permanent_bonus = permanent_bonus
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 修仙群史：广播去重位单事务，并发只广播一次 =====

    async def test_chronicle_mark_broadcast_concurrent_single_winner(self):
        r1, r2 = await asyncio.gather(
            self.chronicle.mark_broadcast(),
            self.chronicle.mark_broadcast(),
        )
        self.assertEqual(sum(1 for r in (r1, r2) if r), 1,
                         f"同日并发广播置位只能成功一次: {r1}/{r2}")
        key = f"chronicle_bc_{self.chronicle._date_str()}"
        self.assertEqual(await self.db.ext.get_system_config(key), "1")
        self.assertFalse(await self.chronicle.mark_broadcast())

    async def test_chronicle_mark_broadcast_repairs_non_one_value(self):
        key = f"chronicle_bc_{self.chronicle._date_str()}"
        await self.db.ext.set_system_config(key, "0")
        self.assertTrue(await self.chronicle.mark_broadcast())
        self.assertEqual(await self.db.ext.get_system_config(key), "1")
        self.assertFalse(await self.chronicle.mark_broadcast())

    # ===== 2. 新手七日：称号授予与领奖同事务，失败整体回滚可重试 =====

    async def test_first_week_claim_title_atomic_with_rewards(self):
        await self._mk_player("fw_t", gold=0, exp=0)
        start = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
        state = {
            "start": start,
            "claimed": [],
            "acts": {
                "created": 1, "cultivate": 1, "adventure": 1,
                "good": 1, "rift": 1, "breakthrough": 1,
            },
        }
        await self.db.ext.set_system_config(
            self.first_week._key("fw_t"), json.dumps(state, ensure_ascii=False)
        )
        await self.db.conn.execute(
            "CREATE TRIGGER fail_fw_title BEFORE UPDATE ON players "
            "WHEN NEW.user_id = 'fw_t' AND instr(NEW.permanent_bonus, '仙途新星') > 0 "
            "BEGIN SELECT RAISE(ABORT, 'title boom'); END"
        )
        await self.db.conn.commit()
        player = await self._fresh("fw_t")
        with self.assertRaises(Exception):
            await self.first_week.claim(player)

        fresh = await self._fresh("fw_t")
        self.assertEqual(fresh.gold, 0, "称号授予失败不得提前发放灵石")
        self.assertEqual(fresh.experience, 0, "称号授予失败不得提前发放修为")
        self.assertNotIn("仙途新星", json.loads(fresh.permanent_bonus or "{}").get("titles", {}))
        raw_state = await self.db.ext.get_system_config(self.first_week._key("fw_t"))
        self.assertEqual(json.loads(raw_state).get("claimed"), [],
                         "称号授予失败不得消耗领取标记")
        self.assertEqual(player.gold, 0)
        self.assertEqual(player.experience, 0)

        await self.db.conn.execute("DROP TRIGGER fail_fw_title")
        await self.db.conn.commit()
        ok, msg = await self.first_week.claim(player)
        self.assertTrue(ok, msg)
        fresh2 = await self._fresh("fw_t")
        self.assertEqual(fresh2.gold, 12000)
        self.assertEqual(fresh2.experience, 34500)
        self.assertIn("仙途新星", json.loads(fresh2.permanent_bonus).get("titles", {}))
        self.assertEqual(player.gold, 12000)
        self.assertEqual(player.experience, 34500)
        self.assertEqual(player.permanent_bonus, fresh2.permanent_bonus)

    async def test_first_week_claim_handles_missing_claimed_field(self):
        await self._mk_player("fw_m", gold=0, exp=0)
        start = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
        state = {
            "start": start,
            "acts": {
                "created": 1, "cultivate": 1, "adventure": 1,
                "good": 1, "rift": 1, "breakthrough": 1,
            },
        }
        await self.db.ext.set_system_config(
            self.first_week._key("fw_m"), json.dumps(state, ensure_ascii=False)
        )
        player = await self._fresh("fw_m")
        ok, msg = await self.first_week.claim(player)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("fw_m")
        self.assertEqual(fresh.gold, 12000, "缺少 claimed 字段时第7日终极大礼也应可领")
        self.assertEqual(fresh.experience, 34500)
        self.assertIn("仙途新星", json.loads(fresh.permanent_bonus).get("titles", {}))
        self.assertEqual(player.gold, 12000)
        self.assertEqual(player.experience, 34500)

    # ===== 3. 师门威望：称号里程碑与领奖同事务，失败不吞标记/灵石 =====

    async def test_prestige_title_grant_atomic_with_milestone(self):
        await self._mk_player("pm60", level=20, gold=0)
        await self.db.ext.set_system_config(self.social._prestige_key("pm60"), "60")
        await self.db.conn.execute(
            "CREATE TRIGGER fail_pm_title BEFORE UPDATE ON players "
            "WHEN NEW.user_id = 'pm60' AND instr(NEW.permanent_bonus, '一代名师') > 0 "
            "BEGIN SELECT RAISE(ABORT, 'title boom'); END"
        )
        await self.db.conn.commit()
        master = await self._fresh("pm60")
        ok, msg = await self.social.claim_prestige_milestone(master)
        self.assertFalse(ok, msg)
        self.assertIsNone(await self.db.ext.get_system_config("prestige_claim_pm60_60"),
                          "称号写入失败不得占用领奖标记")
        fresh = await self._fresh("pm60")
        self.assertEqual(fresh.gold, 0, "称号写入失败不得发放灵石")
        self.assertNotIn("一代名师", json.loads(fresh.permanent_bonus or "{}").get("titles", {}))
        self.assertEqual(master.gold, 0)

        await self.db.conn.execute("DROP TRIGGER fail_pm_title")
        await self.db.conn.commit()
        ok2, msg2 = await self.social.claim_prestige_milestone(master)
        self.assertTrue(ok2, msg2)
        fresh2 = await self._fresh("pm60")
        self.assertEqual(fresh2.gold, 80000)
        self.assertEqual(master.gold, 80000)
        self.assertIn("一代名师", json.loads(fresh2.permanent_bonus).get("titles", {}))
        self.assertEqual(master.permanent_bonus, fresh2.permanent_bonus)
        self.assertEqual(await self.db.ext.get_system_config("prestige_claim_pm60_60"), "1")

    # ===== 4. 双修请求：旧请求清理与新请求写入单事务，并发不残留多条 =====

    async def test_dual_cultivation_concurrent_request_replaces_atomically(self):
        await self._mk_player("dc_r1", level=5, exp=1000)
        await self._mk_player("dc_r2", level=5, exp=1000)
        await self._mk_player("dc_rt", level=5, exp=1000)
        await self.dual._create_request("dc_r1", "dc_r1", "dc_rt")
        await self.dual._create_request("dc_r2", "dc_r2", "dc_rt")
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM dual_cultivation_requests WHERE target_id = 'dc_rt'"
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1,
                             "顺序替换旧请求后只应保留一条")

        await self.db.conn.execute("DELETE FROM dual_cultivation_requests")
        await self.db.conn.commit()
        r1, r2 = await asyncio.gather(
            self.dual._create_request("dc_r1", "dc_r1", "dc_rt"),
            self.dual._create_request("dc_r2", "dc_r2", "dc_rt"),
        )
        self.assertGreater(r1, 0)
        self.assertGreater(r2, 0)
        async with self.db.conn.execute(
            "SELECT COUNT(*), MIN(from_id), MAX(from_id) FROM dual_cultivation_requests "
            "WHERE target_id = 'dc_rt'"
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(row[0], 1, f"同一目标并发请求只应保留一条待处理请求: {row}")
        self.assertIn(row[1], ("dc_r1", "dc_r2"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
