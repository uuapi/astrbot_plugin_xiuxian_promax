# tests/test_new_gameplay_v3_104_0.py
"""v3.104.0 玩法深化与修正（第四十二批）：灵兽放生/吞噬、灵兽繁育、斗法台、世界Boss、魔潮幽灵数据防护"""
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
TournamentManager = _imp("managers.tournament_manager").TournamentManager
WorldBossManager = _imp("managers.world_boss_manager").WorldBossManager
CalamityManager = _imp("managers.calamity_manager").CalamityManager


class NewGameplayV31040Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31040.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.pets = PetManager(self.db, self.ring)
        self.breed = PetBreedManager(self.db, self.pets, self.ring)
        self.tournament = TournamentManager(self.db, self.cm)
        self.world_boss = WorldBossManager(self.db, self.cm, self.ring)
        self.calamity = CalamityManager(self.db)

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

    async def _mk_pet(self, uid, pet_name="火灵狐", level=5, exp=0):
        await self.db.conn.execute(
            "INSERT OR REPLACE INTO player_pets (user_id, pet_name, pet_type, level, exp) "
            "VALUES (?, ?, ?, ?, ?)",
            (uid, pet_name, pet_name, level, exp),
        )
        await self.db.conn.commit()

    async def _mk_boss(self):
        now = int(time.time())
        cur = await self.db.conn.execute(
            "INSERT INTO world_boss (boss_name, boss_level, max_hp, current_hp, atk, defense, "
            "spawn_time, expire_time, status) VALUES (?, 2, 1000, 0, 50, 50, ?, ?, 2)",
            ("测试魔龙", now, now + 3600),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _mk_damage(self, boss_id, uid, damage):
        await self.db.conn.execute(
            "INSERT INTO world_boss_damage (boss_id, user_id, total_damage, attack_count, last_attack_time) "
            "VALUES (?, ?, ?, 1, ?)",
            (boss_id, uid, damage, int(time.time())),
        )
        await self.db.conn.commit()

    # ===== 1. 灵兽放生：幽灵玩家不能删除灵兽/清理状态 =====

    async def test_pet_release_rejects_missing_player(self):
        await self._mk_player("pet_release_ghost")
        await self._mk_pet("pet_release_ghost")
        stale = await self._fresh("pet_release_ghost")
        await self._delete_player("pet_release_ghost")
        ok, msg = await self.pets.release_pet(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNotNone(
            await self.pets.get_pet("pet_release_ghost"),
            "幽灵玩家放生不得删除灵兽记录",
        )

    # ===== 2. 灵兽吞噬：幽灵玩家不能删除灵兽/虚报返还 =====

    async def test_pet_devour_rejects_missing_player(self):
        await self._mk_player("pet_devour_ghost", gold=0, exp=0)
        await self._mk_pet("pet_devour_ghost", level=10)
        stale = await self._fresh("pet_devour_ghost")
        await self._delete_player("pet_devour_ghost")
        ok, msg = await self.pets.devour_pet(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNotNone(
            await self.pets.get_pet("pet_devour_ghost"),
            "幽灵玩家吞噬不得删除灵兽记录",
        )
        self.assertEqual(stale.gold, 0)

    # ===== 3. 灵兽繁育取消：幽灵发起者不能撤回请求 =====

    async def test_pet_breed_cancel_rejects_missing_player(self):
        await self._mk_player("pb_cancel_from")
        await self._mk_player("pb_cancel_target")
        stale = await self._fresh("pb_cancel_from")
        now = int(time.time())
        reqs = {
            "pb_cancel_from": {
                "from": "pb_cancel_from", "from_name": "pb_cancel_from",
                "created": now, "expires": now + 600,
            }
        }
        key = self.breed._req_key("pb_cancel_target")
        await self.db.ext.set_system_config(key, json.dumps(reqs, ensure_ascii=False))
        await self._delete_player("pb_cancel_from")
        ok, msg = await self.breed.cancel_request(stale, "pb_cancel_target")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertIn("pb_cancel_from", after, "幽灵发起者不得撤回繁育请求")

    # ===== 4. 灵兽繁育拒绝：幽灵接收者不能拒绝请求 =====

    async def test_pet_breed_reject_rejects_missing_player(self):
        await self._mk_player("pb_reject_from")
        await self._mk_player("pb_reject_target")
        stale = await self._fresh("pb_reject_target")
        now = int(time.time())
        reqs = {
            "pb_reject_from": {
                "from": "pb_reject_from", "from_name": "pb_reject_from",
                "created": now, "expires": now + 600,
            }
        }
        key = self.breed._req_key("pb_reject_target")
        await self.db.ext.set_system_config(key, json.dumps(reqs, ensure_ascii=False))
        await self._delete_player("pb_reject_target")
        ok, msg = await self.breed.reject_request(stale, "pb_reject_from")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertIn("pb_reject_from", after, "幽灵接收者不得拒绝繁育请求")

    # ===== 5. 斗法台开赛：幽灵报名不计入人数，真实报名者退费 =====

    async def test_tournament_run_ignores_ghost_signup(self):
        await self._mk_player("tn_real", gold=10000)
        await self._mk_player("tn_ghost", gold=10000)
        with patch.object(TournamentManager, "_weekday", return_value=0):
            real = await self._fresh("tn_real")
            ghost = await self._fresh("tn_ghost")
            ok1, msg1 = await self.tournament.signup(real)
            ok2, msg2 = await self.tournament.signup(ghost)
        self.assertTrue(ok1, msg1)
        self.assertTrue(ok2, msg2)
        await self._delete_player("tn_ghost")
        with patch.object(TournamentManager, "_weekday", return_value=4):
            summary = await self.tournament.run()
        self.assertIn("报名不足 2 人", summary)
        fresh_real = await self._fresh("tn_real")
        self.assertEqual(fresh_real.gold, 10000, "幽灵报名被剔除后真实报名者应全额退费")
        state = await self.tournament._load_state()
        self.assertEqual(state.get("phase"), "done")
        self.assertFalse(state.get("champion"))

    # ===== 6. 斗法台不足人数结算：幽灵报名不占名额，真实报名者退费 =====

    async def test_tournament_settle_signup_only_filters_ghost(self):
        await self._mk_player("tn_sole_real", gold=0)
        key = self.tournament._week_key()
        state = {
            "phase": "signup",
            "players": ["tn_sole_real", "tn_missing_ghost"],
            "champion": None, "log": [],
        }
        await self.db.ext.set_system_config(key, json.dumps(state, ensure_ascii=False))
        summary = await self.tournament._settle_signup_only()
        self.assertIn("报名不足 2 人", summary)
        fresh = await self._fresh("tn_sole_real")
        self.assertEqual(fresh.gold, self.tournament.ENTRY_FEE, "唯一真实报名者应退回报名费")
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after.get("phase"), "done")
        self.assertEqual(after.get("players"), [])

    # ===== 7. 世界Boss结算：幽灵伤害不占名次，真实玩家奖励不降档 =====

    async def test_world_boss_settle_skips_ghost_rank(self):
        for uid in ("wb_r1", "wb_r2", "wb_r3", "wb_r4"):
            await self._mk_player(uid, gold=0)
        boss_id = await self._mk_boss()
        await self._mk_damage(boss_id, "wb_ghost_high", 100000)
        await self._mk_damage(boss_id, "wb_r1", 50000)
        await self._mk_damage(boss_id, "wb_r2", 40000)
        await self._mk_damage(boss_id, "wb_r3", 30000)
        await self._mk_damage(boss_id, "wb_r4", 20000)
        msg = await self.world_boss.settle_boss_kill(boss_id, "wb_r1")
        self.assertNotIn("wb_ghost_high", msg)
        fresh_r3 = await self._fresh("wb_r3")
        self.assertEqual(fresh_r3.gold, 8000, "幽灵占位剔除后真实第三名应获主力奖")
        self.assertEqual(
            json.loads(fresh_r3.storage_ring_items).get("洗练石"), 1,
            "真实第三名应获主力洗练石",
        )
        self.assertEqual((await self._fresh("wb_r4")).gold, 2000)
        self.assertIn("🏆 1. 【灭世魔神】wb_r1", msg)
        self.assertIn("🥇 2. ", msg)

    # ===== 8. 世界Boss结算：尾刀者名次不被幽灵伤害抬高 =====

    async def test_world_boss_settle_killer_rank_ignores_ghost(self):
        for uid in ("wb_k1", "wb_k2", "wb_k3", "wb_k4"):
            await self._mk_player(uid, gold=0)
        boss_id = await self._mk_boss()
        await self._mk_damage(boss_id, "wb_ghost_top", 100000)
        await self._mk_damage(boss_id, "wb_k1", 50000)
        await self._mk_damage(boss_id, "wb_k2", 40000)
        await self._mk_damage(boss_id, "wb_k3", 30000)
        await self._mk_damage(boss_id, "wb_k4", 20000)
        msg = await self.world_boss.settle_boss_kill(boss_id, "wb_k4")
        self.assertIn("🏆 4. 【灭世魔神】wb_k4", msg)
        self.assertNotIn("🏆 5.", msg)
        self.assertEqual((await self._fresh("wb_k4")).gold, 20000)

    # ===== 9. 魔潮结算：幽灵贡献不计入义士人数/不写庇佑键 =====

    async def test_calamity_settle_ignores_ghost_contributor(self):
        await self._mk_player("cl_real", gold=0)
        await self.db.ext.set_system_config(self.calamity.KEY_ACTIVE, "1")
        await self.db.ext.set_system_config("tide_contrib_cl_real", "1000")
        await self.db.ext.set_system_config("tide_contrib_cl_ghost", "500")
        ok, msg = await self.calamity._settle_success()
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("cl_real")).gold, 3150)
        self.assertIn("1 位义士", msg)
        self.assertNotIn("2 位义士", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config("tide_bless_cl_ghost"),
            "幽灵贡献者不应写入天道庇佑键",
        )
        self.assertIsNone(await self.db.ext.get_system_config("tide_contrib_cl_ghost"))

    # ===== 10. 魔潮结算：仅幽灵贡献时不虚报义士与庇佑 =====

    async def test_calamity_settle_only_ghost_no_bonus_note(self):
        await self.db.ext.set_system_config(self.calamity.KEY_ACTIVE, "1")
        await self.db.ext.set_system_config("tide_contrib_cl_only_ghost", "500")
        ok, msg = await self.calamity._settle_success()
        self.assertTrue(ok, msg)
        self.assertNotIn("位义士", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config("tide_bless_cl_only_ghost")
        )
        self.assertIsNone(
            await self.db.ext.get_system_config("tide_contrib_cl_only_ghost")
        )


if __name__ == "__main__":
    unittest.main()
