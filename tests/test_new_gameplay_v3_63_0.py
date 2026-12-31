# tests/test_new_gameplay_v3_63_0.py
"""v3.63.0 玩法深化与修正回归测试"""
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
EquipmentManager = _imp("core.equipment_manager").EquipmentManager
SectAllianceManager = _imp("managers.sect_alliance_manager").SectAllianceManager
SectIndustryManager = _imp("managers.sect_industry_manager").SectIndustryManager
TeaPartyManager = _imp("managers.tea_party_manager").TeaPartyManager
BrotherhoodManager = _imp("managers.brotherhood_manager").BrotherhoodManager
BrotherhoodRaidManager = _imp("managers.brotherhood_raid_manager").BrotherhoodRaidManager
PetManager = _imp("managers.pet_manager").PetManager
PetBreedManager = _imp("managers.pet_breed_manager").PetBreedManager
RoguelikeRiftManager = _imp("managers.roguelike_rift_manager").RoguelikeRiftManager
ArtifactSpiritManager = _imp("managers.artifact_spirit_manager").ArtifactSpiritManager
TeamRiftManager = _imp("managers.team_rift_manager").TeamRiftManager
SectAllianceHandlers = _imp("handlers.sect_alliance_handlers").SectAllianceHandlers
BrotherhoodRaidHandlers = _imp("handlers.brotherhood_raid_handlers").BrotherhoodRaidHandlers
PetBreedHandlers = _imp("handlers.pet_breed_handlers").PetBreedHandlers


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


