# tests/test_new_gameplay_v3_109_0.py
"""v3.109.0 玩法深化与修正（第四十七批）：宗主死亡传位、双修拒绝、每日求签、灵宠出战/休战、新手七日领奖幽灵防护"""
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
SectManager = _imp("managers.sect_manager").SectManager
DualCultivationManager = _imp("managers.dual_cultivation_manager").DualCultivationManager
FortuneStickManager = _imp("managers.fortune_stick_manager").FortuneStickManager
PetBattleManager = _imp("managers.pet_battle_manager").PetBattleManager
FirstWeekManager = _imp("managers.first_week").FirstWeekManager


class NewGameplayV31090Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31090.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.sect = SectManager(self.db)
        self.dual = DualCultivationManager(self.db)
        self.fortune = FortuneStickManager(self.db)
        self.petbattle = PetBattleManager(self.db)
        self.first_week = FirstWeekManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, sect_id=0, sect_position=4):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, sect_id=sect_id, sect_position=sect_position,
        )
        p.set_storage_ring_items({})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _delete_player(self, uid):
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", (uid,))
        await self.db.conn.commit()

    # ===== 1. 宗主死亡：宗门不存在时返回失败而非虚报解散 =====

    async def test_sect_handle_owner_death_rejects_missing_sect(self):
        ok, msg = await self.sect.handle_owner_death(99999, "ghost_owner")
        self.assertFalse(ok)
        self.assertIn("宗门不存在", msg)

    # ===== 2. 宗主死亡：幽灵宗门成员不得虚报传位 =====

    async def test_sect_handle_owner_death_ghost_sect_no_promote(self):
        await self._mk_player("dead_owner", sect_id=999, sect_position=0)
        await self._mk_player("ghost_member", sect_id=999, sect_position=4)
        ok, msg = await self.sect.handle_owner_death(999, "dead_owner")
        self.assertFalse(ok)
        self.assertIn("宗门不存在", msg)
        member = await self._fresh("ghost_member")
        self.assertEqual(member.sect_position, 4, "幽灵宗门不得虚报传位")

    # ===== 3. 双修拒绝：幽灵接收者不能删除待处理请求 =====

    async def test_dual_reject_request_rejects_missing_rejecter(self):
        await self._mk_player("dc_from")
        await self._mk_player("dc_target")
        now = int(time.time())
        await self.db.conn.execute(
            "INSERT INTO dual_cultivation_requests "
            "(from_id, from_name, target_id, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("dc_from", "发起者", "dc_target", now, now + 300),
        )
        await self.db.conn.commit()
        await self._delete_player("dc_target")
        ok, msg = await self.dual.reject_request("dc_target")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM dual_cultivation_requests WHERE target_id = ?",
            ("dc_target",),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1, "幽灵接收者不得删除双修请求")

    # ===== 4. 双修拒绝：幽灵玩家无请求时也返回玩家不存在 =====

    async def test_dual_reject_request_ghost_without_request_message(self):
        await self._mk_player("dc_ghost_r")
        await self._delete_player("dc_ghost_r")
        ok, msg = await self.dual.reject_request("dc_ghost_r")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)

    # ===== 5. 每日求签：幽灵玩家不能写入签文 =====

    async def test_fortune_stick_draw_rejects_missing_player(self):
        stale = await self._mk_player("fs_ghost")
        key = self.fortune._key("fs_ghost")
        await self._delete_player("fs_ghost")
        ok, msg = await self.fortune.draw(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config(key),
            "幽灵玩家不得写入每日求签结果",
        )

    # ===== 6. 每日求签：幽灵玩家不能改写已有签文 =====

    async def test_fortune_stick_draw_ghost_preserves_existing_stick(self):
        stale = await self._mk_player("fs_ghost2")
        key = self.fortune._key("fs_ghost2")
        state = {
            "tier": "best", "name": "上上签", "text": "测试签文",
            "date": time.strftime("%Y%m%d"),
        }
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))
        await self._delete_player("fs_ghost2")
        ok, msg = await self.fortune.draw(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after.get("tier"), "best", "幽灵玩家不得改写既有签文")

    # ===== 7. 灵宠出战：幽灵玩家不能开启协修 =====

    async def test_pet_battle_set_rejects_missing_player(self):
        stale = await self._mk_player("pb_ghost")
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) "
            "VALUES (?, ?, ?, ?, ?)",
            ("pb_ghost", "火灵狐", "火灵狐", 3, 0),
        )
        await self.db.conn.commit()
        await self._delete_player("pb_ghost")
        ok, msg = await self.petbattle.set_battle_pet(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config("battle_pet_pb_ghost"),
            "幽灵玩家不得开启灵宠出战",
        )

    # ===== 8. 灵宠休战：幽灵玩家不能收回出战灵兽 =====

    async def test_pet_battle_unset_rejects_missing_player(self):
        stale = await self._mk_player("pb_ghost2")
        await self.db.ext.set_system_config("battle_pet_pb_ghost2", "火灵狐")
        await self._delete_player("pb_ghost2")
        ok, msg = await self.petbattle.unset(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertEqual(
            await self.db.ext.get_system_config("battle_pet_pb_ghost2"),
            "火灵狐",
            "幽灵玩家不得清除灵宠出战状态",
        )

    # ===== 9. 新手七日：幽灵玩家不能领取奖励 =====

    async def test_first_week_claim_rejects_missing_player(self):
        stale = await self._mk_player("fw_ghost")
        start = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
        state = {
            "start": start,
            "claimed": [],
            "acts": {
                "created": 1, "cultivate": 1, "adventure": 1,
                "good": 1, "rift": 1, "breakthrough": 1,
            },
        }
        key = self.first_week._key("fw_ghost")
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))
        await self._delete_player("fw_ghost")
        ok, msg = await self.first_week.claim(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after.get("claimed"), [], "幽灵玩家不得消耗七日领奖标记")

    # ===== 10. 新手七日：幽灵玩家不能推进部分已领状态 =====

    async def test_first_week_claim_ghost_does_not_consume_partial_state(self):
        stale = await self._mk_player("fw_ghost2")
        start = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
        state = {
            "start": start,
            "claimed": ["初入仙途"],
            "acts": {
                "created": 1, "cultivate": 1, "adventure": 1,
                "good": 1, "rift": 1, "breakthrough": 1,
            },
        }
        key = self.first_week._key("fw_ghost2")
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))
        await self._delete_player("fw_ghost2")
        ok, msg = await self.first_week.claim(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after.get("claimed"), ["初入仙途"], "幽灵玩家不得继续消耗七日领奖标记")


if __name__ == "__main__":
    unittest.main(verbosity=2)
