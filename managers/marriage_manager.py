# managers/marriage_manager.py
"""玩家结契系统 v1.0 - 玩家之间结为道侣（v3.20.0 新玩法）

与仙灵结缘（social_manager 的 npc 道侣）完全独立，是真实玩家之间的道侣关系：
- /结契 @人 发起（发起者耗 5000 灵石礼金），对方 300 秒内 /接受结契
- 结契关系存 system_config：marriage_{uid}（JSON），双向各一条
- 羁绊值 bond 随双修/共同历练增长（主控调用 add_bond），提供修为加成
- /解除结契 需 10000 灵石分手费

约定：
- 状态全存 system_config（JSON），不建新表
- 全中文 + emoji
- 主控负责指令注册与 @ 解析（解析出 target: Player 后调用 propose）
"""

import json
import time
from datetime import datetime
from typing import Optional, Tuple, Dict

from astrbot.api import logger

from ..data.data_manager import DataBase
from ..models import Player

__all__ = ["MarriageManager"]

# 数值水位
PROPOSAL_COST = 5000        # 结契礼金（发起者支付）
GIFT_EXP = 20000            # 结契成功双方各得修为贺礼
DIVORCE_COST = 10000        # 解除结契分手费
REQUEST_EXPIRE = 300        # 结契请求有效期（秒）
BOND_PER = 0.001            # 每 1 点羁绊的加成系数
BOND_BONUS_CAP = 0.05       # 加成上限 5%


