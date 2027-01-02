# tests/test_new_gameplay_v3_108_0.py
"""v3.108.0 玩法深化与修正（第四十六批）：炼丹火候开始、灵眼释放、仙灵解除、灵脉零成员结算、渡劫观礼下注幽灵防护"""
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
AlchemyManager = _imp("managers.alchemy_manager").AlchemyManager
SpiritEyeManager = _imp("managers.spirit_eye_manager").SpiritEyeManager
SocialManager = _imp("managers.social_manager").SocialManager
StrongholdManager = _imp("managers.stronghold_manager").StrongholdManager
TribulationBetManager = _imp("managers.tribulation_bet").TribulationBetManager


class NewGameplayV31080Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31080.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.alchemy = AlchemyManager(self.db, self.cm, self.ring)
        self.eyes = SpiritEyeManager(self.db)
        self.social = SocialManager(self.db, self.ring)
        self.stronghold = StrongholdManager(self.db)
        self.tribbet = TribulationBetManager(self.db)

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

    async def _mk_sect(self, name, owner):
        cur = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, 0, 0, 100, '0', '0', 0, '{}')",
            (name, owner),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    # ===== 1. 炼丹火候开始：幽灵玩家不能创建火候状态 =====

    async def test_alchemy_start_fire_control_rejects_missing_player(self):
        await self._mk_player("al_fire_ghost")
        await self._delete_player("al_fire_ghost")
        key = self.alchemy.FIRE_STATE_PREFIX + "al_fire_ghost"
        ok, msg = await self.alchemy.start_fire_control("al_fire_ghost", 1, "炼气丹")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(
            await self.db.ext.get_system_config(key),
            "幽灵玩家不得创建炼丹火候状态",
        )

    # ===== 2. 炼丹火候开始：幽灵玩家不能覆盖既有火候状态 =====

    async def test_alchemy_start_fire_control_ghost_preserves_existing_state(self):
        await self._mk_player("al_fire_ghost2")
        key = self.alchemy.FIRE_STATE_PREFIX + "al_fire_ghost2"
        old_state = {
            "pill_id": 1, "recipe": "炼气丹",
            "expire": int(time.time()) + 180, "choice": "3",
        }
        await self.db.ext.set_system_config(key, json.dumps(old_state, ensure_ascii=False))
        await self._delete_player("al_fire_ghost2")
        ok, msg = await self.alchemy.start_fire_control("al_fire_ghost2", 2, "筑基丹")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after.get("pill_id"), 1, "幽灵玩家不得覆盖既有火候丹方")
        self.assertEqual(after.get("recipe"), "炼气丹")
        self.assertEqual(after.get("choice"), "3")

    # ===== 3. 灵眼释放：幽灵玩家不能释放已占灵眼 =====

    async def test_spirit_eye_release_rejects_missing_owner_and_keeps_eye(self):
        await self._mk_player("se_ghost")
        ok, _ = await self.eyes.spawn_spirit_eye()
        self.assertTrue(ok)
        async with self.db.conn.execute("SELECT eye_id FROM spirit_eyes LIMIT 1") as cur:
            eye_id = (await cur.fetchone())[0]
        ok, msg = await self.eyes.claim_spirit_eye(await self._fresh("se_ghost"), eye_id)
        self.assertTrue(ok, msg)
        await self._delete_player("se_ghost")
        ok, msg = await self.eyes.release_spirit_eye("se_ghost")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT owner_id FROM spirit_eyes WHERE eye_id = ?", (eye_id,)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], "se_ghost", "幽灵玩家不得释放灵眼")

    # ===== 4. 灵眼释放：幽灵玩家无灵眼时也返回玩家不存在 =====

    async def test_spirit_eye_release_ghost_without_eye_message(self):
        await self._mk_player("se_ghost2")
        await self._delete_player("se_ghost2")
        ok, msg = await self.eyes.release_spirit_eye("se_ghost2")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)

    # ===== 5. 仙灵解除：幽灵玩家不能解除仙灵道侣关系 =====

    async def test_social_break_companion_rejects_missing_player(self):
        stale = await self._mk_player("sc_ghost")
        await self.db.conn.execute(
            "INSERT INTO npc_partners (user_id, npc_id, bond, daily_time, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("sc_ghost", "青璃", 5, 0, int(time.time())),
        )
        await self.db.conn.commit()
        await self._delete_player("sc_ghost")
        ok, msg = await self.social.break_companion(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM npc_partners WHERE user_id = ?", ("sc_ghost",)
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 1, "幽灵玩家不得解除仙灵道侣")

    # ===== 6. 仙灵解除：幽灵玩家无道侣时也返回玩家不存在 =====

    async def test_social_break_companion_ghost_without_companion_message(self):
        stale = await self._mk_player("sc_ghost2")
        await self._delete_player("sc_ghost2")
        ok, msg = await self.social.break_companion(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)

    # ===== 7. 灵脉周结算：零成员宗门不虚报全宗发奖 =====

    async def test_stronghold_weekly_settle_zero_member_sect_message(self):
        sid = await self._mk_sect("空壳宗", "ghost_owner")
        old_week = "2020W02"
        data = self.stronghold._fresh_data(old_week)
        data["spots"]["1"] = {"occupant": sid, "score": 5000, "scores": {str(sid): 5000}}
        await self.db.ext.set_system_config(
            self.stronghold._data_key(old_week), json.dumps(data, ensure_ascii=False)
        )
        summary = await self.stronghold.weekly_settle()
        self.assertIn("已无成员", summary)
        self.assertIn("无人领取奖励", summary)
        self.assertNotIn("全宗 0 人", summary, "零成员宗门不应虚报全宗 0 人领奖")

    # ===== 8. 灵脉周结算：零成员宗门跳过发奖，正常宗门照常领奖 =====

    async def test_stronghold_weekly_settle_mixed_zero_member_and_active_sect(self):
        sid_empty = await self._mk_sect("空壳宗", "ghost_owner2")
        sid_active = await self._mk_sect("实心宗", "act_owner")
        await self._mk_player("act_member", gold=0, exp=0, sect_id=sid_active)
        old_week = "2020W02"
        data = self.stronghold._fresh_data(old_week)
        data["spots"]["1"] = {"occupant": sid_empty, "score": 1000, "scores": {str(sid_empty): 1000}}
        data["spots"]["2"] = {"occupant": sid_active, "score": 3000, "scores": {str(sid_active): 3000}}
        await self.db.ext.set_system_config(
            self.stronghold._data_key(old_week), json.dumps(data, ensure_ascii=False)
        )
        summary = await self.stronghold.weekly_settle()
        self.assertIn("已无成员", summary)
        self.assertIn("无人领取奖励", summary)
        self.assertIn("全宗 1 人各得", summary)
        member = await self._fresh("act_member")
        self.assertEqual(member.gold, 5000)
        self.assertEqual(member.experience, 20000)

    # ===== 9. 渡劫观礼下注：幽灵玩家不能下注 =====

    async def test_tribulation_bet_place_bet_rejects_missing_player(self):
        target = await self._mk_player("tb_target2", gold=0, level=31)
        better = await self._mk_player("tb_ghost_better", gold=5000)
        self.assertTrue(await self.tribbet.open_pool(target, 0.5, True))
        stale = await self._fresh("tb_ghost_better")
        await self._delete_player("tb_ghost_better")
        ok, msg = await self.tribbet.place_bet(stale, 1000, "success")
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        pool = await self.tribbet._load_pool("tb_target2")
        self.assertEqual(pool.get("bets"), {}, "幽灵玩家不得写入注单")
        self.assertEqual(better.gold, 5000)

    # ===== 10. 渡劫观礼下注：幽灵尝试失败后真实玩家仍可正常下注 =====

    async def test_tribulation_bet_ghost_attempt_does_not_pollute_pool(self):
        target = await self._mk_player("tb_target3", gold=0, level=31)
        await self._mk_player("tb_ghost_better2", gold=5000)
        real = await self._mk_player("tb_real_better", gold=5000)
        self.assertTrue(await self.tribbet.open_pool(target, 0.5, True))
        stale = await self._fresh("tb_ghost_better2")
        await self._delete_player("tb_ghost_better2")
        ok_g, msg_g = await self.tribbet.place_bet(stale, 1000, "success")
        self.assertFalse(ok_g)
        self.assertIn("玩家数据不存在", msg_g)
        ok_r, msg_r = await self.tribbet.place_bet(real, 1000, "success")
        self.assertTrue(ok_r, msg_r)
        pool = await self.tribbet._load_pool("tb_target3")
        self.assertIn("tb_real_better", pool.get("bets") or {})
        self.assertNotIn("tb_ghost_better2", pool.get("bets") or {})
        self.assertEqual((await self._fresh("tb_real_better")).gold, 4000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
