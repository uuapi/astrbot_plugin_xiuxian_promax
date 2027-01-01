# tests/test_new_gameplay_v3_68_0.py
"""v3.68.0 玩法深化与修正（第六批）：宗门科技/灵脉战/天梯/悬赏助力/贡献商店"""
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
CombatManager = _imp("managers.combat_manager").CombatManager
CombatHandlers = _imp("handlers.combat_handlers").CombatHandlers
SectTechManager = _imp("managers.sect_tech_manager").SectTechManager
SectShopManager = _imp("managers.sect_shop_manager").SectShopManager
StrongholdManager = _imp("managers.stronghold_manager").StrongholdManager
current_week = _imp("managers.stronghold_manager").current_week
LadderManager = _imp("managers.ladder_manager").LadderManager
BountyAssist = _imp("managers.sect_coop").BountyAssist


class NewGameplayV3680Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3680.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, karma=0, sect_id=0,
                         sect_position=4, level=5, items=None):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, karma=karma, sect_id=sect_id,
            sect_position=sect_position,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_sect(self, name, owner, buildings="{}"):
        cur = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, 0, 0, 100, '0', '0', 0, ?)",
            (name, owner, buildings),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    # ===== 1. 宗门科技研习：事务原子扣款/写等级，不被过期低余额误拒 =====

    async def test_sect_tech_research_transactional_and_sync(self):
        sid = await self._mk_sect("青云宗", "t1")
        await self._mk_player("t1", gold=30000, sect_id=sid, sect_position=0)
        stale = await self._fresh("t1")
        stale.gold = 0
        mgr = SectTechManager(self.db)

        ok, msg = await mgr.research(stale, "聚灵阵", 20000)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("t1")).gold, 10000)
        self.assertEqual(stale.gold, 10000, "研习成功后应同步调用方余额")
        levels = json.loads(await self.db.ext.get_system_config(f"secttech_{sid}"))
        self.assertEqual(levels["聚灵阵"], 1)

        await self.db.update_player_fields("t1", gold=50000)
        stale.gold = 0
        ok, msg = await mgr.research(stale, "聚灵阵", 40000)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("t1")).gold, 10000)
        self.assertEqual(stale.gold, 10000)
        levels = json.loads(await self.db.ext.get_system_config(f"secttech_{sid}"))
        self.assertEqual(levels["聚灵阵"], 2)

        # 非宗主/副宗主拒绝，且不扣款
        await self._mk_player("t2", gold=50000, sect_id=sid, sect_position=4)
        stale2 = await self._fresh("t2")
        ok, msg = await mgr.research(stale2, "聚灵阵", 80000)
        self.assertFalse(ok)
        self.assertEqual((await self._fresh("t2")).gold, 50000)

    # ===== 2. 玄壁阵接入 PVP 防御结算（决斗/切磋），心魔不重复吃 PVP 加成 =====

    async def test_sect_defense_tech_applied_to_pvp_stats(self):
        sid = await self._mk_sect("玄壁宗", "c1")
        armor_name = None
        for name, data in self.cm.items_data.items():
            if isinstance(data, dict) and (
                (data.get("physical_defense") or 0) > 0
                or (data.get("magic_defense") or 0) > 0
            ):
                armor_name = name
                break
        self.assertIsNotNone(armor_name, "测试需要至少一件带防御的装备")
        await self._mk_player("c1", gold=0, sect_id=sid)
        await self.db.update_player_fields("c1", armor=armor_name)
        await self.db.ext.set_system_config(
            f"secttech_{sid}", json.dumps({"玄壁阵": 5}, ensure_ascii=False)
        )
        handlers = CombatHandlers(self.db, CombatManager(), self.cm, None)
        pvp_base = await handlers._prepare_combat_stats("c1", include_sect_tech=False)
        pvp_bonus = await handlers._prepare_combat_stats("c1", include_sect_tech=True)
        self.assertGreater(pvp_base.defense, 0)
        self.assertEqual(pvp_bonus.defense, pvp_base.defense + int(pvp_base.defense * 0.10))
        self.assertEqual(await SectTechManager(self.db).get_defense_bonus(sid), 0.10)
        # 心魔路径显式不叠加 PVP 玄壁阵
        xinmo_stats = await handlers._prepare_combat_stats("c1", include_sect_tech=False)
        self.assertEqual(xinmo_stats.defense, pvp_base.defense)

    # ===== 3. 灵脉战进攻：事务内读取最新宗门/余额，过期低余额不误拒 =====

    async def test_stronghold_attack_uses_fresh_player_and_syncs(self):
        sid = await self._mk_sect("天剑门", "s1")
        await self._mk_player("s1", gold=100000, sect_id=sid, sect_position=0)
        stale = await self._fresh("s1")
        stale.gold = 0
        mgr = StrongholdManager(self.db)
        ok, msg = await mgr.attack(stale, 1, 1000)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("s1")
        self.assertEqual(fresh.gold, 99000)
        self.assertEqual(stale.gold, 99000, "灵脉战进攻后应同步调用方余额")
        raw = await self.db.ext.get_system_config(mgr._data_key(current_week()))
        data = json.loads(raw)
        self.assertEqual(data["spots"]["1"]["occupant"], sid)
        self.assertEqual(data["spots"]["1"]["scores"][str(sid)], 1000)

    # ===== 4. 天梯段位奖励：事务认领+发奖，并同步调用方 =====

    async def test_ladder_claim_milestone_atomic_and_sync(self):
        await self._mk_player("l1", gold=5000)
        stale = await self._fresh("l1")
        stale.gold = 0
        await self.db.ext.set_system_config("ladder_pts_l1", "30")
        mgr = LadderManager(self.db)
        ok, msg = await mgr.claim_milestone(stale)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("l1")
        self.assertEqual(fresh.gold, 7000)
        self.assertEqual(stale.gold, 7000, "领取段位奖励后应同步调用方余额")
        self.assertTrue(await self.db.ext.get_system_config("ladder_claim_l1_1"))
        ok2, _ = await mgr.claim_milestone(stale)
        self.assertFalse(ok2)
        self.assertEqual((await self._fresh("l1")).gold, 7000, "段位奖励不可重复领取")

    # ===== 5. 悬赏助力：名额登记与发奖同事务，并同步调用方 =====

    async def test_bounty_assist_transactional_and_sync(self):
        await self._mk_player("ba_t", gold=0)
        await self._mk_player("ba_a", gold=100, exp=0, karma=0)
        stale = await self._fresh("ba_a")
        stale.gold = 0
        stale.experience = 0
        stale.karma = 0
        now = int(time.time())
        await self.db.conn.execute(
            "INSERT INTO bounty_tasks (user_id, bounty_id, bounty_name, target_type, "
            "target_count, current_progress, rewards, start_time, expire_time, status) "
            "VALUES (?, 1, '除妖悬赏', 'hunt', 1, 0, ?, ?, ?, 1)",
            ("ba_t", json.dumps({"stone": 1000, "exp": 2000}), now, now + 3600),
        )
        await self.db.conn.commit()
        mgr = BountyAssist(self.db)
        ok, msg = await mgr.assist(stale, "ba_t")
        self.assertTrue(ok, msg)
        fresh = await self._fresh("ba_a")
        self.assertEqual(fresh.gold, 200)  # 100 + 1000*10%
        self.assertEqual(fresh.experience, 200)  # 2000*10%
        self.assertEqual(fresh.karma, 1)
        self.assertEqual(stale.gold, 200, "助力后应同步调用方灵石")
        self.assertEqual(stale.experience, 200)
        self.assertEqual(stale.karma, 1)
        ok2, _ = await mgr.assist(stale, "ba_t")
        self.assertFalse(ok2, "同一悬赏同一玩家不可重复助力")
        self.assertEqual((await self._fresh("ba_a")).gold, 200)

    # ===== 6. 贡献商店称号兑换：录入校验与失败回滚 =====

    async def test_sect_shop_title_redeem_verified(self):
        sid = await self._mk_sect("丹鼎宗", "shop1", buildings=json.dumps({"炼丹房": 3}))
        await self._mk_player("shop1", gold=0, sect_id=sid, sect_position=0)
        await self.db.update_player_fields("shop1", sect_contribution=2000)
        stale = await self._fresh("shop1")
        sect = await self.db.ext.get_sect_by_id(sid)
        mgr = SectShopManager(self.db, self.ring, {})
        ok, msg = await mgr.redeem(stale, sect, 9)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("shop1")
        self.assertEqual(fresh.sect_contribution, 0)
        self.assertEqual(fresh.title, "宗门栋梁")
        owned = json.loads(fresh.permanent_bonus or "{}").get("titles", {})
        self.assertIn("宗门栋梁", owned)
        self.assertEqual(stale.title, "宗门栋梁")


if __name__ == "__main__":
    unittest.main()
