# tests/test_new_gameplay_v3_110_0.py
"""v3.110.0 玩法深化与修正（第四十八批）：幸运罗盘、藏宝图碎片、宗门协作、新手行为记录、灵兽繁育发起幽灵防护"""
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
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
PetManager = _imp("managers.pet_manager").PetManager
PetBreedManager = _imp("managers.pet_breed_manager").PetBreedManager
LuckyWheelManager = _imp("managers.lucky_wheel_manager").LuckyWheelManager
TreasureMapManager = _imp("managers.treasure_map_manager").TreasureMapManager
SectCoopManager = _imp("managers.sect_coop").SectCoopManager
FirstWeekManager = _imp("managers.first_week").FirstWeekManager


class NewGameplayV31100Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31100.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.pets = PetManager(self.db, self.ring)
        self.breed = PetBreedManager(self.db, self.pets, self.ring)
        self.wheel = LuckyWheelManager(self.db)
        self.treasure = TreasureMapManager(self.db, self.ring)
        self.coop = SectCoopManager(self.db)
        self.first_week = FirstWeekManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, sect_id=0,
                         user_name=None):
        p = Player(
            user_id=uid, user_name=user_name or uid, level_index=level, gold=gold,
            experience=exp, hp=1000, sect_id=sect_id,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=10):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) "
            "VALUES (?, ?, ?, ?, 0)",
            (uid, pet_name, pet_type, level),
        )
        await self.db.conn.commit()

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _delete_player(self, uid):
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", (uid,))
        await self.db.conn.commit()

    # ===== 1. 幸运罗盘免费抽：幽灵玩家不能写入次数 =====

    async def test_lucky_wheel_free_spin_rejects_missing_player(self):
        stale = await self._mk_player("wh_ghost")
        key = self.wheel._free_key("wh_ghost")
        await self._delete_player("wh_ghost")
        with patch("random.choices", return_value=[LuckyWheelManager.SLOTS[0]]):
            ok, msg = await self.wheel.spin(stale, paid=False)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config(key),
            "幽灵玩家不得占用免费罗盘次数",
        )

    # ===== 2. 幸运罗盘付费抽：幽灵玩家返回玩家不存在而非灵石不足 =====

    async def test_lucky_wheel_paid_spin_rejects_missing_player(self):
        stale = await self._mk_player("wh_ghost2", gold=1000)
        key = self.wheel._paid_key("wh_ghost2")
        await self._delete_player("wh_ghost2")
        with patch("random.choices", return_value=[LuckyWheelManager.SLOTS[0]]):
            ok, msg = await self.wheel.spin(stale, paid=True)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(await self.db.ext.get_system_config(key))

    # ===== 3. 藏宝图碎片：幽灵玩家不能掉落新碎片 =====

    async def test_treasure_drop_fragment_rejects_missing_player(self):
        await self._mk_player("tm_ghost")
        await self._delete_player("tm_ghost")
        ok = await self.treasure.drop_fragment("tm_ghost")
        self.assertFalse(ok)
        self.assertIsNone(
            await self.db.ext.get_system_config(self.treasure._frag_key("tm_ghost")),
            "幽灵玩家不得获得藏宝图碎片",
        )

    # ===== 4. 藏宝图碎片：幽灵玩家不能累加既有碎片 =====

    async def test_treasure_drop_fragment_ghost_does_not_increment(self):
        await self._mk_player("tm_ghost2")
        frag_key = self.treasure._frag_key("tm_ghost2")
        await self.db.ext.set_system_config(frag_key, "2")
        await self._delete_player("tm_ghost2")
        ok = await self.treasure.drop_fragment("tm_ghost2")
        self.assertFalse(ok)
        self.assertEqual(await self.treasure.get_frags("tm_ghost2"), 2)

    # ===== 5. 宗门协作分：幽灵玩家不能增加宗门/个人协作分 =====

    async def test_sect_coop_bump_rejects_missing_player(self):
        stale = await self._mk_player("coop_ghost", sect_id=77)
        week = time.strftime("%G-W%V")
        await self._delete_player("coop_ghost")
        await self.coop.bump_sect_progress(stale, 3)
        self.assertIsNone(
            await self.db.ext.get_system_config(f"sect_coop_77_{week}"),
            "幽灵玩家不得增加宗门协作分",
        )
        self.assertIsNone(
            await self.db.ext.get_system_config(f"sect_coop_p_77_{week}_coop_ghost"),
            "幽灵玩家不得增加个人协作分",
        )

    # ===== 6. 宗门协作分：已退宗玩家的过期快照不得为旧宗门加分 =====

    async def test_sect_coop_bump_uses_fresh_sect_id(self):
        stale = await self._mk_player("coop_stale", sect_id=88)
        week = time.strftime("%G-W%V")
        await self.db.update_player_fields("coop_stale", sect_id=0)
        await self.coop.bump_sect_progress(stale, 2)
        self.assertIsNone(
            await self.db.ext.get_system_config(f"sect_coop_88_{week}"),
            "已退宗玩家的过期快照不得为旧宗门增加协作分",
        )

    # ===== 7. 新手行为记录：幽灵玩家不能创建行为记录 =====

    async def test_first_week_record_action_rejects_missing_player(self):
        stale = await self._mk_player("fw_act_ghost")
        key = self.first_week._key("fw_act_ghost")
        await self._delete_player("fw_act_ghost")
        await self.first_week.record_action(stale, "cultivate")
        self.assertIsNone(
            await self.db.ext.get_system_config(key),
            "幽灵玩家不得创建新手行为记录",
        )

    # ===== 8. 新手行为记录：幽灵玩家不能推进既有行为计数 =====

    async def test_first_week_record_action_ghost_preserves_existing_acts(self):
        stale = await self._mk_player("fw_act_ghost2")
        key = self.first_week._key("fw_act_ghost2")
        state = {
            "start": time.strftime("%Y-%m-%d"),
            "claimed": [],
            "acts": {"cultivate": 1},
        }
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))
        await self._delete_player("fw_act_ghost2")
        await self.first_week.record_action(stale, "cultivate")
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after["acts"]["cultivate"], 1, "幽灵玩家不得推进行为计数")

    # ===== 9. 灵兽繁育发起：幽灵玩家不能创建繁育请求 =====

    async def test_pet_breed_send_rejects_missing_sender(self):
        stale = await self._mk_player("pb_breed_ghost")
        await self._mk_pet("pb_breed_ghost", level=10)
        await self._mk_player("pb_breed_target")
        await self._mk_pet("pb_breed_target", level=10)
        await self._delete_player("pb_breed_ghost")
        ok, msg = await self.breed.send_request(stale, "pb_breed_target")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config(self.breed._req_key("pb_breed_target")),
            "幽灵玩家不得创建灵兽繁育请求",
        )

    # ===== 10. 灵兽繁育发起：请求道号取事务内最新玩家数据 =====

    async def test_pet_breed_send_uses_fresh_sender_name(self):
        stale = await self._mk_player("pb_breed_from", user_name="真名道友")
        await self._mk_pet("pb_breed_from", level=10)
        await self._mk_player("pb_breed_target2")
        await self._mk_pet("pb_breed_target2", level=10)
        stale = await self._fresh("pb_breed_from")
        stale.user_name = "过期旧名"
        ok, msg = await self.breed.send_request(stale, "pb_breed_target2")
        self.assertTrue(ok, msg)
        reqs = json.loads(
            await self.db.ext.get_system_config(self.breed._req_key("pb_breed_target2"))
        )
        self.assertEqual(
            reqs["pb_breed_from"]["from_name"], "真名道友",
            "繁育请求应使用事务内最新道号",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
