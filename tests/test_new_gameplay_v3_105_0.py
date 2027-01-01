# tests/test_new_gameplay_v3_105_0.py
"""v3.105.0 玩法深化与修正（第四十三批）：灵兽繁育接受、结义退出/解散、押镖、组队秘境、天魔入侵幽灵防护"""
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
UserStatus = _imp("models_extended").UserStatus
DataBase = _imp("data.data_manager").DataBase
MigrationManager = _imp("data.migration").MigrationManager
ConfigManager = _imp("config_manager").ConfigManager
StorageRingManager = _imp("core.storage_ring_manager").StorageRingManager
CombatManager = _imp("managers.combat_manager").CombatManager
PetManager = _imp("managers.pet_manager").PetManager
PetBreedManager = _imp("managers.pet_breed_manager").PetBreedManager
BrotherhoodManager = _imp("managers.brotherhood_manager").BrotherhoodManager
EscortManager = _imp("managers.escort_manager").EscortManager
TeamRiftManager = _imp("managers.team_rift_manager").TeamRiftManager
DemonInvasionManager = _imp("managers.demon_invasion_manager").DemonInvasionManager


class NewGameplayV31050Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31050.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.pets = PetManager(self.db, self.ring)
        self.breed = PetBreedManager(self.db, self.pets, self.ring)
        self.brotherhood = BrotherhoodManager(self.db)
        self.escort = EscortManager(self.db, CombatManager(), self.ring, self.cm)
        self.team_rift = TeamRiftManager(self.db, self.cm, self.ring)
        self.demon = DemonInvasionManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, items=None, user_name=None):
        p = Player(
            user_id=uid, user_name=user_name or uid, level_index=level,
            gold=gold, experience=exp,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _delete_player(self, uid):
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", (uid,))
        await self.db.conn.commit()

    async def _mk_pet(self, uid, pet_name="火灵狐", level=10, exp=0):
        await self.db.conn.execute(
            "INSERT OR REPLACE INTO player_pets (user_id, pet_name, pet_type, level, exp) "
            "VALUES (?, ?, ?, ?, ?)",
            (uid, pet_name, pet_name, level, exp),
        )
        await self.db.conn.commit()

    async def _prepare_breed_accept(self):
        await self._mk_player(
            "pba_from", gold=100000, items={"洗练石": 2, "强化石": 1}
        )
        await self._mk_player("pba_target", gold=0)
        await self._mk_pet("pba_from", level=10)
        await self._mk_pet("pba_target", level=10)
        now = int(time.time())
        reqs = {
            "pba_from": {
                "from": "pba_from", "from_name": "pba_from",
                "created": now, "expires": now + 600,
            }
        }
        key = self.breed._req_key("pba_target")
        await self.db.ext.set_system_config(key, json.dumps(reqs, ensure_ascii=False))
        stale = await self._fresh("pba_target")
        await self._delete_player("pba_target")
        return stale, key

    # ===== 1. 灵兽繁育接受：幽灵接收者不能消耗发起者资源/清除请求 =====

    async def test_pet_breed_accept_rejects_missing_target_resources(self):
        stale, key = await self._prepare_breed_accept()
        ok, msg = await self.breed.accept_request(stale, "pba_from")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        fresh_from = await self._fresh("pba_from")
        self.assertEqual(fresh_from.gold, 100000, "幽灵接收者不得扣除发起者灵石")
        items = fresh_from.get_storage_ring_items()
        self.assertEqual(items.get("洗练石"), 2)
        self.assertEqual(items.get("强化石"), 1)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertIn("pba_from", after, "幽灵接收者不得消费繁育请求")

    # ===== 2. 灵兽繁育接受：幽灵接收者不写资质/日次数键 =====

    async def test_pet_breed_accept_rejects_missing_target_keys(self):
        stale, _key = await self._prepare_breed_accept()
        ok, msg = await self.breed.accept_request(stale, "pba_from")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(await self.db.ext.get_system_config("pet_breed_pba_from"))
        self.assertIsNone(await self.db.ext.get_system_config("pet_breed_pba_target"))
        day = time.strftime("%Y%m%d")
        self.assertIsNone(
            await self.db.ext.get_system_config(
                self.breed._daily_key("pba_from", day)
            )
        )
        self.assertIsNone(
            await self.db.ext.get_system_config(
                self.breed._daily_key("pba_target", day)
            )
        )

    # ===== 3. 结义退出：幽灵兄弟不能退出/影响结义成员 =====

    async def test_brotherhood_leave_rejects_missing_player(self):
        await self._mk_player("bh_leader")
        await self._mk_player("bh_member")
        now = int(time.time())
        data = {
            "id": "bh105", "name": "桃源义社", "leader": "bh_leader", "yixi": 0,
            "members": {
                "bh_leader": {"name": "bh_leader", "joined": now - 10},
                "bh_member": {"name": "bh_member", "joined": now},
            },
            "created": now,
        }
        data_key = f"{self.brotherhood.DATA_PREFIX}bh105"
        await self.db.ext.set_system_config(data_key, json.dumps(data, ensure_ascii=False))
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bh_leader", "bh105")
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bh_member", "bh105")
        await self.db.ext.set_system_config(f"{self.brotherhood.NAME_PREFIX}桃源义社", "bh105")
        stale = await self._fresh("bh_member")
        await self._delete_player("bh_member")
        ok, msg = await self.brotherhood.leave_brotherhood(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(data_key))
        self.assertIn("bh_member", after.get("members", {}), "幽灵兄弟不得退出结义")
        self.assertEqual(
            await self.db.ext.get_system_config(f"{self.brotherhood.OF_PREFIX}bh_member"),
            "bh105",
        )

    # ===== 4. 结义解散：幽灵大哥不能解散结义 =====

    async def test_brotherhood_disband_rejects_missing_player(self):
        await self._mk_player("bh_dleader")
        await self._mk_player("bh_dmember")
        now = int(time.time())
        data = {
            "id": "bh106", "name": "桃源义社二", "leader": "bh_dleader", "yixi": 0,
            "members": {
                "bh_dleader": {"name": "bh_dleader", "joined": now - 10},
                "bh_dmember": {"name": "bh_dmember", "joined": now},
            },
            "created": now,
        }
        data_key = f"{self.brotherhood.DATA_PREFIX}bh106"
        await self.db.ext.set_system_config(data_key, json.dumps(data, ensure_ascii=False))
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bh_dleader", "bh106")
        await self.db.ext.set_system_config(f"{self.brotherhood.OF_PREFIX}bh_dmember", "bh106")
        await self.db.ext.set_system_config(f"{self.brotherhood.NAME_PREFIX}桃源义社二", "bh106")
        stale = await self._fresh("bh_dleader")
        await self._delete_player("bh_dleader")
        ok, msg = await self.brotherhood.disband_brotherhood(stale, confirm=True)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNotNone(
            await self.db.ext.get_system_config(data_key), "幽灵大哥不得解散结义"
        )
        self.assertEqual(
            await self.db.ext.get_system_config(f"{self.brotherhood.OF_PREFIX}bh_dmember"),
            "bh106",
        )

    # ===== 5. 押镖接镖：幽灵玩家不能占用押镖状态 =====

    async def test_escort_start_rejects_missing_player(self):
        await self._mk_player("esc_ghost", level=5)
        stale = await self._fresh("esc_ghost")
        await self._delete_player("esc_ghost")
        ok, msg, extra = await self.escort.start_escort(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertEqual(extra, {})
        self.assertIsNone(await self.db.ext.get_user_cd("esc_ghost"))

    # ===== 6. 押镖放弃：幽灵玩家不能清除押镖状态/写冷却 =====

    async def test_escort_quit_rejects_missing_player(self):
        await self._mk_player("esc_quit_ghost", level=5)
        player = await self._fresh("esc_quit_ghost")
        ok, msg, _extra = await self.escort.start_escort(player)
        self.assertTrue(ok, msg)
        stale = await self._fresh("esc_quit_ghost")
        await self._delete_player("esc_quit_ghost")
        ok, msg = await self.escort.quit_escort(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        cd = await self.db.ext.get_user_cd("esc_quit_ghost")
        self.assertIsNotNone(cd)
        self.assertEqual(cd.type, UserStatus.DELIVERING, "幽灵玩家不得清除押镖状态")
        self.assertIsNone(await self.db.ext.get_system_config("escort_cd_esc_quit_ghost"))

    # ===== 7. 组队秘境离开：幽灵队员不能离队/改变队伍 =====

    async def test_team_rift_leave_rejects_missing_player(self):
        await self._mk_player("tr_leader")
        await self._mk_player("tr_member")
        team = {
            "id": "t105", "leader": "tr_leader", "rift_id": 1,
            "rift_name": "青云秘境", "rift_level": 1,
            "members": {
                "tr_leader": {"name": "tr_leader", "joined": 1},
                "tr_member": {"name": "tr_member", "joined": 2},
            },
            "created": int(time.time()),
        }
        team_key = self.team_rift._team_key("t105")
        await self.db.ext.set_system_config(team_key, json.dumps(team, ensure_ascii=False))
        await self.db.ext.set_system_config(self.team_rift._of_key("tr_leader"), "t105")
        await self.db.ext.set_system_config(self.team_rift._of_key("tr_member"), "t105")
        stale = await self._fresh("tr_member")
        await self._delete_player("tr_member")
        ok, msg = await self.team_rift.leave_team(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(team_key))
        self.assertIn("tr_member", after.get("members", {}), "幽灵队员不得离开队伍")
        self.assertEqual(
            await self.db.ext.get_system_config(self.team_rift._of_key("tr_member")), "t105"
        )

    # ===== 8. 组队秘境解散：幽灵队长不能解散队伍 =====

    async def test_team_rift_disband_rejects_missing_player(self):
        await self._mk_player("tr_dleader")
        await self._mk_player("tr_dmember")
        team = {
            "id": "t106", "leader": "tr_dleader", "rift_id": 1,
            "rift_name": "青云秘境", "rift_level": 1,
            "members": {
                "tr_dleader": {"name": "tr_dleader", "joined": 1},
                "tr_dmember": {"name": "tr_dmember", "joined": 2},
            },
            "created": int(time.time()),
        }
        team_key = self.team_rift._team_key("t106")
        await self.db.ext.set_system_config(team_key, json.dumps(team, ensure_ascii=False))
        await self.db.ext.set_system_config(self.team_rift._of_key("tr_dleader"), "t106")
        await self.db.ext.set_system_config(self.team_rift._of_key("tr_dmember"), "t106")
        stale = await self._fresh("tr_dleader")
        await self._delete_player("tr_dleader")
        ok, msg = await self.team_rift.disband_team(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNotNone(await self.db.ext.get_system_config(team_key), "幽灵队长不得解散队伍")
        self.assertEqual(
            await self.db.ext.get_system_config(self.team_rift._of_key("tr_dmember")), "t106"
        )

    # ===== 9. 天魔入侵结束：仅幽灵天魔时不虚报潜伏人数 =====

    async def test_demon_end_invasion_ghost_only_no_fake_demon(self):
        await self._mk_player("di_real1", gold=0)
        await self.db.ext.set_system_config("demon_invasion_active", "1")
        await self.db.ext.set_system_config("demon_invasion_list", json.dumps(["di_ghost"]))
        ok, msg = await self.demon.end_invasion()
        self.assertTrue(ok, msg)
        self.assertNotIn("共 1 人", msg, "幽灵天魔不应计入潜伏人数")
        self.assertIn("正道", msg)
        self.assertEqual((await self._fresh("di_real1")).gold, 5000)
        self.assertEqual(await self.db.ext.get_system_config("demon_invasion_active"), "0")
        self.assertEqual(await self.db.ext.get_system_config("demon_invasion_list"), "[]")

    # ===== 10. 天魔入侵结束：混合名单仅统计真实天魔 =====

    async def test_demon_end_invasion_counts_only_real_demons(self):
        await self._mk_player("di_real_demon", gold=0)
        await self._mk_player("di_other", gold=0)
        await self.db.ext.set_system_config("demon_invasion_active", "1")
        await self.db.ext.set_system_config(
            "demon_invasion_list", json.dumps(["di_ghost", "di_real_demon"])
        )
        ok, msg = await self.demon.end_invasion()
        self.assertTrue(ok, msg)
        self.assertIn("共 1 人", msg)
        self.assertNotIn("共 2 人", msg)
        self.assertEqual((await self._fresh("di_real_demon")).gold, 50000)
        self.assertEqual((await self._fresh("di_other")).gold, 5000)


if __name__ == "__main__":
    unittest.main()