class MarriageManager:
    """玩家结契（玩家间道侣）"""

    def __init__(self, db: DataBase, storage_ring_mgr=None):
        self.db = db
        # v3.46.0：仙侣送礼需要储物戒取放物品
        self.storage_ring_mgr = storage_ring_mgr

    # ===== 存取 =====

    def _marriage_key(self, uid: str) -> str:
        return f"marriage_{uid}"

    def _req_key(self, uid: str) -> str:
        return f"marriage_req_{uid}"

    async def _load_marriage(self, uid: str) -> Optional[Dict]:
        raw = await self.db.ext.get_system_config(self._marriage_key(uid))
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, TypeError, ValueError):
            return None

    async def _save_marriage(self, uid: str, partner_id: str, since: int, bond: int = 0):
        await self.db.ext.set_system_config(
            self._marriage_key(uid),
            json.dumps(
                {"partner_id": partner_id, "since": since, "bond": bond},
                ensure_ascii=False,
            ),
        )

    async def _load_req(self, uid: str) -> Optional[Dict]:
        raw = await self.db.ext.get_system_config(self._req_key(uid))
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, TypeError, ValueError):
            return None

    async def _save_req(self, uid: str, req: Optional[Dict]):
        await self.db.ext.set_system_config(
            self._req_key(uid), json.dumps(req, ensure_ascii=False) if req else ""
        )

    # ===== 公开方法 =====

    async def propose(self, player: Player, target: Player) -> Tuple[bool, str]:
        """/结契 @人：发起结契请求（发起者耗 5000 灵石礼金）"""
        try:
            me = player.user_id
            other = target.user_id
            if me == other:
                return False, "❌ 不能与自己结契，道侣岂能是另一个自己？"

            await self.db.ext.ensure_system_config_table()
            fresh_gold = int(getattr(player, "gold", 0) or 0)
            proposer_name = player.user_name or me[:8]
            await self.db.begin_immediate()
            try:
                fresh = await self.db.get_player_by_id(me)
                if not fresh:
                    await self.db.conn.rollback()
                    return False, "❌ 道友尚未踏入仙途。"
                fresh_gold = int(getattr(fresh, "gold", 0) or 0)
                if fresh.user_name:
                    proposer_name = fresh.user_name
                if await self._load_marriage(me):
                    await self.db.conn.rollback()
                    return False, "❌ 你已与一位道侣结契，道途不可三心二意。"
                if await self._load_marriage(other):
                    await self.db.conn.rollback()
                    return False, (
                        f"❌ 【{target.user_name or other[:8]}】已与一位道侣结契，姻缘已被斩断。"
                    )

                req_key = self._req_key(other)
                raw_req = await self.db.ext.get_system_config(req_key)
                now = int(time.time())
                if raw_req:
                    try:
                        pending = json.loads(raw_req)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        pending = None
                    if (
                        isinstance(pending, dict)
                        and now - int(pending.get("ts", 0) or 0) <= REQUEST_EXPIRE
                    ):
                        await self.db.conn.rollback()
                        return False, (
                            f"❌ 【{target.user_name or other[:8]}】已有待确认的结契请求，"
                            f"请稍后再试（请求 5 分钟内有效）。"
                        )

                cursor = await self.db.conn.execute(
                    "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                    (PROPOSAL_COST, me, PROPOSAL_COST)
                )
                if cursor.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, (
                        f"❌ 结契需 {PROPOSAL_COST:,} 灵石礼金，"
                        f"你当前持有 {fresh_gold:,}，灵石不足。"
                    )

                req = {
                    "proposer_id": me,
                    "proposer_name": proposer_name,
                    "target_id": other,
                    "ts": now,
                }
                await self.db.ext.set_system_config(
                    req_key, json.dumps(req, ensure_ascii=False), commit=False
                )
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise

            fresh_after = await self.db.get_player_by_id(me)
            if fresh_after:
                player.gold = int(fresh_after.gold or 0)
            else:
                player.gold = max(0, fresh_gold - PROPOSAL_COST)
            remain_min = REQUEST_EXPIRE // 60
            return True, (
                f"💌 结契请求已送达！\n"
                f"━━━━━━━━━━━━━━━\n"
                f"【{proposer_name}】愿与【{target.user_name or other[:8]}】"
                f"结为道侣，同证长生！\n"
                f"💰 发起者已支付礼金 {PROPOSAL_COST:,} 灵石\n"
                f"⏳ 有效期 {remain_min} 分钟\n"
                f"💡 请对方发送 /接受结契 应允（双方各得 {GIFT_EXP:,} 修为贺礼）"
            )
        except Exception as e:
            logger.error(f"[玩家结契] 发起失败: {e}")
            return False, "❌ 结契失败，请稍后再试。"

    async def accept(self, player: Player) -> Tuple[bool, str]:
        """/接受结契：接受待确认请求，双向写入并双方各得 2 万修为贺礼"""
        try:
            me = player.user_id
            req = await self._load_req(me)
            if not req:
                return False, "❌ 你没有待确认的结契请求。"
            if int(time.time()) - req.get("ts", 0) > REQUEST_EXPIRE:
                await self._save_req(me, None)
                return False, "⌛ 结契请求已过期（300 秒内未应允）。"

            proposer_id = req.get("proposer_id", "")
            if not proposer_id or proposer_id == me:
                await self._save_req(me, None)
                return False, "❌ 该结契请求无效。"
            # 再次校验双方均未结契（防止请求期间另有结契）
            if await self._load_marriage(me) or await self._load_marriage(proposer_id):
                await self.db.ext.syscfg_cas(self._req_key(me), "", json.dumps(req, ensure_ascii=False))
                return False, "❌ 双方中已有人另结道侣，此段姻缘作罢。"

            # v3.56.0 修复：清空请求、双向写入婚契、发放贺礼放进同一事务，并在事务内复核
            # 请求内容与双方婚契状态（原实现 CAS 清请求后分多步提交：并发接受两份不同请求时
            # 可让一方同时拥有两个道侣并覆盖婚契；中途失败会丢婚契或丢贺礼）
            await self.db.ext.ensure_system_config_table()
            req_key = self._req_key(me)
            await self.db.begin_immediate()
            try:
                raw_req2 = await self.db.ext.get_system_config(req_key)
                try:
                    req2 = json.loads(raw_req2) if raw_req2 else None
                except (json.JSONDecodeError, TypeError, ValueError):
                    req2 = None
                if not isinstance(req2, dict):
                    await self.db.conn.rollback()
                    return False, "❌ 该请求已被处理。"
                if int(time.time()) - int(req2.get("ts", 0)) > REQUEST_EXPIRE:
                    await self.db.conn.execute("DELETE FROM system_config WHERE key = ?", (req_key,))
                    await self.db.conn.commit()
                    return False, "⌛ 结契请求已过期（300 秒内未应允）。"
                proposer_id = req2.get("proposer_id", "")
                if not proposer_id or proposer_id == me:
                    await self.db.conn.execute("DELETE FROM system_config WHERE key = ?", (req_key,))
                    await self.db.conn.commit()
                    return False, "❌ 该结契请求无效。"

                # 事务内复核双方均无婚契
                for _uid in (me, proposer_id):
                    async with self.db.conn.execute(
                        "SELECT value FROM system_config WHERE key = ?",
                        (self._marriage_key(_uid),)
                    ) as cur:
                        _row = await cur.fetchone()
                    if _row and _row[0]:
                        try:
                            _m = json.loads(_row[0])
                        except (json.JSONDecodeError, TypeError, ValueError):
                            _m = None
                        if isinstance(_m, dict) and _m.get("partner_id"):
                            await self.db.conn.execute(
                                "UPDATE system_config SET value = '', updated_at = ? WHERE key = ? AND value = ?",
                                (int(time.time()), req_key, raw_req2)
                            )
                            await self.db.conn.commit()
                            return False, "❌ 双方中已有人另结道侣，此段姻缘作罢。"

                # CAS 清空请求（基于事务内读到的原始文本）
                cleared = await self.db.conn.execute(
                    "UPDATE system_config SET value = '', updated_at = ? WHERE key = ? AND value = ?",
                    (int(time.time()), req_key, raw_req2)
                )
                if cleared.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, "❌ 该请求已被处理。"

                now = int(time.time())
                for _a, _b in ((me, proposer_id), (proposer_id, me)):
                    _val = json.dumps({"partner_id": _b, "since": now, "bond": 0}, ensure_ascii=False)
                    await self.db.conn.execute(
                        "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = ?",
                        (self._marriage_key(_a), _val, now, _val, now)
                    )

                # 双方各得 2 万修为贺礼（事务内挂账）
                await self.db.add_player_exp(me, GIFT_EXP, commit=False)
                await self.db.add_player_exp(proposer_id, GIFT_EXP, commit=False)
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise

            fresh_me = await self.db.get_player_by_id(me)
            if fresh_me:
                player.experience = int(fresh_me.experience or 0)
            since_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")
            return True, (
                f"💞 结契礼成！\n"
                f"━━━━━━━━━━━━━━━\n"
                f"【{req.get('proposer_name', proposer_id[:8])}】与"
                f"【{player.user_name or me[:8]}】于 {since_str} 结为道侣！\n"
                f"天地为证，日月为鉴，愿二位同证大道。\n"
                f"🎁 双方各获得 {GIFT_EXP:,} 修为贺礼\n"
                f"💗 羁绊值随双修/共同历练增长（每 100 羁绊 +1% 修为，上限 5%）\n"
                f"💡 /结契信息 查看道侣羁绊 · /解除结契 需 {DIVORCE_COST:,} 灵石分手费"
            )
        except Exception as e:
            logger.error(f"[玩家结契] 接受失败: {e}")
            return False, "❌ 接受失败，请稍后再试。"

    async def divorce(self, player: Player) -> Tuple[bool, str]:
        """/解除结契：支付 10000 灵石分手费，双向删除"""
        try:
            me = player.user_id
            marriage = await self._load_marriage(me)
            if not marriage:
                return False, "❌ 你尚未与任何道侣结契。"
            # v3.56.0 修复：事务内重读婚契、条件扣费并原子清除双方婚契
            # （原实现用旧快照直接扣款+无条件清键：并发 /解除结契 可重复扣费，
            #  且对方若已另结新缘会被误清；中途失败导致扣了钱婚契还在）
            # v3.82.0：移除过期余额预检，余额与提示统一按事务内最新 DB 值
            await self.db.ext.ensure_system_config_table()
            fresh_player = None
            await self.db.begin_immediate()
            try:
                raw_me = await self.db.ext.get_system_config(self._marriage_key(me))
                try:
                    m = json.loads(raw_me) if raw_me else None
                except (json.JSONDecodeError, TypeError, ValueError):
                    m = None
                if not isinstance(m, dict) or not m.get("partner_id"):
                    await self.db.conn.rollback()
                    return False, "❌ 你尚未与任何道侣结契。"
                partner_id = m.get("partner_id", "")
                fresh_player = await self.db.get_player_by_id(me)
                if not fresh_player:
                    await self.db.conn.rollback()
                    return False, "❌ 玩家数据异常，无法解除结契。"
                cursor = await self.db.conn.execute(
                    "UPDATE players SET gold = gold - ? WHERE user_id = ? AND gold >= ?",
                    (DIVORCE_COST, me, DIVORCE_COST)
                )
                if cursor.rowcount == 0:
                    await self.db.conn.rollback()
                    return False, (
                        f"❌ 解除结契需 {DIVORCE_COST:,} 灵石分手费，"
                        f"你当前持有 {int(fresh_player.gold or 0):,}，灵石不足。"
                    )
                await self.db.conn.execute(
                    "DELETE FROM system_config WHERE key = ?", (self._marriage_key(me),)
                )
                # 仅当对方婚契仍指向自己时才清除，避免误删对方的新婚契
                if partner_id:
                    raw_p = await self.db.ext.get_system_config(self._marriage_key(partner_id))
                    try:
                        pd = json.loads(raw_p) if raw_p else None
                    except (json.JSONDecodeError, TypeError, ValueError):
                        pd = None
                    if isinstance(pd, dict) and pd.get("partner_id") == me:
                        await self.db.conn.execute(
                            "DELETE FROM system_config WHERE key = ?", (self._marriage_key(partner_id),)
                        )
                # 同步清除可能残留的未过期请求
                await self.db.conn.execute(
                    "DELETE FROM system_config WHERE key = ?", (self._req_key(me),)
                )
                await self.db.conn.commit()
            except Exception:
                await self.db.conn.rollback()
                raise
            fresh_after = await self.db.get_player_by_id(me)
            if fresh_after:
                player.gold = int(fresh_after.gold or 0)
            elif fresh_player:
                player.gold = max(0, int(fresh_player.gold or 0) - DIVORCE_COST)

            return True, (
                f"💔 缘尽情断，结契已解除。\n"
                f"━━━━━━━━━━━━━━━\n"
                f"💸 你支付了 {DIVORCE_COST:,} 灵石分手费\n"
                f"🕊️ 往后各自修行，道途珍重。\n"
                f"💡 不必难过，天涯何处无芳草。"
            )
        except Exception as e:
            logger.error(f"[玩家结契] 解除失败: {e}")
            return False, "❌ 解除失败，请稍后再试。"

    async def get_partner_id(self, uid: str) -> Optional[str]:
        """查询结契对象 uid（供主控挂加成，无副作用）"""
        try:
            marriage = await self._load_marriage(uid)
            return marriage.get("partner_id") if marriage else None
        except Exception as e:
            logger.error(f"[玩家结契] 查询伴侣失败: {e}")
            return None

    async def bond_bonus(self, player: Player) -> float:
        """修为加成 = min(0.05, 羁绊 * 0.001)，每 100 羁绊 +1%，上限 5%"""
        try:
            marriage = await self._load_marriage(player.user_id)
            if not marriage:
                return 0.0
            bond = marriage.get("bond", 0)
            try:
                bond = int(bond)
            except (TypeError, ValueError):
                bond = 0
            return min(BOND_BONUS_CAP, max(0, bond) * BOND_PER)
        except Exception as e:
            logger.error(f"[玩家结契] 计算加成失败: {e}")
            return 0.0

    async def add_bond(self, uid_a: str, uid_b: str, n: int = 1):
        """羁绊值增长接口：主控在双修/共同历练后调用（无副作用、异常安全）"""
        try:
            if n <= 0 or uid_a == uid_b:
                return
            if await self.db.get_player_by_id(uid_a) is None:
                return
            if await self.db.get_player_by_id(uid_b) is None:
                return
            for uid, other in ((uid_a, uid_b), (uid_b, uid_a)):
                # v3.56.0 修复：羁绊值改 CAS 重试累加（原实现读-改-写整段覆写，
                # 双修/送礼/共同历练并发时会互相覆盖丢羁绊）
                key = self._marriage_key(uid)
                for _ in range(5):
                    raw = await self.db.ext.get_system_config(key)
                    if not raw:
                        break
                    try:
                        marriage = json.loads(raw)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        break
                    if not isinstance(marriage, dict) or marriage.get("partner_id") != other:
                        break
                    try:
                        bond = int(marriage.get("bond", 0)) + n
                    except (TypeError, ValueError):
                        bond = n
                    marriage["bond"] = bond
                    if await self.db.ext.syscfg_cas(
                        key, json.dumps(marriage, ensure_ascii=False), raw
                    ):
                        break
        except Exception as e:
            logger.error(f"[玩家结契] 增加羁绊失败: {e}")

    # ===== v3.46.0 仙侣送礼 =====

    GIFT_BOND = 2          # 送礼双方羁绊 +2
    GIFT_DAILY = 1         # 每日限赠 1 次

    @staticmethod
    def _gift_key(uid: str) -> str:
        import time
        return f"marrigift_{uid}_{time.strftime('%Y%m%d')}"

    async def send_gift(self, player: Player, item_name: str,
                        storage_ring_mgr) -> Tuple[bool, str]:
        """/仙侣送礼 <物品名>：从自己储物戒赠一件物品给结契道侣，双方羁绊 +2。"""
        me = player.user_id
        partner_id = await self.get_partner_id(me)
        if not partner_id:
            return False, "💔 你尚未与道侣结契。/结契 @道友 先定情缘。"
        item_name = (item_name or "").strip()
        if not item_name:
            return False, "❌ 请指定要赠予的物品：/仙侣送礼 <物品名>（从你的储物戒赠出）"

        if not storage_ring_mgr:
            return False, "❌ 储物戒系统未加载，送礼失败（名额已退回）。"

        # v3.82.0：每日名额占用、物品转移与落库合并单事务，失败整体回滚
        await self.db.ext.ensure_system_config_table()
        gift_key = self._gift_key(me)
        try:
            await self.db.begin_immediate()
        except Exception as e:
            logger.error(f"[玩家结契] 开启送礼事务失败: {e}")
            return False, "❌ 送礼系统正忙，请稍后再试。"
        ext_ok = False
        item_taken = False
        try:
            raw_gift = await self.db.ext.get_system_config(gift_key)
            used = int(raw_gift) if raw_gift and str(raw_gift).lstrip("-").isdigit() else 0
            if used >= self.GIFT_DAILY:
                await self.db.conn.rollback()
                return False, "❌ 今日已赠过仙礼——情意贵在长久，明日再送。"
            fresh_me = await self.db.get_player_by_id(me)
            fresh_partner = await self.db.get_player_by_id(partner_id)
            if not fresh_me or not fresh_partner:
                await self.db.conn.rollback()
                return False, "❌ 道侣数据异常，送礼失败（名额已退回）。"
            try:
                ok, msg = await storage_ring_mgr.retrieve_item(
                    fresh_me, item_name, 1, external_transaction=True
                )
                ext_ok = True
            except TypeError:
                # 兼容不支持 external_transaction 的储物戒实现（如测试桩）
                ok, msg = await storage_ring_mgr.retrieve_item(fresh_me, item_name, 1)
            if not ok:
                await self.db.conn.rollback()
                return False, f"❌ 赠送失败：你的储物戒里没有【{item_name}】x1。"
            item_taken = True
            ok2, msg2 = await storage_ring_mgr.store_item(
                fresh_partner, item_name, 1, silent=True, external_transaction=True
            )
            if not ok2:
                await self.db.conn.rollback()
                if item_taken and not ext_ok:
                    await storage_ring_mgr.store_item(player, item_name, 1, silent=True)
                return False, f"❌ 道侣储物戒已满，礼物已退回（{msg2}）"
            await self.db.update_player_fields(
                fresh_me.user_id, storage_ring_items=fresh_me.storage_ring_items, commit=False
            )
            await self.db.update_player_fields(
                fresh_partner.user_id, storage_ring_items=fresh_partner.storage_ring_items, commit=False
            )
            await self.db.ext.set_system_config(gift_key, str(used + 1), commit=False)
            await self.db.conn.commit()
        except Exception:
            try:
                await self.db.conn.rollback()
            except Exception:
                pass
            if item_taken and not ext_ok:
                try:
                    await storage_ring_mgr.store_item(player, item_name, 1, silent=True)
                except Exception:
                    pass
            raise
        partner = fresh_partner
        try:
            player.set_storage_ring_items(fresh_me.get_storage_ring_items())
            partner.set_storage_ring_items(fresh_partner.get_storage_ring_items())
        except Exception:
            pass

        await self.add_bond(me, partner_id, self.GIFT_BOND)
        # v3.49.0 周报记录
        try:
            import time as _t
            await self.db.ext.syscfg_adjust_number(f"weekly_gift_{me}_{_t.strftime('%G-W%V')}", 1)
        except Exception:
            pass
        marriage = await self._load_marriage(me)
        bond_now = marriage.get("bond", 0) if marriage else 0
        pname = partner.user_name or partner_id[:8]

        try:
            from .enhance_systems import MailboxManager
            await MailboxManager(self.db).send(
                partner_id, "仙侣馈赠",
                f"你的道侣【{player.user_name or me[:8]}】送来一份【{item_name}】，情意深重。"
            )
        except Exception:
            pass

        return True, (
            f"💝 仙礼已送达！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"【{item_name}】x1 已放入 {pname} 的储物戒\n"
            f"💞 双方羁绊 +{self.GIFT_BOND}（当前 {bond_now}）\n"
            f"💡 羁绊提供修为加成（每 100 点 +1%，上限 5%），/仙侣共修 亦可培养\n"
            f"⏳ 每日限赠 1 次"
        )

    async def handle_info(self, player: Player, event) -> str:
        """/结契信息：查看伴侣、结契天数、羁绊与加成"""
        try:
            me = player.user_id
            marriage = await self._load_marriage(me)
            if not marriage:
                return (
                    "💔 你尚未与任何道侣结契。\n"
                    "💡 /结契 @道友 向心仪之人发起结契（礼金 5000 灵石）"
                )

            partner_id = marriage.get("partner_id", "")
            since = marriage.get("since", 0)
            days = max(0, (int(time.time()) - since) // 86400) if since else 0
            try:
                bond = int(marriage.get("bond", 0))
            except (TypeError, ValueError):
                bond = 0
            bonus = min(BOND_BONUS_CAP, bond * BOND_PER)

            # 查道号（容错：查不到就显示 uid 前 8 位）
            partner_name = partner_id[:8] if partner_id else "???"
            if partner_id:
                try:
                    partner = await self.db.get_player_by_id(partner_id)
                    if partner:
                        partner_name = partner.user_name or partner_name
                except Exception:
                    pass

            since_str = (
                datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M")
                if since else "未知"
            )
            return (
                f"💞 结契信息\n"
                f"━━━━━━━━━━━━━━━\n"
                f"💑 道侣：【{partner_name}】\n"
                f"📅 结契于：{since_str}（已相伴 {days} 天）\n"
                f"💗 羁绊值：{bond}（每 100 羁绊 +1% 修为）\n"
                f"✨ 修为加成：+{bonus * 100:.1f}%\n"
                f"━━━━━━━━━━━━━━━\n"
                f"💡 多与道侣双修/共同历练可提升羁绊"
            )
        except Exception as e:
            logger.error(f"[玩家结契] 信息查询失败: {e}")
            return "❌ 查询失败，请稍后再试。"

    async def handle_pending(self, player: Player, event) -> str:
        """/接受结契 的入口：如有待确认请求直接走 accept 完成展示"""
        try:
            ok, text = await self.accept(player)
            return text
        except Exception as e:
            logger.error(f"[玩家结契] 处理接受失败: {e}")
            return "❌ 处理失败，请稍后再试。"
