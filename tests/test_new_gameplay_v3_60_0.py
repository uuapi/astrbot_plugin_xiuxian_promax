# tests/test_new_gameplay_v3_60_0.py
"""v3.60.0 新玩法回归测试：灵兽繁育 / 器灵"""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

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
EquipmentManager = _imp("core.equipment_manager").EquipmentManager
PetManager = _imp("managers.pet_manager").PetManager
PetBreedManager = _imp("managers.pet_breed_manager").PetBreedManager
ArtifactSpiritManager = _imp("managers.artifact_spirit_manager").ArtifactSpiritManager
PetBreedHandlers = _imp("handlers.pet_breed_handlers").PetBreedHandlers
ArtifactSpiritHandlers = _imp("handlers.artifact_spirit_handlers").ArtifactSpiritHandlers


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


class NewGameplayV3600Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3600.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.pets = PetManager(self.db, self.ring)
        self.breed = PetBreedManager(self.db, self.pets, self.ring)
        self.spirit = ArtifactSpiritManager(self.db, self.ring, self.cm)
        self.equip = EquipmentManager(self.db, self.cm, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, items=None, weapon="", permanent_bonus="{}"):
        p = Player(user_id=uid, user_name=uid, level_index=0, gold=gold, experience=exp, hp=1000)
        p.atk = 100
        p.weapon = weapon
        p.permanent_bonus = permanent_bonus
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=10):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, ?, 0)",
            (uid, pet_name, pet_type, level),
        )
        await self.db.conn.commit()

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    # ===== 1. 灵兽繁育 =====

    async def test_pet_breed_send_accept_cost_and_effects(self):
        await self._mk_player("pb1", gold=100000, items={"洗练石": 2, "强化石": 1})
        await self._mk_player("pb2", gold=0)
        await self._mk_pet("pb1", pet_name="火灵狐")
        await self._mk_pet("pb2", pet_name="冰晶兽", pet_type="冰晶兽")
        p1 = await self._fresh("pb1")
        p2 = await self._fresh("pb2")

        ok, msg = await self.breed.send_request(p1, "pb2")
        self.assertTrue(ok, msg)
        self.assertIn("发出灵兽繁育请求", msg)
        panel = await self.breed.get_panel(p2)
        self.assertIn("来自 pb1", panel)
        self.assertIn("接受", panel)

        ok, msg = await self.breed.accept_request(p2, "pb1")
        self.assertTrue(ok, msg)
        self.assertIn("成功", msg)
        f1 = await self._fresh("pb1")
        self.assertEqual(f1.gold, 70000)
        self.assertEqual(f1.get_storage_ring_items(), {})
        self.assertEqual(await self.pets.get_breed_level("pb1"), 1)
        self.assertEqual(await self.pets.get_breed_level("pb2"), 1)
        pet1 = await self.pets.get_pet("pb1")
        self.assertEqual(pet1["breed"], 1)

        # 资质 +5% 全属性
        pet0 = dict(pet1)
        pet0["breed"] = 0
        eff0 = self.pets.get_pet_combat_effects(pet0)
        eff1 = self.pets.get_pet_combat_effects(pet1)
        self.assertAlmostEqual(eff1["crit_rate"], eff0["crit_rate"] * 1.05, places=6)
        _, dmg0 = await self.pets.get_coop_profile(pet0, "pb1")
        _, dmg1 = await self.pets.get_coop_profile(pet1, "pb1")
        self.assertAlmostEqual(dmg1, dmg0 * 1.05, places=6)

        # 同日不可再次繁育
        p1 = await self._fresh("pb1")
        p2 = await self._fresh("pb2")
        ok, msg = await self.breed.send_request(p1, "pb2")
        self.assertFalse(ok)
        self.assertIn("今日已繁育", msg)
        # 请求已从列表移除
        self.assertNotIn("来自 pb1", await self.breed.get_panel(p2))

    async def test_pet_breed_validation_reject_and_rollback(self):
        await self._mk_player("pb3", gold=100000, items={"洗练石": 1})
        await self._mk_player("pb4", gold=0)
        await self._mk_pet("pb3", level=5)
        await self._mk_pet("pb4", level=10)
        p3 = await self._fresh("pb3")
        p4 = await self._fresh("pb4")

        ok, msg = await self.breed.send_request(p3, "pb4")
        self.assertFalse(ok)
        self.assertIn("等级不足", msg)

        # 升到 Lv.10 后再试
        await self.db.conn.execute("UPDATE player_pets SET level = 10 WHERE user_id = 'pb3'")
        await self.db.conn.commit()
        p3 = await self._fresh("pb3")
        ok, msg = await self.breed.send_request(p3, "pb3")
        self.assertFalse(ok)
        self.assertIn("自己", msg)
        ok, msg = await self.breed.send_request(p3, "pb4")
        self.assertTrue(ok, msg)

        # 发起者材料不足 → 接受失败且不扣资源、不占日键
        ok, msg = await self.breed.accept_request(p4, "pb3")
        self.assertFalse(ok)
        self.assertIn("材料不足", msg)
        f3 = await self._fresh("pb3")
        self.assertEqual(f3.gold, 100000)
        self.assertEqual(f3.get_storage_ring_items(), {"洗练石": 1})
        self.assertEqual(await self.pets.get_breed_level("pb3"), 0)
        self.assertIn("来自 pb3", await self.breed.get_panel(p4))

        # 补齐材料后成功
        await self.db.update_player_fields(
            "pb3", storage_ring_items=json.dumps({"洗练石": 2, "强化石": 1}, ensure_ascii=False)
        )
        p4 = await self._fresh("pb4")
        ok, msg = await self.breed.accept_request(p4, "pb3")
        self.assertTrue(ok, msg)
        self.assertEqual(await self.pets.get_breed_level("pb4"), 1)

        # 拒绝流程
        await self._mk_player("pb5", gold=0)
        await self._mk_player("pb6", gold=0)
        await self._mk_pet("pb5")
        await self._mk_pet("pb6")
        ok, _ = await self.breed.send_request(await self._fresh("pb5"), "pb6")
        self.assertTrue(ok)
        p6 = await self._fresh("pb6")
        ok, msg = await self.breed.reject_request(p6, "pb5")
        self.assertTrue(ok, msg)
        ok, msg = await self.breed.accept_request(p6, "pb5")
        self.assertFalse(ok)
        self.assertIn("不存在或已过期", msg)

    async def test_pet_breed_handler_parsing_and_cleanup(self):
        await self._mk_player("10001", gold=100000, items={"洗练石": 2, "强化石": 1})
        await self._mk_player("10002", gold=0)
        await self._mk_pet("10001")
        await self._mk_pet("10002")
        h = PetBreedHandlers(self.db, self.breed)
        ev1 = FakeEvent("10001", "灵兽繁育 10002")
        async for _ in h.handle_breed(ev1, "10002"):
            pass
        self.assertIn("发出灵兽繁育请求", ev1.replies[-1])
        ev2 = FakeEvent("10002", "灵兽繁育 接受 10001")
        async for _ in h.handle_breed(ev2, "接受 10001"):
            pass
        self.assertIn("成功", ev2.replies[-1])
        ev3 = FakeEvent("10002", "灵兽繁育")
        async for _ in h.handle_breed(ev3, ""):
            pass
        self.assertIn("繁育资质", ev3.replies[-1])

        # 无灵兽面板提示
        await self._mk_player("10003")
        ev4 = FakeEvent("10003", "灵兽繁育")
        async for _ in h.handle_breed(ev4, ""):
            pass
        self.assertIn("还没有契约灵兽", ev4.replies[-1])

        # 日键清理
        await self.db.ext.set_system_config("pet_breed_daily_old_20200101", "1")
        await self.db.ext.purge_dated_config_keys(days=8)
        self.assertIsNone(await self.db.ext.get_system_config("pet_breed_daily_old_20200101"))

        # 放生清除资质
        await self.db.ext.set_system_config("pet_breed_10002", "2")
        p = await self._fresh("10002")
        ok, msg = await self.pets.release_pet(p)
        self.assertTrue(ok, msg)
        self.assertEqual(await self.pets.get_breed_level("10002"), 0)

    # ===== 2. 器灵 =====

    async def test_artifact_spirit_awaken_and_panel(self):
        await self._mk_player("as1", gold=100000, items={"强化石": 2})
        p = await self._fresh("as1")
        panel = await self.spirit.get_panel(p)
        self.assertIn("未装备", panel)
        ok, msg = await self.spirit.awaken(p)
        self.assertFalse(ok)
        self.assertIn("装备一把武器", msg)

        weapon = next(iter(self.cm.weapons_data))
        await self.db.update_player_fields("as1", weapon=weapon)
        p = await self._fresh("as1")
        panel = await self.spirit.get_panel(p)
        self.assertIn("Lv.0/10", panel)
        self.assertIn("5,000", panel)

        ok, msg = await self.spirit.awaken(p)
        self.assertTrue(ok, msg)
        self.assertIn("Lv.1/10", msg)
        fresh = await self._fresh("as1")
        self.assertEqual(fresh.gold, 95000)
        self.assertEqual(fresh.get_storage_ring_items(), {})
        data = json.loads(fresh.permanent_bonus)
        self.assertEqual(data["artifact_spirit"]["level"], 1)
        self.assertIn("之灵", data["artifact_spirit"]["name"])

        panel = await self.spirit.get_panel(fresh)
        self.assertIn("Lv.1/10", panel)
        self.assertIn("+1.5% 攻防", panel)
        ok, msg = await self.spirit.awaken(fresh)
        self.assertFalse(ok)
        self.assertIn("已经觉醒", msg)

    async def test_artifact_spirit_upgrade_insufficient_max_and_preserve_fields(self):
        weapon = next(iter(self.cm.weapons_data))
        bonus = json.dumps({
            "titles": {"测试称号": 1},
            "forge_level": 5,
            "artifact_spirit": {"level": 1, "name": "测试之灵", "weapon": weapon, "awakened_at": 1},
        }, ensure_ascii=False)
        await self._mk_player("as2", gold=100000, items={"强化石": 2}, weapon=weapon, permanent_bonus=bonus)
        p = await self._fresh("as2")
        ok, msg = await self.spirit.upgrade(p)
        self.assertTrue(ok, msg)
        self.assertIn("Lv.2/10", msg)
        fresh = await self._fresh("as2")
        self.assertEqual(fresh.gold, 90000)
        self.assertEqual(fresh.get_storage_ring_items(), {})
        data = json.loads(fresh.permanent_bonus)
        self.assertEqual(data["artifact_spirit"]["level"], 2)
        self.assertEqual(data["titles"], {"测试称号": 1})
        self.assertEqual(data["forge_level"], 5)

        # 2→3 需要 强化石3 + 洗练石1，当前材料不足
        ok, msg = await self.spirit.upgrade(fresh)
        self.assertFalse(ok)
        self.assertIn("材料不足", msg)
        fresh2 = await self._fresh("as2")
        self.assertEqual(fresh2.gold, 90000)
        self.assertEqual(json.loads(fresh2.permanent_bonus)["artifact_spirit"]["level"], 2)

        # 满级拒绝
        max_bonus = json.dumps({
            "artifact_spirit": {"level": 10, "name": "测试之灵", "weapon": weapon, "awakened_at": 1},
        }, ensure_ascii=False)
        await self.db.update_player_fields("as2", permanent_bonus=max_bonus, gold=999999)
        p = await self._fresh("as2")
        ok, msg = await self.spirit.upgrade(p)
        self.assertFalse(ok)
        self.assertIn("圆满", msg)
        self.assertEqual((await self._fresh("as2")).gold, 999999)

    async def test_artifact_spirit_concurrent_upgrade(self):
        weapon = next(iter(self.cm.weapons_data))
        bonus = json.dumps({
            "artifact_spirit": {"level": 1, "name": "测试之灵", "weapon": weapon, "awakened_at": 1},
        }, ensure_ascii=False)
        await self._mk_player(
            "as3", gold=1000000,
            items={"强化石": 20, "洗练石": 10, "空间石": 10},
            weapon=weapon, permanent_bonus=bonus,
        )
        p1 = await self._fresh("as3")
        p2 = await self._fresh("as3")
        results = await asyncio.gather(self.spirit.upgrade(p1), self.spirit.upgrade(p2))
        self.assertEqual(sum(1 for ok, _ in results if ok), 2, results)
        fresh = await self._fresh("as3")
        data = json.loads(fresh.permanent_bonus)
        self.assertEqual(data["artifact_spirit"]["level"], 3)
        # 依次扣 Lv.1→2 (10,000) 与 Lv.2→3 (15,000)
        self.assertEqual(fresh.gold, 975000)
        cost1 = ArtifactSpiritManager.get_upgrade_cost(1)
        cost2 = ArtifactSpiritManager.get_upgrade_cost(2)
        expected_items = {}
        for cost in (cost1, cost2):
            for name, cnt in cost["items"].items():
                expected_items[name] = expected_items.get(name, 0) + cnt
        self.assertEqual(fresh.get_storage_ring_items(), {
            "强化石": 20 - expected_items.get("强化石", 0),
            "洗练石": 10 - expected_items.get("洗练石", 0),
            "空间石": 10 - expected_items.get("空间石", 0),
        })

    async def test_artifact_spirit_combat_effects(self):
        await self._mk_player("as4", gold=0)
        p0 = await self._fresh("as4")
        eff0 = self.equip.get_combat_effects(p0)
        self.assertAlmostEqual(eff0["damage_multiplier"], 1.0, places=6)
        self.assertEqual(eff0["crit_rate"], 0)

        bonus = json.dumps({"artifact_spirit": {"level": 3, "name": "测试之灵", "weapon": "", "awakened_at": 1}})
        await self.db.update_player_fields("as4", permanent_bonus=bonus)
        p3 = await self._fresh("as4")
        eff3 = self.equip.get_combat_effects(p3)
        self.assertAlmostEqual(eff3["physical_damage_multiplier"], 1.045, places=6)
        self.assertAlmostEqual(eff3["magic_damage_multiplier"], 1.045, places=6)
        self.assertAlmostEqual(eff3["physical_defense_multiplier"], 1.045, places=6)
        self.assertAlmostEqual(eff3["magic_defense_multiplier"], 1.045, places=6)
        self.assertAlmostEqual(eff3["damage_multiplier"], 1.045, places=6)
        self.assertAlmostEqual(eff3["defense_multiplier"], 1.045, places=6)
        self.assertEqual(eff3["crit_rate"], 3.0)

    async def test_artifact_spirit_handler_parsing(self):
        weapon = next(iter(self.cm.weapons_data))
        await self._mk_player(
            "as5", gold=100000, items={"强化石": 4}, weapon=weapon,
        )
        h = ArtifactSpiritHandlers(self.db, self.spirit)
        ev = FakeEvent("as5", "器灵")
        async for _ in h.handle_spirit(ev, ""):
            pass
        self.assertIn("器灵", ev.replies[-1])
        ev2 = FakeEvent("as5", "器灵 觉醒")
        async for _ in h.handle_spirit(ev2, "觉醒"):
            pass
        self.assertIn("觉醒成功", ev2.replies[-1])
        ev3 = FakeEvent("as5", "器灵 蕴养")
        async for _ in h.handle_spirit(ev3, "蕴养"):
            pass
        self.assertIn("蕴养成功", ev3.replies[-1])


if __name__ == "__main__":
    unittest.main()