class NewGameplayV3630Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v3630.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        await self.db.ensure_performance_indexes()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.alliance = SectAllianceManager(self.db)
        self.industry = SectIndustryManager(self.db)
        self.tea = TeaPartyManager(self.db)
        self.bh = BrotherhoodManager(self.db)
        self.raid = BrotherhoodRaidManager(self.db)
        self.pets = PetManager(self.db, self.ring)
        self.breed = PetBreedManager(self.db, self.pets, self.ring)
        self.rogue = RoguelikeRiftManager(self.db)
        self.spirit = ArtifactSpiritManager(self.db, self.ring, self.cm)
        self.equip = EquipmentManager(self.db, self.cm, self.ring)
        self.team = TeamRiftManager(self.db, self.cm, self.ring)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, items=None, sect_id=0, sect_position=4,
                         level=0, weapon="", permanent_bonus="{}"):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=1000, sect_id=sect_id, sect_position=sect_position,
        )
        p.atk = 100
        p.weapon = weapon
        p.permanent_bonus = permanent_bonus
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_sect(self, name, owner, funds=5000):
        cur = await self.db.conn.execute(
            "INSERT INTO sects (sect_name, sect_owner, sect_scale, sect_used_stone, "
            "sect_fairyland, sect_materials, mainbuff, secbuff, elixir_room_level, buildings) "
            "VALUES (?, ?, 100, ?, 0, 100, '0', '0', 0, '{}')",
            (name, owner, funds),
        )
        await self.db.conn.commit()
        return cur.lastrowid

    async def _mk_leader(self, uid, sect_name, funds=5000, gold=0):
        sid = await self._mk_sect(sect_name, uid, funds)
        p = await self._mk_player(uid, gold=gold, sect_id=sid, sect_position=0)
        return sid, p

    async def _make_alliance(self, leader_uid="a1", sect_name="青云宗", alliance_name="仙道同盟", funds=5000):
        sid, leader = await self._mk_leader(leader_uid, sect_name, funds=funds)
        ok, msg = await self.alliance.create_alliance(leader, alliance_name)
        self.assertTrue(ok, msg)
        aid = await self.db.ext.get_system_config(f"sect_alliance_of_{sid}")
        return aid, sid, leader

    async def _join_sect_to_alliance(self, aid, leader, uid, sect_name, funds=5000):
        sid, new_leader = await self._mk_leader(uid, sect_name, funds=funds)
        ok, msg = await self.alliance.apply(new_leader, (await self._state(aid))["name"])
        self.assertTrue(ok, msg)
        ok, msg = await self.alliance.approve(leader, sect_name)
        self.assertTrue(ok, msg)
        return sid, new_leader

    async def _state(self, aid):
        raw = await self.db.ext.get_system_config(f"sect_alliance_{aid}")
        return json.loads(raw) if raw else None

    async def _set_state(self, aid, data):
        await self.db.ext.set_system_config(
            f"sect_alliance_{aid}", json.dumps(data, ensure_ascii=False)
        )

    async def _mk_brotherhood(self, members=("r1", "r2"), level=0):
        for uid in members:
            await self._mk_player(uid, level=level, gold=10000)
        ok, msg = await self.bh.create_brotherhood(await self._fresh(members[0]), "桃源五友")
        self.assertTrue(ok, msg)
        for uid in members[1:]:
            ok, msg = await self.bh.join_brotherhood(await self._fresh(uid), "桃源五友")
            self.assertTrue(ok, msg)
        return await self.db.ext.get_system_config(f"brotherhood_of_{members[0]}")

    async def _mk_pet(self, uid, pet_name="火灵狐", pet_type="火灵狐", level=10):
        await self.db.conn.execute(
            "INSERT INTO player_pets (user_id, pet_name, pet_type, level, exp) VALUES (?, ?, ?, ?, 0)",
            (uid, pet_name, pet_type, level),
        )
        await self.db.conn.commit()

    # ===== 1. 宗门联盟 · 聚灵阵 =====

    async def test_alliance_building_upgrade_cost_cap_and_handler(self):
        aid, sid_a, leader_a = await self._make_alliance(funds=5000)
        sid_b, leader_b = await self._join_sect_to_alliance(aid, leader_a, "b1", "天剑门")
        member_a = await self._mk_player("a1m", gold=20000, sect_id=sid_a, sect_position=4)

        # 非盟主宗门不能建设
        ok, msg = await self.alliance.upgrade_building(member_a)
        self.assertFalse(ok)
        self.assertIn("只有宗主", msg)
        ok, msg = await self.alliance.upgrade_building(await self._fresh("b1"))
        self.assertFalse(ok)
        self.assertIn("只有联盟盟主宗门", msg)

        # 成员捐献充实联盟资金：15000 → 资金 15000、经验 1500（Lv.2）
        ok, msg = await self.alliance.donate(member_a, 15000)
        self.assertTrue(ok, msg)
        data = await self._state(aid)
        self.assertEqual(data["funds"], 15000)
        self.assertEqual(data["exp"], 1500)

        # Lv.1 费用 1000；Lv.2 费用 2000
        ok, msg = await self.alliance.upgrade_building(await self._fresh("a1"))
        self.assertTrue(ok, msg)
        self.assertIn("Lv.1/5", msg)
        self.assertIn("+5%", msg)
        data = await self._state(aid)
        self.assertEqual(data["building"], 1)
        self.assertEqual(data["funds"], 14000)
        ok, msg = await self.alliance.upgrade_building(await self._fresh("a1"))
        self.assertTrue(ok, msg)
        self.assertIn("Lv.2/5", msg)
        self.assertIn("+10%", msg)
        data = await self._state(aid)
        self.assertEqual(data["building"], 2)
        self.assertEqual(data["funds"], 12000)
        panel = await self.alliance.get_panel(await self._fresh("a1"))
        self.assertIn("联盟聚灵阵：Lv.2/5", panel)
        self.assertIn("+10%", panel)
        self.assertIn("/宗门联盟 建设", panel)

        # 联盟资金不足：Lv.3 需 3000
        data["funds"] = 100
        await self._set_state(aid, data)
        ok, msg = await self.alliance.upgrade_building(await self._fresh("a1"))
        self.assertFalse(ok)
        self.assertIn("联盟资金不足", msg)
        self.assertEqual((await self._state(aid))["building"], 2)

        # 满级拒绝与面板提示
        data["building"] = 5
        data["funds"] = 10000
        await self._set_state(aid, data)
        ok, msg = await self.alliance.upgrade_building(await self._fresh("a1"))
        self.assertFalse(ok)
        self.assertIn("已满级", msg)
        panel = await self.alliance.get_panel(await self._fresh("a1"))
        self.assertIn("联盟聚灵阵：Lv.5/5", panel)
        self.assertIn("+25%", panel)
        self.assertEqual(SectAllianceManager.building_next_cost(0), 1000)
        self.assertEqual(SectAllianceManager.building_next_cost(4), 5000)

        # 纯函数：Lv.5 聚灵阵加成 +25%
        self.assertEqual(SectAllianceManager.claim_reward(1, 0)[:2], (1200, 2300))
        self.assertEqual(SectAllianceManager.claim_reward(1, 2)[:2], (1320, 2530))
        self.assertEqual(SectAllianceManager.claim_reward(1, 5)[:2], (1500, 2875))

        # handler 解析：重置为 Lv.0、资金 1000，可建设成功
        data["building"] = 0
        data["funds"] = 1000
        await self._set_state(aid, data)
        h = SectAllianceHandlers(self.db, self.alliance)
        ev = FakeEvent("a1", "宗门联盟 建设")
        async for _ in h.handle_alliance(ev, "建设"):
            pass
        self.assertIn("聚灵阵升至 Lv.1/5", ev.replies[-1])

    async def test_alliance_building_claim_and_industry_synergy(self):
        aid, sid_a, leader_a = await self._make_alliance(funds=5000)
        data = await self._state(aid)
        data["building"] = 2
        data["exp"] = 0
        await self._set_state(aid, data)
        await self.db.ext.set_system_config(
            f"sect_industry_{sid_a}",
            json.dumps({"灵矿场": 2, "灵药园": 1, "百宝坊": 3}, ensure_ascii=False),
        )
        member = await self._mk_player("a1m", gold=1000, sect_id=sid_a, sect_position=4)

        # 联盟福利：Lv.1 基础 1200/2300，聚灵阵 Lv.2 +10% → 1320/2530
        ok, msg = await self.alliance.claim_daily(member)
        self.assertTrue(ok, msg)
        self.assertIn("聚灵阵 Lv.2", msg)
        self.assertIn("+10%", msg)
        fresh = await self._fresh("a1m")
        self.assertEqual(fresh.gold, 1000 + 1320)
        self.assertEqual(fresh.experience, 2530)
        self.assertEqual(fresh.get_storage_ring_items(), {"强化石": 1})

        # 宗门产业：灵矿场 Lv.2=4500 灵石、灵药园 Lv.1=2000 修为，聚灵阵 +10% → 4950/2200
        stale = await self._fresh("a1m")
        await self.db.conn.execute(
            "UPDATE players SET gold = gold + 5000 WHERE user_id = 'a1m'"
        )
        await self.db.conn.commit()
        ok, msg = await self.industry.claim(stale)
        self.assertTrue(ok, msg)
        self.assertIn("聚灵阵 Lv.2", msg)
        self.assertIn("+10%", msg)
        fresh = await self._fresh("a1m")
        self.assertEqual(fresh.gold, 1000 + 1320 + 5000 + 4950)
        self.assertEqual(fresh.experience, 2530 + 2200)
        self.assertEqual(fresh.sect_contribution, 11)
        self.assertEqual(fresh.get_storage_ring_items(), {"强化石": 2, "洗练石": 1})
        # 快照同步使用最新 DB 值（而非过期 player 对象）
        self.assertEqual(stale.gold, fresh.gold)
        self.assertEqual(stale.experience, fresh.experience)
        self.assertEqual(stale.sect_contribution, fresh.sect_contribution)

    # ===== 2. 器灵快照修复 =====

    async def test_artifact_spirit_snapshot_uses_fresh_gold(self):
        weapon = next(iter(self.cm.weapons_data))
        p = await self._mk_player("as_snap", gold=0, items={"强化石": 2}, weapon=weapon)
        await self.db.update_player_fields("as_snap", gold=100000)
        ok, msg = await self.spirit.awaken(p)
        self.assertTrue(ok, msg)
        fresh = await self._fresh("as_snap")
        self.assertEqual(fresh.gold, 95000)
        self.assertEqual(fresh.get_storage_ring_items(), {})
        # 旧实现用过期 player.gold（0）做 max(0, -5000) → 快照为 0
        self.assertEqual(p.gold, 95000)
        self.assertEqual(p.get_storage_ring_items(), {})

    # ===== 3. 灵茶会 · 茶艺 / 仙露茶 =====

    async def test_tea_party_art_progression_and_xianlu_tea(self):
        self.assertEqual(TeaPartyManager.tea_art_level(0), 1)
        self.assertEqual(TeaPartyManager.tea_art_level(4), 1)
        self.assertEqual(TeaPartyManager.tea_art_level(5), 2)
        self.assertEqual(TeaPartyManager.tea_art_level(45), 10)
        self.assertAlmostEqual(TeaPartyManager.tea_art_bonus(0), 0.0)
        self.assertAlmostEqual(TeaPartyManager.tea_art_bonus(5), 0.02)
        self.assertAlmostEqual(TeaPartyManager.tea_art_bonus(45), 0.18)

        p1 = await self._mk_player("t1", gold=20000)
        p2 = await self._mk_player("t2", gold=0)
        panel = await self.tea.get_panel("g1", p1)
        self.assertIn("我的茶艺：Lv.1/10", panel)
        self.assertIn("仙露茶", panel)
        self.assertIn("需茶艺 Lv.4", panel)

        ok, msg = await self.tea.host("g1", p1, "仙露茶")
        self.assertFalse(ok)
        self.assertIn("需茶艺 Lv.4", msg)

        # 茶艺：p1 Lv.4（15 点，+6%），p2 Lv.2（5 点，+2%）
        await self.db.ext.set_system_config("tea_party_art_t1", "15")
        await self.db.ext.set_system_config("tea_party_art_t2", "5")
        ok, msg = await self.tea.host("g1", await self._fresh("t1"), "仙露茶")
        self.assertTrue(ok, msg)
        self.assertIn("仙露茶", msg)
        ok, msg = await self.tea.join("g1", await self._fresh("t2"))
        self.assertTrue(ok, msg)
        ok, msg = await self.tea.start("g1", await self._fresh("t1"))
        self.assertTrue(ok, msg)
        self.assertIn("开席", msg)
        self.assertIn("茶艺 +2", msg)
        self.assertIn("茶艺 +1", msg)

        # 2 人：基础 900 灵石 / 1800 修为；仙露茶 ×2.5
        # host Lv.4 +6%：int(900*2.5*1.06)=2385；int(1800*2.5*1.06)=4770
        # guest Lv.2 +2%：int(900*2.5*1.02)=2295；int(1800*2.5*1.02)=4590
        fresh1 = await self._fresh("t1")
        fresh2 = await self._fresh("t2")
        self.assertEqual(fresh1.gold, 20000 - 12000 + 2385)
        self.assertEqual(fresh1.experience, 4770)
        self.assertEqual(fresh1.get_storage_ring_items(), {"强化石": 1, "洗练石": 1})
        self.assertEqual(fresh2.gold, 2295)
        self.assertEqual(fresh2.experience, 4590)
        self.assertEqual(fresh2.get_storage_ring_items(), {"强化石": 1})
        self.assertEqual(await self.db.ext.get_system_config("tea_party_art_t1"), "17")
        self.assertEqual(await self.db.ext.get_system_config("tea_party_art_t2"), "6")
        panel2 = await self.tea.get_panel("g1", fresh2)
        self.assertIn("我的茶艺：Lv.2/10", panel2)
        self.assertIn("+2%", panel2)
        self.assertIn("仙露茶", panel2)
        self.assertIn("需茶艺 Lv.4", panel2)
        panel1 = await self.tea.get_panel("g1", fresh1)
        self.assertIn("我的茶艺：Lv.4/10", panel1)
        self.assertIn("+6%", panel1)
        self.assertNotIn("需茶艺 Lv.4", panel1)

    # ===== 4. 结义副本 · 妖王令兑换 =====

    async def test_raid_tokens_exchange_and_concurrency(self):
        bh_id = await self._mk_brotherhood(members=("r1", "r2"))
        p1 = await self._fresh("r1")
        with patch("random.randint", return_value=0):
            ok, msg1 = await self.raid.challenge(p1)
            self.assertTrue(ok, msg1)
            ok, msg2 = await self.raid.challenge(await self._fresh("r1"))
            self.assertTrue(ok, msg2)
        self.assertIn("妖王令 +1", msg1)
        self.assertIn("当前 1 枚", msg1)
        self.assertIn("当前 2 枚", msg2)
        self.assertEqual(await self.db.ext.get_system_config("brotherhood_raid_token_r1"), "2")
        panel = await self.raid.get_panel(await self._fresh("r1"))
        self.assertIn("妖王令：2 枚", panel)

        # 不足 3 枚无法兑换强化石
        ok, msg = await self.raid.exchange(p1, "强化石")
        self.assertFalse(ok)
        self.assertIn("妖王令不足", msg)
        self.assertEqual((await self._fresh("r1")).get_storage_ring_items(), {})

        # 未知兑换项返回兑换列表
        ok, msg = await self.raid.exchange(p1, "仙玉")
        self.assertFalse(ok)
        self.assertIn("未找到兑换项", msg)
        self.assertIn("洗练石", msg)

        # 6 枚换洗练石；同步玩家快照
        await self.db.ext.set_system_config("brotherhood_raid_token_r1", "6")
        p_snap = await self._fresh("r1")
        ok, msg = await self.raid.exchange(p_snap, "洗练石")
        self.assertTrue(ok, msg)
        self.assertIn("消耗妖王令：6 枚（剩余 0 枚）", msg)
        self.assertEqual(p_snap.get_storage_ring_items(), {"洗练石": 1})
        self.assertEqual(await self.db.ext.get_system_config("brotherhood_raid_token_r1"), "0")

        # 并发兑换同一份 6 枚妖王令：仅 1 次成功
        await self.db.ext.set_system_config("brotherhood_raid_token_r1", "6")
        r = await asyncio.gather(
            self.raid.exchange(await self._fresh("r1"), "洗练石"),
            self.raid.exchange(await self._fresh("r1"), "洗练石"),
        )
        self.assertEqual(sum(1 for ok, _ in r if ok), 1, r)
        fresh = await self._fresh("r1")
        self.assertEqual(fresh.get_storage_ring_items(), {"洗练石": 2})
        self.assertEqual(await self.db.ext.get_system_config("brotherhood_raid_token_r1"), "0")

        # handler 解析：无参数看商店；带物品兑换
        await self.db.ext.set_system_config("brotherhood_raid_token_r1", "3")
        h = BrotherhoodRaidHandlers(self.db, self.raid)
        ev = FakeEvent("r1", "结义副本 兑换")
        async for _ in h.handle_raid(ev, "兑换"):
            pass
        self.assertIn("妖王令兑换", ev.replies[-1])
        ev2 = FakeEvent("r1", "结义副本 兑换 强化石")
        async for _ in h.handle_raid(ev2, "兑换 强化石"):
            pass
        self.assertIn("获得：强化石x1", ev2.replies[-1])
        self.assertIn("强化石", self.cm.items_data)
        self.assertIn("洗练石", self.cm.items_data)
        self.assertIn("空间石", self.cm.items_data)
        self.assertTrue(bh_id)

    # ===== 5. 灵兽繁育 · 撤回请求 =====

    async def test_pet_breed_outgoing_cancel_and_handler(self):
        await self._mk_player("pb1", gold=100000, items={"洗练石": 2, "强化石": 1})
        await self._mk_player("pb2", gold=0)
        await self._mk_pet("pb1")
        await self._mk_pet("pb2")
        p1 = await self._fresh("pb1")
        p2 = await self._fresh("pb2")
        ok, msg = await self.breed.send_request(p1, "pb2")
        self.assertTrue(ok, msg)
        panel1 = await self.breed.get_panel(p1)
        self.assertIn("我发出的请求", panel1)
        self.assertIn("发给 pb2", panel1)
        self.assertIn("/灵兽繁育 取消 pb2", panel1)
        panel2 = await self.breed.get_panel(p2)
        self.assertIn("来自 pb1", panel2)

        # 撤回自己的请求
        h = PetBreedHandlers(self.db, self.breed)
        ev = FakeEvent("pb1", "灵兽繁育 取消 pb2")
        async for _ in h.handle_breed(ev, "取消 pb2"):
            pass
        self.assertIn("已撤回", ev.replies[-1])
        panel1 = await self.breed.get_panel(await self._fresh("pb1"))
        self.assertIn("我发出的请求：暂无", panel1)
        panel2 = await self.breed.get_panel(await self._fresh("pb2"))
        self.assertNotIn("来自 pb1", panel2)
        ok, msg = await self.breed.cancel_request(await self._fresh("pb1"), "pb2")
        self.assertFalse(ok)
        self.assertIn("没有找到", msg)
        ok, msg = await self.breed.cancel_request(await self._fresh("pb1"), "pb1")
        self.assertFalse(ok)
        self.assertIn("不能取消", msg)

        # 重新发起并被接受后，发出列表同步清空
        ok, msg = await self.breed.send_request(await self._fresh("pb1"), "pb2")
        self.assertTrue(ok, msg)
        ok, msg = await self.breed.accept_request(await self._fresh("pb2"), "pb1")
        self.assertTrue(ok, msg)
        panel1 = await self.breed.get_panel(await self._fresh("pb1"))
        self.assertIn("我发出的请求：暂无", panel1)

    # ===== 6. 肉鸽秘境 · 跨日重置 / 新事件 =====

    async def test_roguelike_stale_run_and_new_events(self):
        await self._mk_player("rg1")
        stale_run = {
            "floor": 3, "max_floor": 5, "hp": 40, "max_hp": 100, "score": 30,
            "loot": {"exp": 100, "gold": 50, "items": {"强化石": 1}},
            "options": [
                {"key": "insight", "name": "古碑参悟", "desc": "安全", "risk": "低"},
                {"key": "spring", "name": "灵泉洗涤", "desc": "安全", "risk": "低"},
                {"key": "chest", "name": "遗宝秘匣", "desc": "中", "risk": "中"},
            ],
            "day": "20000101", "created": 0,
        }
        await self.db.ext.set_system_config(
            "roguelike_run_rg1", json.dumps(stale_run, ensure_ascii=False)
        )
        ok, msg = await self.rogue.start_run(await self._fresh("rg1"))
        self.assertTrue(ok, msg)
        self.assertIn("第 1/5 层", msg)
        run = await self.rogue.get_run("rg1")
        self.assertEqual(run["floor"], 1)
        self.assertEqual(run["day"], time.strftime("%Y%m%d"))
        self.assertEqual(len(run["options"]), 3)
        self.assertEqual(
            await self.db.ext.get_system_config(
                f"roguelike_daily_rg1_{time.strftime('%Y%m%d')}"
            ),
            "1",
        )

        # 新事件：古修洞府 / 药圃遗珍
        keys = {e["key"] for e in RoguelikeRiftManager.EVENTS}
        self.assertTrue({"relic", "pills"}.issubset(keys))
        base = {"hp": 100, "max_hp": 100, "score": 0, "loot": {"exp": 0, "gold": 0, "items": {}}}
        run_relic = json.loads(json.dumps(base))
        with patch("random.random", return_value=0.0):
            msg = self.rogue._resolve_option(run_relic, {"key": "relic", "name": "古修洞府"})
        self.assertEqual(run_relic["score"], 25)
        self.assertEqual(run_relic["loot"]["items"], {"空间石": 1})
        self.assertIn("空间石", msg)
        run_relic_fail = json.loads(json.dumps(base))
        with patch("random.random", return_value=0.99):
            self.rogue._resolve_option(run_relic_fail, {"key": "relic", "name": "古修洞府"})
        self.assertEqual(run_relic_fail["hp"], 85)
        self.assertEqual(run_relic_fail["score"], 5)

        run_pills = json.loads(json.dumps(base))
        with patch("random.random", return_value=0.0):
            msg = self.rogue._resolve_option(run_pills, {"key": "pills", "name": "药圃遗珍"})
        self.assertEqual(run_pills["score"], 15)
        self.assertEqual(run_pills["loot"]["gold"], 500)
        self.assertEqual(run_pills["loot"]["items"], {"强化石": 1})
        self.assertIn("强化石", msg)
        run_pills_fail = json.loads(json.dumps(base))
        with patch("random.random", return_value=0.99):
            self.rogue._resolve_option(run_pills_fail, {"key": "pills", "name": "药圃遗珍"})
        self.assertEqual(run_pills_fail["hp"], 90)
        self.assertEqual(run_pills_fail["score"], 5)
        self.assertIn("空间石", self.cm.items_data)
        self.assertIn("强化石", self.cm.items_data)

    # ===== 7. 组队秘境 · 失效队伍索引修复 =====

    async def test_team_rift_join_cleans_stale_index(self):
        await self._mk_player("tr1", level=0)
        await self._mk_player("tr2", level=0)
        await self._mk_player("tr3", level=0)
        ok, msg = await self.team.create_team(await self._fresh("tr1"), 1)
        self.assertTrue(ok, msg)
        ok, msg = await self.team.create_team(await self._fresh("tr2"), 1)
        self.assertTrue(ok, msg)
        tid = await self.db.ext.get_system_config("team_rift_of_tr2")
        # 模拟玩家残留指向不存在队伍的索引键
        await self.db.ext.set_system_config("team_rift_of_tr3", "99999")
        ok, msg = await self.team.join_team(await self._fresh("tr3"), tid)
        self.assertTrue(ok, msg)
        self.assertIn(f"加入队伍 #{tid}", msg)
        self.assertEqual(await self.db.ext.get_system_config("team_rift_of_tr3"), tid)
        raw = await self.db.ext.get_system_config(f"team_rift_team_{tid}")
        team = json.loads(raw)
        self.assertIn("tr3", team["members"])
        # 已在真实队伍中的玩家仍被拒绝重复加入
        ok, msg = await self.team.join_team(await self._fresh("tr3"), tid)
        self.assertFalse(ok)
        self.assertIn("不可重复加入", msg)

    # ===== 7. 持久键清理白名单 =====

    async def test_v3630_persistent_keys_survive_cleanup(self):
        await self.db.ext.set_system_config("brotherhood_raid_daily_old_20200101", "1")
        await self.db.ext.set_system_config("tea_party_host_old_20200101", "1")
        await self.db.ext.set_system_config("brotherhood_raid_token_keep", "6")
        await self.db.ext.set_system_config("tea_party_art_keep", "17")
        await self.db.ext.purge_dated_config_keys(days=8)
        self.assertIsNone(await self.db.ext.get_system_config("brotherhood_raid_daily_old_20200101"))
        self.assertIsNone(await self.db.ext.get_system_config("tea_party_host_old_20200101"))
        self.assertIsNotNone(await self.db.ext.get_system_config("brotherhood_raid_token_keep"))
        self.assertIsNotNone(await self.db.ext.get_system_config("tea_party_art_keep"))


if __name__ == "__main__":
    unittest.main()
