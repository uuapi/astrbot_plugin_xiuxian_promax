# tests/test_new_gameplay_v3_100_0.py
"""v3.100.0 玩法深化与修正（第三十八批）：灵田幽灵玩家/回滚污染 · 灵脉结算 · 观礼开池快照 · 灵茶会真实成员"""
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
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
SpiritFarmManager = _imp("managers.spirit_farm_manager").SpiritFarmManager
StrongholdManager = _imp("managers.stronghold_manager").StrongholdManager
current_week = _imp("managers.stronghold_manager").current_week
TribulationBetManager = _imp("managers.tribulation_bet").TribulationBetManager
TeaPartyManager = _imp("managers.tea_party_manager").TeaPartyManager


class NewGameplayV31000Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31000.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.farm = SpiritFarmManager(self.db, self.ring)
        self.stronghold = StrongholdManager(self.db)
        self.tribbet = TribulationBetManager(self.db)
        self.tea = TeaPartyManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, items=None,
                         sect_id=0, sect_position=4):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, sect_id=sect_id, sect_position=sect_position,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_sect(self, name, owner):
        cur = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, 0, 0, 100, '0', '0', 0, '{}')",
            (name, owner),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    # ===== 1. 灵田收获：玩家缺失时拒绝，不吞作物/肥力 =====

    async def test_spirit_farm_harvest_rejects_missing_player(self):
        await self._mk_player("fp_harvest", gold=20000)
        stale = await self._fresh("fp_harvest")
        ok, msg = await self.farm.create_farm(stale)
        self.assertTrue(ok, msg)
        now = int(time.time())
        crops = json.dumps([
            {"name": "灵草", "plant_time": now - 7200, "mature_time": now - 3600}
        ], ensure_ascii=False)
        await self.db.conn.execute(
            "UPDATE spirit_farms SET crops = ?, fertility = 100 WHERE user_id = ?",
            (crops, "fp_harvest"),
        )
        await self.db.conn.commit()
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("fp_harvest",))
        await self.db.conn.commit()
        stale.gold = 0
        stale.experience = 0
        stale.set_storage_ring_items({})

        ok, msg = await self.farm.harvest(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT crops, fertility FROM spirit_farms WHERE user_id = ?", ("fp_harvest",)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(len(json.loads(row[0])), 1, "玩家缺失时不应清空成熟作物")
        self.assertEqual(row[1], 100, "玩家缺失时不应扣除土壤肥力")
        self.assertEqual(stale.get_storage_ring_items(), {})

    # ===== 2. 灵田种植：未加载储物戒时也校验玩家存在 =====

    async def test_spirit_farm_plant_rejects_missing_player_without_ring(self):
        await self._mk_player("fp_plant_ghost", gold=20000)
        stale = await self._fresh("fp_plant_ghost")
        ok, msg = await self.farm.create_farm(stale)
        self.assertTrue(ok, msg)
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("fp_plant_ghost",))
        await self.db.conn.commit()
        mgr = SpiritFarmManager(self.db, None)
        ok, msg = await mgr.plant_herb(stale, "灵草", 1)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT crops FROM spirit_farms WHERE user_id = ?", ("fp_plant_ghost",)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(json.loads(row[0]), [], "幽灵玩家不应能种下灵草")

    # ===== 3. 灵田种植：写田失败回滚不污染调用方储物戒 =====

    async def test_spirit_farm_plant_rollback_does_not_pollute_caller_ring(self):
        await self._mk_player("fp_roll", gold=20000, items={"灵草": 2})
        caller = await self._fresh("fp_roll")
        ok, msg = await self.farm.create_farm(caller)
        self.assertTrue(ok, msg)
        await self.db.conn.execute(
            "CREATE TRIGGER fail_plant BEFORE UPDATE ON spirit_farms "
            "BEGIN SELECT RAISE(ABORT, 'plant boom'); END"
        )
        await self.db.conn.commit()
        with self.assertRaises(Exception):
            await self.farm.plant_herb(caller, "灵草", 1)
        self.assertEqual(caller.get_storage_ring_items(), {"灵草": 2},
                         "种植回滚后调用方储物戒快照不应被扣减")
        self.assertEqual((await self._fresh("fp_roll")).get_storage_ring_items(), {"灵草": 2})
        async with self.db.conn.execute(
            "SELECT crops FROM spirit_farms WHERE user_id = ?", ("fp_roll",)
        ) as cur:
            row = await cur.fetchone()
        self.assertEqual(json.loads(row[0]), [])

    # ===== 4. 灵脉周结算：已解散宗门的幽灵成员不再领奖 =====

    async def test_stronghold_weekly_settle_skips_ghost_sect_rewards(self):
        sid = await self._mk_sect("天剑门", "sh_owner")
        await self._mk_player("sh_member", gold=0, exp=0, sect_id=sid)
        await self._mk_player("sh_ghost", gold=0, exp=0, sect_id=999)
        old_week = "2020W02"
        data = self.stronghold._fresh_data(old_week)
        data["spots"]["1"] = {"occupant": 999, "score": 5000, "scores": {"999": 5000}}
        data["spots"]["2"] = {"occupant": sid, "score": 3000, "scores": {str(sid): 3000}}
        await self.db.ext.set_system_config(
            self.stronghold._data_key(old_week), json.dumps(data, ensure_ascii=False)
        )
        summary = await self.stronghold.weekly_settle()
        self.assertIn("已解散", summary)
        ghost = await self._fresh("sh_ghost")
        member = await self._fresh("sh_member")
        self.assertEqual(ghost.gold, 0, "已解散宗门的幽灵成员不应领取结算灵石")
        self.assertEqual(ghost.experience, 0, "已解散宗门的幽灵成员不应领取结算修为")
        self.assertEqual(member.gold, 5000)
        self.assertEqual(member.experience, 20000)

    # ===== 5. 灵脉周结算：清理无法解析的旧周键 =====

    async def test_stronghold_weekly_settle_cleans_invalid_old_keys(self):
        bad_key_1 = self.stronghold._data_key("2020W01")
        bad_key_2 = self.stronghold._data_key("2020W03")
        await self.db.ext.set_system_config(bad_key_1, "not-json")
        await self.db.ext.set_system_config(bad_key_2, json.dumps({"week": "2020W03"}))
        summary = await self.stronghold.weekly_settle()
        self.assertIn("上一届风平浪静", summary)
        self.assertIsNone(await self.db.ext.get_system_config(bad_key_1))
        self.assertIsNone(await self.db.ext.get_system_config(bad_key_2))
        self.assertIsNotNone(
            await self.db.ext.get_system_config(self.stronghold._data_key(current_week()))
        )

    # ===== 6. 渡劫观礼开池：拒绝过期高境界快照 =====

    async def test_tribbet_open_pool_rejects_stale_high_level(self):
        stale = await self._mk_player("tb_high", level=0)
        stale.level_index = 31
        ok = await self.tribbet.open_pool(stale, 0.5, True)
        self.assertFalse(ok)
        self.assertIsNone(await self.db.ext.get_system_config("tribbet_tb_high"))

    # ===== 7. 渡劫观礼开池：接受过期低境界快照并按最新玩家开池 =====

    async def test_tribbet_open_pool_accepts_stale_low_level(self):
        stale = await self._mk_player("tb_low", level=31)
        stale.level_index = 0
        ok = await self.tribbet.open_pool(stale, 0.5, True)
        self.assertTrue(ok)
        raw = await self.db.ext.get_system_config("tribbet_tb_low")
        self.assertIsNotNone(raw)
        pool = json.loads(raw)
        self.assertTrue(pool["open"])
        self.assertEqual(pool["target_name"], "tb_low")

    # ===== 8. 渡劫观礼开池：拒绝玩家不存在的幽灵快照 =====

    async def test_tribbet_open_pool_rejects_missing_player(self):
        stale = await self._mk_player("tb_gone", level=31)
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("tb_gone",))
        await self.db.conn.commit()
        ok = await self.tribbet.open_pool(stale, 0.5, True)
        self.assertFalse(ok)
        self.assertIsNone(await self.db.ext.get_system_config("tribbet_tb_gone"))

    # ===== 9. 灵茶会：幽灵玩家不能举办/加入 =====

    async def test_tea_party_host_and_join_reject_missing_player(self):
        ghost = Player(user_id="tp_ghost", user_name="tp_ghost", gold=10000)
        ghost.set_storage_ring_items({})
        ghost.set_pills_inventory({})
        ok, msg = await self.tea.host("g_ghost_host", ghost, "清心茶")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(await self.db.ext.get_system_config("tea_party_g_ghost_host"))

        host = await self._mk_player("tp_real_host", gold=10000)
        ok, msg = await self.tea.host("g_ghost_join", host, "清心茶")
        self.assertTrue(ok, msg)
        ok, msg = await self.tea.join("g_ghost_join", ghost)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        state = json.loads(await self.db.ext.get_system_config("tea_party_g_ghost_join"))
        self.assertNotIn("tp_ghost", state["members"])
        today = time.strftime("%Y%m%d")
        self.assertIsNone(
            await self.db.ext.get_system_config(f"tea_party_join_tp_ghost_{today}")
        )

    # ===== 10. 灵茶会开席：已删除成员不计入人数与奖励基数 =====

    async def test_tea_party_start_excludes_missing_member_from_reward_count(self):
        host = await self._mk_player("tp_host2", gold=10000)
        await self._mk_player("tp_guest_a", gold=0)
        await self._mk_player("tp_guest_b", gold=0)
        ok, msg = await self.tea.host("g_missing", host, "灵芽茶")
        self.assertTrue(ok, msg)
        ok, msg = await self.tea.join("g_missing", await self._fresh("tp_guest_a"))
        self.assertTrue(ok, msg)
        ok, msg = await self.tea.join("g_missing", await self._fresh("tp_guest_b"))
        self.assertTrue(ok, msg)
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("tp_guest_b",))
        await self.db.conn.commit()
        ok, msg = await self.tea.start("g_missing", host)
        self.assertTrue(ok, msg)
        self.assertIn("参会人数：2 人", msg)
        fresh_host = await self._fresh("tp_host2")
        fresh_guest = await self._fresh("tp_guest_a")
        # 2 人灵芽茶：灵石 (500+200*2)*1.5=1350；修为 (1000+400*2)*1.5=2700
        self.assertEqual(fresh_host.gold, 10000 - 4000 + 1350)
        self.assertEqual(fresh_host.experience, 2700)
        self.assertEqual(fresh_guest.gold, 1350)
        self.assertEqual(fresh_guest.experience, 2700)


if __name__ == "__main__":
    unittest.main()
