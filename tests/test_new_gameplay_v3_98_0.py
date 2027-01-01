# tests/test_new_gameplay_v3_98_0.py
"""v3.98.0 玩法深化与修正（第三十六批）：大比切磋完整属性与单事务 · 储物戒提交边界与升级事务 · 传承PK传承转移与完整属性"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
SectManager = _imp("managers.sect_manager").SectManager
ImpartPkManager = _imp("managers.impart_pk_manager").ImpartPkManager
SectHandlers = _imp("handlers.sect_handlers").SectHandlers


class FakeEvent:
    def __init__(self, uid, text=""):
        self._uid = str(uid)
        self.message_str = text
        self.replies = []
        self.message_obj = SimpleNamespace(message_str=text, message=[])

    def get_sender_id(self):
        return self._uid

    def get_self_id(self):
        return "bot"

    def get_sender_name(self):
        return self._uid

    def get_message_str(self):
        return self.message_str

    def plain_result(self, msg):
        self.replies.append(str(msg))
        return str(msg)


class NewGameplayV3980Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3980.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.combat = CombatManager()
        self.sect_mgr = SectManager(self.db, self.cm)
        self.sect_handlers = SectHandlers(self.db, self.sect_mgr, self.cm)
        self.impart = ImpartPkManager(self.db, self.combat)
        self.impart.config_manager = self.cm
        self.impart.storage_ring_mgr = self.ring

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(
        self, uid, gold=0, exp=0, level=5, sect_id=0, items=None,
        weapon="", main_technique="", permanent_bonus="{}",
    ):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, sect_id=sect_id, weapon=weapon,
            main_technique=main_technique, permanent_bonus=permanent_bonus,
            physical_damage=0, magic_damage=0, physical_defense=0,
            magic_defense=0,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        await self.db.update_player_fields(
            uid, gold=gold, experience=exp, level_index=level, hp=1000,
            sect_id=sect_id, weapon=weapon, main_technique=main_technique,
            permanent_bonus=permanent_bonus, physical_damage=0,
            magic_damage=0, physical_defense=0, magic_defense=0,
        )
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_sect(self, name="青云宗", owner="10001"):
        cursor = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, 0, 0, 0, '0', '0', 0, '{}')",
            (name, owner),
        )
        await self.db.conn.commit()
        return cursor.lastrowid

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=10):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, ?, 0)",
            (uid, pet_name, pet_type, level),
        )
        await self.db.conn.commit()

    async def _mk_impart(self, uid, atk_per=0.0):
        await self.db.ext.create_impart_info(uid)
        await self.db.conn.execute(
            "UPDATE impart_info SET impart_atk_per = ? WHERE user_id = ?", (atk_per, uid)
        )
        await self.db.conn.commit()

    async def _run_sect_battle(self, event, target):
        async for _ in self.sect_handlers.handle_sect_battle(event, target):
            pass

    # ===== 1. 大比切磋：完整战斗属性 + 胜者/败者奖励同事务 =====

    async def test_sect_battle_uses_full_stats_and_settles_atomically(self):
        sid = await self._mk_sect()
        await self._mk_player(
            "10001", exp=2000, sect_id=sid, weapon="青铜剑",
            permanent_bonus=json.dumps({"titles": {"初露锋芒": 1.0}}, ensure_ascii=False),
        )
        await self._mk_player("10002", exp=1000, sect_id=sid)
        await self._mk_pet("10001", level=10)
        await self.db.ext.set_system_config("sect_battle_active", "1")

        captured = {}

        def fake_balanced(cls, p1, p2):
            captured["p1"] = p1
            captured["p2"] = p2
            return {"winner": "10001", "combat_log": ["测试战斗"]}

        event = FakeEvent("10001", "大比切磋 10002")
        with patch.object(CombatManager, "player_vs_player_balanced", new=classmethod(fake_balanced)):
            await self._run_sect_battle(event, "10002")

        self.assertTrue(event.replies)
        p1 = captured["p1"]
        p2 = captured["p2"]
        # 基础 200 + 青铜剑固定攻 15 + 称号「初露锋芒」攻 10
        self.assertEqual(p1.atk, 225, "大比切磋必须计入装备固定攻击与称号攻击")
        self.assertEqual(p1.defense, 3, "大比切磋必须计入装备固定防御")
        self.assertAlmostEqual(p1.effects.get("crit_rate", 0), 10.0, places=6,
                               msg="大比切磋必须计入灵兽战斗特效")
        self.assertEqual(p2.atk, 100)

        fresh_a = await self._fresh("10001")
        fresh_d = await self._fresh("10002")
        self.assertEqual(fresh_a.sect_contribution, 100)
        self.assertEqual(fresh_d.sect_contribution, 20)
        self.assertEqual(await self.db.ext.syscfg_get_number(f"sect_score_{sid}"), 12)
        self.assertIn("初露锋芒", json.loads(fresh_a.permanent_bonus).get("titles", {}))
        today = time.strftime("%Y%m%d")
        self.assertEqual(
            await self.db.ext.get_system_config(f"sect_battle_daily_10001_{today}"), "1"
        )
        self.assertIsNotNone(await self.db.ext.get_system_config("sect_battle_cd_10001"))

    # ===== 2. 大比切磋：结算失败整体回滚次数/冷却/奖励 =====

    async def test_sect_battle_failure_rolls_back_slot_and_cooldown(self):
        sid = await self._mk_sect()
        await self._mk_player("10003", exp=2000, sect_id=sid)
        await self._mk_player("10004", exp=1000, sect_id=sid)
        await self.db.ext.set_system_config("sect_battle_active", "1")

        def fake_balanced(cls, p1, p2):
            return {"winner": "10003", "combat_log": ["测试战斗"]}

        event = FakeEvent("10003", "大比切磋 10004")
        with patch.object(CombatManager, "player_vs_player_balanced", new=classmethod(fake_balanced)), \
                patch.object(self.sect_mgr, "_apply_battle_result_in_tx",
                             new=AsyncMock(side_effect=RuntimeError("settle boom")), create=True):
            await self._run_sect_battle(event, "10004")

        self.assertIn("失败", event.replies[-1])
        self.assertIn("未扣除", event.replies[-1])
        async with self.db.conn.execute(
            "SELECT COUNT(*) FROM system_config WHERE key LIKE ?",
            ("sect_battle_daily_10003_%",),
        ) as cur:
            self.assertEqual((await cur.fetchone())[0], 0, "结算失败不得消耗每日次数")
        self.assertIsNone(await self.db.ext.get_system_config("sect_battle_cd_10003"),
                          "结算失败不得写入冷却")
        self.assertEqual((await self._fresh("10003")).sect_contribution, 0)
        self.assertEqual((await self._fresh("10004")).sect_contribution, 0)

    # ===== 3. 大比日键/防守奖励键纳入过期清理 =====

    async def test_sect_battle_dated_keys_are_purged(self):
        await self.db.ext.set_system_config("sect_battle_daily_10005_20200101", "2")
        await self.db.ext.set_system_config("sect_battle_def_10006_20200101", "1")
        await self.db.ext.set_system_config("sect_battle_cd_10005", "123")
        await self.db.ext.purge_dated_config_keys(days=8)
        self.assertIsNone(await self.db.ext.get_system_config("sect_battle_daily_10005_20200101"))
        self.assertIsNone(await self.db.ext.get_system_config("sect_battle_def_10006_20200101"))
        self.assertIsNotNone(await self.db.ext.get_system_config("sect_battle_cd_10005"))

    # ===== 4. 储物戒：存入后置异常必须整体回滚且不污染调用方 =====

    async def test_storage_ring_store_rolls_back_on_post_update_error(self):
        player = await self._mk_player("10007", items={})
        with patch.object(self.ring, "get_space_warning", side_effect=RuntimeError("warn boom")):
            with self.assertRaises(RuntimeError):
                await self.ring.store_item(player, "灵草", 1)
        self.assertEqual((await self._fresh("10007")).get_storage_ring_items(), {})
        self.assertEqual(player.get_storage_ring_items(), {})

    # ===== 5. 储物戒：取出后置异常必须整体回滚且不污染调用方 =====

    async def test_storage_ring_retrieve_rolls_back_on_post_update_error(self):
        player = await self._mk_player("10008", items={"灵草": 2})
        with patch.object(self.ring, "get_used_slots", side_effect=RuntimeError("used boom")):
            with self.assertRaises(RuntimeError):
                await self.ring.retrieve_item(player, "灵草", 1)
        self.assertEqual((await self._fresh("10008")).get_storage_ring_items(), {"灵草": 2})
        self.assertEqual(player.get_storage_ring_items(), {"灵草": 2})

    # ===== 6. 储物戒：丢弃后置异常必须整体回滚且不污染调用方 =====

    async def test_storage_ring_discard_rolls_back_on_post_update_error(self):
        player = await self._mk_player("10009", items={"灵草": 2})
        with patch.object(self.ring, "get_used_slots", side_effect=RuntimeError("used boom")):
            with self.assertRaises(RuntimeError):
                await self.ring.discard_item(player, "灵草", 1)
        self.assertEqual((await self._fresh("10009")).get_storage_ring_items(), {"灵草": 2})
        self.assertEqual(player.get_storage_ring_items(), {"灵草": 2})

    # ===== 7. 储物戒：并发升级同一戒指只成功一次，事务内重读最新境界/容量 =====

    async def test_storage_ring_upgrade_concurrent_only_once(self):
        await self._mk_player("10010", level=3, gold=5000)
        p1 = await self._fresh("10010")
        p2 = await self._fresh("10010")
        r1, r2 = await asyncio.gather(
            self.ring.upgrade_ring(p1, "灵玉储物戒"),
            self.ring.upgrade_ring(p2, "灵玉储物戒"),
        )
        self.assertEqual(sum(1 for ok, _ in (r1, r2) if ok), 1, "并发升级同一戒指只应成功一次")
        fresh = await self._fresh("10010")
        self.assertEqual(fresh.storage_ring, "灵玉储物戒")
        self.assertEqual(fresh.gold, 4000, "只能扣除一次升级费用")
        winner = p1 if r1[0] else p2
        self.assertEqual(winner.gold, 4000, "升级成功后应同步调用方灵石")
        self.assertEqual(winner.storage_ring, "灵玉储物戒")

    # ===== 8. 传承PK：无传承记录者胜利应创建记录并正常获得传承 =====

    async def test_impart_pk_win_without_attacker_impart_creates_and_transfers(self):
        await self._mk_player("20001", exp=5000)
        await self._mk_player("20002", exp=0)
        await self._mk_impart("20002", 0.20)
        attacker = await self._fresh("20001")
        defender = await self._fresh("20002")
        with patch("random.uniform", return_value=0.04):
            wins, _log, rewards = await self.impart.challenge_impart(attacker, defender)
        self.assertTrue(wins)
        self.assertAlmostEqual(rewards.get("impart_atk_gain", 0), 0.04, places=6)
        a_info = await self.db.ext.get_impart_info("20001")
        d_info = await self.db.ext.get_impart_info("20002")
        self.assertIsNotNone(a_info, "无传承记录者胜利后应创建传承记录")
        self.assertAlmostEqual(a_info.impart_atk_per, 0.04, places=6)
        self.assertAlmostEqual(d_info.impart_atk_per, 0.18, places=6)

    # ===== 9. 传承PK：传承已满时不得虚报收益或继续削减对方 =====

    async def test_impart_pk_capped_attacker_no_phantom_gain_or_defender_loss(self):
        await self._mk_player("20003", exp=5000)
        await self._mk_player("20004", exp=0)
        await self._mk_impart("20003", 1.0)
        await self._mk_impart("20004", 0.20)
        attacker = await self._fresh("20003")
        defender = await self._fresh("20004")
        with patch("random.uniform", return_value=0.04):
            wins, _log, rewards = await self.impart.challenge_impart(attacker, defender)
        self.assertTrue(wins)
        self.assertAlmostEqual(rewards.get("impart_atk_gain", 0), 0.0, places=6)
        self.assertAlmostEqual(rewards.get("defender_loss", 0), 0.0, places=6)
        self.assertAlmostEqual((await self.db.ext.get_impart_info("20003")).impart_atk_per, 1.0, places=6)
        self.assertAlmostEqual((await self.db.ext.get_impart_info("20004")).impart_atk_per, 0.20, places=6)

    # ===== 10. 传承PK：装备/词条特效计入战斗（不再只看裸修为） =====

    async def test_impart_pk_combat_uses_equipment_affix_stats(self):
        await self._mk_player(
            "20005", exp=1000,
            permanent_bonus=json.dumps(
                {"affixes": [{"key": "magic_damage_multiplier", "value": 5.0}]},
                ensure_ascii=False,
            ),
        )
        await self._mk_player("20006", exp=2000)
        attacker = await self._fresh("20005")
        defender = await self._fresh("20006")
        wins, _log, _rewards = await self.impart.challenge_impart(attacker, defender)
        self.assertTrue(wins, "计入词条伤害倍率后低修为挑战者应能获胜")


if __name__ == "__main__":
    unittest.main(verbosity=2)
