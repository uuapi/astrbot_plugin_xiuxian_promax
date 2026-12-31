# tests/test_new_gameplay_v3_59_0.py
"""v3.59.0 新玩法回归测试：宗门产业 / 肉鸽秘境"""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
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
SectIndustryManager = _imp("managers.sect_industry_manager").SectIndustryManager
RoguelikeRiftManager = _imp("managers.roguelike_rift_manager").RoguelikeRiftManager
SectIndustryHandlers = _imp("handlers.sect_industry_handlers").SectIndustryHandlers
RoguelikeRiftHandlers = _imp("handlers.roguelike_rift_handlers").RoguelikeRiftHandlers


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

    def get_message_str(self):
        return self.message_str

    def plain_result(self, msg):
        self.replies.append(str(msg))
        return str(msg)


class NewGameplayV3590Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3590.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.industry = SectIndustryManager(self.db)
        self.rogue = RoguelikeRiftManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_sect(self, name="青云宗", owner="owner"):
        cursor = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, 0, 0, 100, '0', '0', 0, '{}')",
            (name, owner),
        )
        await self.db.conn.commit()
        return cursor.lastrowid

    async def _mk_player(self, uid, level=0, gold=0, exp=0, sect_id=0,
                         sect_position=4, items=None):
        p = Player(user_id=uid, user_name=uid, level_index=level, gold=gold,
                   experience=exp, hp=1000, sect_id=sect_id, sect_position=sect_position)
        p.atk = 100
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _industry_levels(self, sect_id):
        raw = await self.db.ext.get_system_config(f"sect_industry_{sect_id}")
        return json.loads(raw) if raw else {}

    async def _set_run(self, uid, run):
        await self.db.ext.set_system_config(f"roguelike_run_{uid}", json.dumps(run, ensure_ascii=False))

    # ===== 1. 宗门产业 =====

    async def test_sect_industry_no_sect_and_invest(self):
        lone = await self._mk_player("si0", gold=100000)
        panel = await self.industry.get_panel(lone)
        self.assertIn("尚未加入宗门", panel)
        ok, msg = await self.industry.invest(lone, "灵矿场", 10000)
        self.assertFalse(ok)
        self.assertIn("散修", msg)

        sect_id = await self._mk_sect("青云宗", "si1")
        p1 = await self._mk_player("si1", gold=100000, sect_id=sect_id, sect_position=0)
        panel = await self.industry.get_panel(p1)
        self.assertIn("灵矿场", panel)
        self.assertIn("10,000", panel)
        self.assertIn("可领取", panel)

        ok, msg = await self.industry.invest(p1, "灵矿场", 10000)
        self.assertTrue(ok, msg)
        self.assertIn("Lv.1/5", msg)
        fresh = await self._fresh("si1")
        self.assertEqual(fresh.gold, 90000)
        self.assertEqual((await self._industry_levels(sect_id)).get("灵矿场"), 1)
        panel = await self.industry.get_panel(fresh)
        self.assertIn("每日灵石 +3,000", panel)

        # 2 级需 20,000，投入不足拒绝且不扣款
        ok, msg = await self.industry.invest(fresh, "灵矿场", 19999)
        self.assertFalse(ok)
        self.assertIn("投资不足", msg)
        self.assertEqual((await self._fresh("si1")).gold, 90000)
        self.assertEqual((await self._industry_levels(sect_id)).get("灵矿场"), 1)

        ok, msg = await self.industry.invest(fresh, "灵矿场", 20000)
        self.assertTrue(ok, msg)
        self.assertEqual((await self._fresh("si1")).gold, 70000)
        self.assertEqual((await self._industry_levels(sect_id)).get("灵矿场"), 2)

        # 满级拒绝
        await self.db.ext.set_system_config(
            f"sect_industry_{sect_id}",
            json.dumps({"灵矿场": 5, "灵药园": 0, "百宝坊": 0}, ensure_ascii=False),
        )
        fresh = await self._fresh("si1")
        ok, msg = await self.industry.invest(fresh, "灵矿场", 100000)
        self.assertFalse(ok)
        self.assertIn("满级", msg)
        self.assertEqual((await self._fresh("si1")).gold, 70000)

        ok, msg = await self.industry.invest(fresh, "未知产业", 10000)
        self.assertFalse(ok)
        self.assertIn("未知产业", msg)

    async def test_sect_industry_claim_daily_and_no_industry(self):
        sect_id = await self._mk_sect("灵药谷", "si2")
        p1 = await self._mk_player("si2", gold=0, exp=0, sect_id=sect_id, sect_position=0)
        ok, msg = await self.industry.claim(p1)
        self.assertFalse(ok)
        self.assertIn("尚未开辟", msg)

        await self.db.ext.set_system_config(
            f"sect_industry_{sect_id}",
            json.dumps({"灵矿场": 2, "灵药园": 1, "百宝坊": 3}, ensure_ascii=False),
        )
        p1 = await self._fresh("si2")
        ok, msg = await self.industry.claim(p1)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("si2")
        self.assertEqual(fresh.gold, 4500)       # 1500 + 1500*2
        self.assertEqual(fresh.experience, 2000)  # 2000*1
        self.assertEqual(fresh.get_storage_ring_items(), {"强化石": 1, "洗练石": 1})
        self.assertEqual(fresh.sect_contribution, 5 + 2 + 1 + 3)
        self.assertIn("分红已领取", msg)

        # 同一玩家同日不可重复领取
        ok, msg = await self.industry.claim(fresh)
        self.assertFalse(ok)
        self.assertIn("今日已领取", msg)
        self.assertEqual((await self._fresh("si2")).gold, 4500)

        # 同宗另一成员可独立领取
        p2 = await self._mk_player("si3", gold=0, exp=0, sect_id=sect_id)
        ok, msg = await self.industry.claim(p2)
        self.assertTrue(ok, msg)
        fresh2 = await self._fresh("si3")
        self.assertEqual(fresh2.gold, 4500)
        self.assertEqual(fresh2.experience, 2000)

    async def test_sect_industry_concurrent_invest(self):
        sect_id = await self._mk_sect("铸剑山庄", "si4")
        p1 = await self._mk_player("si4", gold=100000, sect_id=sect_id, sect_position=0)
        p2 = await self._mk_player("si5", gold=100000, sect_id=sect_id)
        results = await asyncio.gather(
            self.industry.invest(p1, "灵矿场", 100000),
            self.industry.invest(p2, "灵矿场", 100000),
        )
        self.assertEqual(sum(1 for ok, _ in results if ok), 2, results)
        levels = await self._industry_levels(sect_id)
        self.assertEqual(levels.get("灵矿场"), 2)
        g1 = (await self._fresh("si4")).gold
        g2 = (await self._fresh("si5")).gold
        self.assertEqual(g1 + g2, 170000, "两次投资分别扣 10,000 与 20,000")

    async def test_sect_industry_handler_parsing(self):
        sect_id = await self._mk_sect("百宝阁", "si6")
        await self._mk_player("si6", gold=100000, sect_id=sect_id, sect_position=0)
        h = SectIndustryHandlers(self.db, self.industry)
        ev = FakeEvent("si6", "宗门产业 投资 灵矿场 10000")
        async for _ in h.handle_industry(ev, "投资 灵矿场 10000"):
            pass
        self.assertIn("投资成功", ev.replies[-1])
        ev2 = FakeEvent("si6", "宗门产业 领取")
        async for _ in h.handle_industry(ev2, "领取"):
            pass
        self.assertIn("分红已领取", ev2.replies[-1])
        ev3 = FakeEvent("si6", "宗门产业")
        async for _ in h.handle_industry(ev3, ""):
            pass
        self.assertIn("宗门产业", ev3.replies[-1])

    # ===== 2. 肉鸽秘境 =====

    async def test_roguelike_start_status_daily_limit(self):
        p = await self._mk_player("rg1")
        status = await self.rogue.get_status_text(p)
        self.assertIn("今日剩余次数：1/1", status)
        ok, msg = await self.rogue.start_run(p)
        self.assertTrue(ok, msg)
        self.assertIn("第 1/5 层", msg)
        run = await self.rogue.get_run("rg1")
        self.assertIsNotNone(run)
        self.assertEqual(run["floor"], 1)
        self.assertEqual(run["hp"], 100)
        self.assertEqual(len(run["options"]), 3)
        today = __import__("time").strftime("%Y%m%d")
        self.assertEqual(await self.db.ext.get_system_config(f"roguelike_daily_rg1_{today}"), "1")

        ok, msg = await self.rogue.start_run(p)
        self.assertFalse(ok)
        self.assertIn("已有进行中", msg)
        status = await self.rogue.get_status_text(p)
        self.assertIn("第 1/5 层", status)

        ok, msg = await self.rogue.abandon(p)
        self.assertTrue(ok, msg)
        self.assertIsNone(await self.rogue.get_run("rg1"))
        ok, msg = await self.rogue.start_run(p)
        self.assertFalse(ok)
        self.assertIn("次数已用完", msg)

    async def test_roguelike_choose_advances_and_invalid_choice(self):
        p = await self._mk_player("rg2")
        ok, _ = await self.rogue.start_run(p)
        self.assertTrue(ok)
        ok, msg = await self.rogue.choose(p, 0)
        self.assertFalse(ok)
        ok, msg = await self.rogue.choose(p, 4)
        self.assertFalse(ok)
        self.assertIn("超出范围", msg)

        run_before = await self.rogue.get_run("rg2")
        ok, msg = await self.rogue.choose(p, 1)
        self.assertTrue(ok, msg)
        run_after = await self.rogue.get_run("rg2")
        self.assertIsNotNone(run_after, "第 1 层选择后不应结束")
        self.assertEqual(run_after["floor"], 2)
        self.assertLessEqual(run_after["hp"], run_before["hp"])
        self.assertGreater(run_after["score"], 0)
        self.assertEqual(len(run_after["options"]), 3)

    async def test_roguelike_clear_settlement_and_real_items(self):
        p = await self._mk_player("rg3", gold=0, exp=0)
        await self._set_run("rg3", {
            "floor": 5, "max_floor": 5, "hp": 50, "max_hp": 100, "score": 40,
            "loot": {"exp": 500, "gold": 300, "items": {"洗练石": 1}},
            "options": [
                {"key": "insight", "name": "古碑参悟", "desc": "安全", "risk": "低"},
                {"key": "spring", "name": "灵泉洗涤", "desc": "安全", "risk": "低"},
                {"key": "chest", "name": "遗宝秘匣", "desc": "中", "risk": "中"},
            ],
            "day": __import__("time").strftime("%Y%m%d"), "created": 0,
        })
        ok, msg = await self.rogue.choose(p, 1)
        self.assertTrue(ok, msg)
        self.assertIn("踏破", msg)
        self.assertIn("通关奖励", msg)
        fresh = await self._fresh("rg3")
        # score = 40 + 15 = 55；修为 = 500 + 500 + 55*100 + 2000 = 8500；灵石 = 300 + 55*50 + 1000 = 4050
        self.assertEqual(fresh.experience, 8500)
        self.assertEqual(fresh.gold, 4050)
        items = fresh.get_storage_ring_items()
        self.assertEqual(items.get("洗练石"), 1)
        self.assertEqual(items.get("空间石"), 1)
        self.assertIn("空间石", self.cm.items_data)
        self.assertIsNone(await self.rogue.get_run("rg3"))

    async def test_roguelike_hp_zero_early_settlement(self):
        p = await self._mk_player("rg4", gold=0, exp=0)
        await self._set_run("rg4", {
            "floor": 3, "max_floor": 5, "hp": 10, "max_hp": 100, "score": 20,
            "loot": {"exp": 200, "gold": 100, "items": {"强化石": 2}},
            "options": [
                {"key": "battle", "name": "妖兽拦路", "desc": "高", "risk": "高"},
                {"key": "spring", "name": "灵泉洗涤", "desc": "低", "risk": "低"},
                {"key": "insight", "name": "古碑参悟", "desc": "低", "risk": "低"},
            ],
            "day": __import__("time").strftime("%Y%m%d"), "created": 0,
        })
        with patch("random.random", return_value=0.99):
            ok, msg = await self.rogue.choose(p, 1)
        self.assertTrue(ok, msg)
        self.assertIn("气血耗尽", msg)
        fresh = await self._fresh("rg4")
        # hp 10-20→0；score 20+5=25；exp=200+25*100=2700；gold=100+25*50=1350；无通关奖励
        self.assertEqual(fresh.experience, 2700)
        self.assertEqual(fresh.gold, 1350)
        self.assertEqual(fresh.get_storage_ring_items(), {"强化石": 2})
        self.assertIsNone(await self.rogue.get_run("rg4"))

    async def test_roguelike_abandon_partial_rewards(self):
        p = await self._mk_player("rg5", gold=0, exp=0)
        await self._set_run("rg5", {
            "floor": 2, "max_floor": 5, "hp": 80, "max_hp": 100, "score": 10,
            "loot": {"exp": 100, "gold": 50, "items": {"强化石": 1}},
            "options": [
                {"key": "insight", "name": "古碑参悟", "desc": "低", "risk": "低"},
                {"key": "spring", "name": "灵泉洗涤", "desc": "低", "risk": "低"},
                {"key": "chest", "name": "遗宝秘匣", "desc": "中", "risk": "中"},
            ],
            "day": __import__("time").strftime("%Y%m%d"), "created": 0,
        })
        ok, msg = await self.rogue.abandon(p)
        self.assertTrue(ok, msg)
        self.assertIn("放弃", msg)
        fresh = await self._fresh("rg5")
        self.assertEqual(fresh.experience, 1100)  # 100 + 10*100
        self.assertEqual(fresh.gold, 550)         # 50 + 10*50
        self.assertEqual(fresh.get_storage_ring_items(), {"强化石": 1})
        self.assertIsNone(await self.rogue.get_run("rg5"))
        ok, _ = await self.rogue.abandon(p)
        self.assertFalse(ok)

    async def test_roguelike_events_use_real_items_and_cleanup(self):
        item_names = set(self.cm.items_data)
        self.assertIn(RoguelikeRiftManager.CLEAR_BONUS_ITEM, item_names)
        for key in ("chest", "battle"):
            run = {"hp": 100, "max_hp": 100, "score": 0, "loot": {"exp": 0, "gold": 0, "items": {}}}
            with patch("random.random", return_value=0.0):
                self.rogue._resolve_option(run, {"key": key, "name": key})
            for name in run["loot"]["items"]:
                self.assertIn(name, item_names, f"{key} 掉落 {name} 必须是真实物品")

        await self.db.ext.set_system_config("roguelike_daily_old_20200101", "1")
        await self.db.ext.set_system_config("sect_industry_daily_old_20200101", "1")
        await self.db.ext.set_system_config("roguelike_run_keep", "{}")
        await self.db.ext.purge_dated_config_keys(days=8)
        self.assertIsNone(await self.db.ext.get_system_config("roguelike_daily_old_20200101"))
        self.assertIsNone(await self.db.ext.get_system_config("sect_industry_daily_old_20200101"))
        self.assertIsNotNone(await self.db.ext.get_system_config("roguelike_run_keep"))

    async def test_roguelike_handler_parsing(self):
        await self._mk_player("rg6")
        h = RoguelikeRiftHandlers(self.db, self.rogue)
        ev = FakeEvent("rg6", "肉鸽秘境 开始")
        async for _ in h.handle_roguelike(ev, "开始"):
            pass
        self.assertIn("肉鸽秘境", ev.replies[-1])
        ev2 = FakeEvent("rg6", "肉鸽秘境 查看")
        async for _ in h.handle_roguelike(ev2, "查看"):
            pass
        self.assertIn("第 1/5 层", ev2.replies[-1])
        ev3 = FakeEvent("rg6", "肉鸽秘境 选择 1")
        async for _ in h.handle_roguelike(ev3, "选择 1"):
            pass
        self.assertTrue(ev3.replies[-1])
        ev4 = FakeEvent("rg6", "肉鸽秘境 放弃")
        async for _ in h.handle_roguelike(ev4, "放弃"):
            pass
        self.assertIn("放弃", ev4.replies[-1])


if __name__ == "__main__":
    unittest.main()
