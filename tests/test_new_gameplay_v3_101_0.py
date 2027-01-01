# tests/test_new_gameplay_v3_101_0.py
"""v3.101.0 玩法深化与修正（第三十九批）：科举/道侣试炼/奇遇/丹药图鉴/玩家悬赏幽灵玩家防护"""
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
QuizManager = _imp("managers.quiz_manager").QuizManager
CoupleQuestManager = _imp("managers.couple_quest_manager").CoupleQuestManager
EncounterManager = _imp("managers.encounter_manager").EncounterManager
PillCodexManager = _imp("managers.pill_codex_manager").PillCodexManager
PlayerBountyManager = _imp("managers.player_bounty_manager").PlayerBountyManager


class NewGameplayV31010Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = DataBase(os.path.join(self._tmp.name, "v31010.db"))
        await self.db.connect()
        await MigrationManager(self.db.conn, None).migrate()
        await self.db.ext.ensure_system_config_table()
        self.cm = ConfigManager(ROOT)
        self.ring = StorageRingManager(self.db, self.cm)
        self.quiz = QuizManager(self.db)
        self.couple = CoupleQuestManager(self.db)
        self.encounter = EncounterManager(self.db, self.ring)
        self.bounty = PlayerBountyManager(self.db)

    async def asyncTearDown(self):
        try:
            await self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    async def _mk_player(self, uid, gold=0, exp=0, level=5, hp=1000, karma=0, items=None):
        p = Player(
            user_id=uid, user_name=uid, level_index=level, gold=gold,
            experience=exp, hp=hp, karma=karma,
        )
        p.set_storage_ring_items(items or {})
        p.set_pills_inventory({})
        await self.db.create_player(p)
        return await self.db.get_player_by_id(uid)

    async def _fresh(self, uid):
        return await self.db.get_player_by_id(uid)

    async def _mk_companion(self, uid, npc="青璃"):
        await self.db.conn.execute(
            "INSERT INTO npc_partners (user_id, npc_id, bond, daily_time, created_at) "
            "VALUES (?, ?, 0, 0, ?)",
            (uid, npc, int(time.time())),
        )
        await self.db.conn.commit()

    # ===== 1. 科举开考：玩家缺失时拒绝，不占次数/不建会话 =====

    async def test_quiz_start_rejects_missing_player(self):
        await self._mk_player("qz_start_gone", exp=0)
        stale = await self._fresh("qz_start_gone")
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("qz_start_gone",))
        await self.db.conn.commit()
        ok, msg = await self.quiz.start(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNone(await self.db.ext.get_system_config(self.quiz._cnt_key("qz_start_gone")))
        self.assertIsNone(
            await self.db.ext.get_system_config(self.quiz._session_key("qz_start_gone"))
        )

    # ===== 2. 科举作答：玩家缺失时拒绝，不推进作答/不发奖 =====

    async def test_quiz_answer_rejects_missing_player(self):
        await self._mk_player("qz_ans_gone", exp=0)
        ok, msg = await self.quiz.start(await self._fresh("qz_ans_gone"))
        self.assertTrue(ok, msg)
        skey = self.quiz._session_key("qz_ans_gone")
        session = json.loads(await self.db.ext.get_system_config(skey))
        q = session["questions"][0]
        choice = self.quiz.LETTERS[q["answer"]]
        stale = await self._fresh("qz_ans_gone")
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("qz_ans_gone",))
        await self.db.conn.commit()
        ok, msg = await self.quiz.answer(stale, 1, choice)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(skey))
        self.assertEqual(after.get("answers_given"), {})
        self.assertEqual(stale.experience, 0)

    # ===== 3. 道侣试炼领取：玩家缺失时拒绝，不占领取标记 =====

    async def test_couple_claim_rejects_missing_player(self):
        await self._mk_player("cq_claim_gone", gold=0, exp=0)
        await self._mk_companion("cq_claim_gone")
        key = self.couple._quest_key("cq_claim_gone")
        quest = {
            "action": "dual", "target": 1, "text": "本周与道侣完成 1 次双修",
            "progress": 1, "claimed": False, "npc": "青璃",
        }
        await self.db.ext.set_system_config(key, json.dumps(quest, ensure_ascii=False))
        stale = await self._fresh("cq_claim_gone")
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("cq_claim_gone",))
        await self.db.conn.commit()
        ok, msg = await self.couple.claim(stale)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertFalse(after.get("claimed"), "玩家缺失时不应占用当周领取标记")

    # ===== 4. 道侣试炼进度：玩家缺失时不推进任务 =====

    async def test_couple_record_action_rejects_missing_player(self):
        await self._mk_player("cq_rec_gone")
        await self._mk_companion("cq_rec_gone")
        key = self.couple._quest_key("cq_rec_gone")
        quest = {
            "action": "dual", "target": 2, "text": "本周与道侣完成 2 次双修",
            "progress": 0, "claimed": False, "npc": "青璃",
        }
        await self.db.ext.set_system_config(key, json.dumps(quest, ensure_ascii=False))
        stale = await self._fresh("cq_rec_gone")
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("cq_rec_gone",))
        await self.db.conn.commit()
        await self.couple.record_action(stale, "dual", 1)
        after = json.loads(await self.db.ext.get_system_config(key))
        self.assertEqual(after.get("progress"), 0, "玩家缺失时不应推进道侣试炼进度")

    # ===== 5. 奇遇选择：玩家缺失时拒绝，保留奇遇不结算 =====

    async def test_encounter_resolve_choice_rejects_missing_player(self):
        await self._mk_player("en_choice_gone", level=5)
        key = self.encounter._storage_key("en_choice_gone")
        payload = {"key": "🏔️ 上古洞府", "expire": int(time.time()) + 180}
        await self.db.ext.set_system_config(key, json.dumps(payload, ensure_ascii=False))
        stale = await self._fresh("en_choice_gone")
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("en_choice_gone",))
        await self.db.conn.commit()
        ok, msg = await self.encounter.resolve_choice(stale, 2)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        self.assertIsNotNone(await self.db.ext.get_system_config(key), "玩家缺失时不应清除奇遇")

    # ===== 6. 奇遇触发：玩家缺失时不生成奇遇 =====

    async def test_encounter_maybe_trigger_rejects_missing_player(self):
        await self._mk_player("en_trigger_gone", level=5)
        stale = await self._fresh("en_trigger_gone")
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("en_trigger_gone",))
        await self.db.conn.commit()
        event = self.encounter.events["🏔️ 上古洞府"]
        with patch("random.randint", return_value=1), \
                patch("random.choice", return_value=event):
            msg = await self.encounter.maybe_trigger(stale, base_chance=100)
        self.assertIsNone(msg)
        self.assertIsNone(
            await self.db.ext.get_system_config(self.encounter._storage_key("en_trigger_gone"))
        )

    # ===== 7. 丹药图鉴收录：玩家缺失时不写档案 =====

    async def test_pill_codex_record_rejects_missing_player(self):
        codex = PillCodexManager(self.db, {}, self.cm)
        await self._mk_player("pc_rec_gone")
        stale = await self._fresh("pc_rec_gone")
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("pc_rec_gone",))
        await self.db.conn.commit()
        ok = await codex.record(stale, "丹A")
        self.assertFalse(ok)
        self.assertIsNone(await self.db.ext.get_system_config("pillcodex_pc_rec_gone"))

    # ===== 8. 丹药图鉴档位：玩家缺失时不占领取标记/不虚报奖励 =====

    async def test_pill_codex_tier_claim_rejects_missing_player(self):
        codex = PillCodexManager(
            self.db,
            {"PILL_CODEX": {"TIER_REWARDS": [[100, 500, 1000]]}},
            self.cm,
        )
        codex._catalog_override = ["丹A", "丹B", "丹C", "丹D"]
        await self._mk_player("pc_tier_gone", gold=0, exp=0)
        await self.db.ext.set_system_config(
            "pillcodex_pc_tier_gone",
            json.dumps(["丹A", "丹B", "丹C", "丹D"], ensure_ascii=False),
        )
        stale = await self._fresh("pc_tier_gone")
        await self.db.conn.execute("DELETE FROM players WHERE user_id = ?", ("pc_tier_gone",))
        await self.db.conn.commit()
        text = await codex.view(stale)
        self.assertNotIn("档达成", text)
        self.assertIsNone(
            await self.db.ext.get_system_config("pillcodex_claim_pc_tier_gone_100")
        )
        self.assertEqual(stale.gold, 0)

    # ===== 9. 玩家悬赏接单：幽灵玩家不能占坑接单 =====

    async def test_player_bounty_take_rejects_missing_player(self):
        poster = await self._mk_player("pbt_poster", gold=5000)
        ok, msg = await self.bounty.post(poster, "采集灵草", 2000)
        self.assertTrue(ok, msg)
        ghost = Player(user_id="pbt_ghost", user_name="pbt_ghost", gold=0)
        ghost.set_storage_ring_items({})
        ghost.set_pills_inventory({})
        ok, msg = await self.bounty.take(ghost, 1)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        pool = json.loads(await self.db.ext.get_system_config("pblty_pool"))
        self.assertIsNone(pool[0].get("taken_by"), "幽灵玩家不应占坑接单")

    # ===== 10. 玩家悬赏完成：幽灵接单者不能摘单吞托管赏金 =====

    async def test_player_bounty_verify_rejects_missing_taker(self):
        poster = await self._mk_player("pbv_poster", gold=5000)
        ok, msg = await self.bounty.post(poster, "采集灵草", 2000)
        self.assertTrue(ok, msg)
        pool = json.loads(await self.db.ext.get_system_config("pblty_pool"))
        pool[0]["taken_by"] = "pbv_ghost"
        pool[0]["taken_name"] = "pbv_ghost"
        pool[0]["taken_at"] = int(time.time()) - 20 * 60
        await self.db.ext.set_system_config("pblty_pool", json.dumps(pool, ensure_ascii=False))
        ghost = Player(user_id="pbv_ghost", user_name="pbv_ghost", gold=0)
        ghost.set_storage_ring_items({})
        ghost.set_pills_inventory({})
        ok, msg = await self.bounty.verify_and_pay(ghost, 1)
        self.assertFalse(ok)
        self.assertIn("玩家数据不存在", msg)
        after = json.loads(await self.db.ext.get_system_config("pblty_pool"))
        self.assertEqual(len(after), 1, "幽灵接单者不应摘除悬赏")
        self.assertEqual(after[0]["id"], 1)


if __name__ == "__main__":
    unittest.main()
