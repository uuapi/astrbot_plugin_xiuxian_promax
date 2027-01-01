# managers/world_boss_manager.py
import time
import random
from typing import Tuple
from astrbot.api import logger
from ..data import DataBase
from ..models import Player

__all__ = ["WorldBossManager"]

class WorldBossManager:
    """全服世界Boss管理器 - 动态水位与防膨胀机制"""

    BOSS_NAMES = ["深渊魔龙", "远古天魔", "九幽冥王", "吞天巨兽", "血海老祖"]

    def __init__(self, db: DataBase, config_manager, storage_ring_mgr):
        self.db = db
        self.config_manager = config_manager
        self.storage_ring_mgr = storage_ring_mgr
        self.last_challenge_ok = {}   # user_id -> bool，供任务进度判定（按用户隔离，防并发覆盖）
        self.last_settle_msg = {}     # user_id -> 结算广播文本
        self.last_milestone_msg = {}  # user_id -> 里程碑播报文本

    HP_RATIO = 0.60  # v6.19：Boss血量 = 全服玩家战力总和的 60%

    async def calculate_total_power(self) -> Tuple[int, int]:
        """计算全服玩家战力总和（含装备/称号加成的综合战力口径）
        返回 (总战力, 参与人数)"""
        players = await self.db.get_all_players()
        if not players:
            return 500_000, 0

        total = 0
        count = 0
        for p in players:
            # 战力口径与排行榜一致：物伤+法伤+双防+精神力/10，再叠加修为基数
            power = (p.experience + p.physical_damage + p.magic_damage +
                     p.physical_defense + p.magic_defense + p.mental_power // 10)
            total += power
            count += 1
        if total <= 0:
            total, count = 500_000, 0
        return total, count

    async def calculate_dynamic_hp(self) -> Tuple[int, int]:
        """v6.19：Boss 血量 = 全服玩家战力总和的 60%（一周三刷，玩家合围可破）"""
        total_power, player_count = await self.calculate_total_power()
        target_hp = int(total_power * self.HP_RATIO)
        target_hp = max(500_000, min(target_hp, 10_000_000_000))
        return target_hp, player_count

    async def preannounce(self) -> str:
        """Boss 降临预告（提前 15 分钟广播）"""
        total_power, count = await self.calculate_total_power()
        hp = int(total_power * self.HP_RATIO)
        hp = max(500_000, min(hp, 10_000_000_000))
        name = random.choice(self.BOSS_NAMES)
        return (
            f"📣【天道预警】15 分钟后，【{name}】将降临人间！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"❤️ 预估血量：约 {hp:,}（全服战力总和的 60%）\n"
            f"👥 当前可战修士：{count} 位\n"
            f"━━━━━━━━━━━━━━━\n"
            f"💡 各位道友抓紧准备：修理法器（/强化）、备好丹药（/丹药背包）、\n"
            f"   检查五行克制（功法/武器名带金木水火土）\n"
            f"💡 15 分钟后发送 /挑战世界Boss 参与讨伐，排名奖励丰厚！"
        )

    async def spawn_boss(self) -> Tuple[bool, str]:
        """生成世界Boss"""
        now = int(time.time())
        max_hp, p_count = await self.calculate_dynamic_hp()
        boss_name = random.choice(self.BOSS_NAMES)
        expire_time = now + 86400 # 存活 24 小时

        # v3.56.0 修复：清理过期 Boss、检查是否已有存活、写入新 Boss 放进同一事务
        # （原实现"清过期→查存活→插入"分三次提交，并发触发会同时生成多个世界 Boss）
        await self.db.begin_immediate()
        try:
            # 先关闭已过期未击杀的Boss，否则 status=1 的死Boss会永久卡死生成
            await self.db.conn.execute(
                "UPDATE world_boss SET status = 2 WHERE status = 1 AND expire_time < ?",
                (now,)
            )
            async with self.db.conn.execute(
                "SELECT boss_id FROM world_boss WHERE status = 1 LIMIT 1"
            ) as cursor:
                if await cursor.fetchone():
                    await self.db.conn.rollback()
                    return False, "❌ 当前已有世界Boss存活！"
            await self.db.conn.execute(
                """INSERT INTO world_boss (boss_name, boss_level, max_hp, current_hp, atk, defense, spawn_time, expire_time)
                   VALUES (?, 2, ?, ?, ?, 50, ?, ?)""",
                (boss_name, max_hp, max_hp, int(max_hp * 0.001), now, expire_time)
            )
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise

        return True, (
            f"🌪️ 【天道警示】世界Boss降临！\n"
            f"━━━━━━━━━━━━━━━\n"
            f"👹 名称：{boss_name}\n"
            f"💀 境界：灭世级\n"
            f"❤️ 血量：{max_hp:,}（全服战力总和的 60%，{p_count} 位修士合力可破）\n"
            f"⏳ 存活时间：24小时\n"
            f"━━━━━━━━━━━━━━━\n"
            f"💡 发送 /挑战世界Boss 参与讨伐！"
        )

    async def challenge_boss(self, player: Player) -> Tuple[bool, str]:
        """挑战世界Boss"""
        now = int(time.time())

        # 0. 境界门槛：境界3（炼气四层）以上才能参与，防小号白嫖全服奖励
        MIN_BOSS_LEVEL = 3

        # 1-4. 事务内完成 Boss 状态校验、次数/冷却检查、扣血与伤害记录
        # （原实现在事务外读取 Boss 与个人记录：并发首击会各自 INSERT 同一玩家记录，
        #  既可能触发唯一约束报错，也可能绕过每日次数/冷却）
        today_str = time.strftime("%Y%m%d")
        from .combat_manager import CombatManager
        cm = CombatManager()
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            # v3.92.0：事务内重读玩家最新境界/属性，防止过期快照绕过门槛或算错伤害
            fresh_player = await self.db.get_player_by_id(player.user_id)
            if not fresh_player:
                await self.db.conn.rollback()
                return False, "❌ 玩家数据不存在，请重新踏入仙途。"
            if fresh_player.level_index < MIN_BOSS_LEVEL:
                await self.db.conn.rollback()
                return False, (
                    f"❌ 境界不足，无法参与讨伐！\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"挑战世界Boss需要达到境界等级 {MIN_BOSS_LEVEL}\n"
                    f"你当前境界等级：{fresh_player.level_index}（还差 {MIN_BOSS_LEVEL - fresh_player.level_index} 级）\n"
                    f"💡 通过 /闭关 /历练 提升修为后 /突破 提高境界"
                )

            async with self.db.conn.execute(
                "SELECT * FROM world_boss WHERE status = 1"
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await self.db.conn.rollback()
                return False, "❌ 当前没有存活的世界Boss。"
            boss = dict(row)

            if now > boss["expire_time"]:
                await self.db.conn.execute(
                    "UPDATE world_boss SET status = 2 WHERE boss_id = ? AND status = 1",
                    (boss["boss_id"],)
                )
                await self.db.conn.commit()
                return False, "❌ Boss已逃遁，请等待下次降临。"

            async with self.db.conn.execute(
                "SELECT * FROM world_boss_damage WHERE boss_id = ? AND user_id = ?",
                (boss["boss_id"], player.user_id)
            ) as cursor:
                record = await cursor.fetchone()
            rec = dict(record) if record else None
            last_day = ""
            if rec:
                last_attack = int(rec.get("last_attack_time") or 0)
                last_day = time.strftime("%Y%m%d", time.localtime(last_attack)) if last_attack else ""
                live_count = 0 if last_day != today_str else int(rec.get("attack_count") or 0)
                if live_count >= 3:
                    await self.db.conn.rollback()
                    return False, "❌ 你今日的挑战次数已用尽（每日限3次，次日刷新）。"
                if now - last_attack < 300:
                    await self.db.conn.rollback()
                    return False, f"❌ 调息中，请 {300 - (now - last_attack)} 秒后再来。"

            # v3.97.0：统一完整战斗属性口径（传承/装备功法特效/称号/套装/配置五行），
            # 并应用伤害倍率；无装备时与旧公式完全一致。
            from .combat_snapshot import build_player_combat_stats
            p_stats = await build_player_combat_stats(
                self.db, fresh_player, cm, self.config_manager,
                storage_ring_mgr=self.storage_ring_mgr, include_pet=False,
            )
            realtime_atk = p_stats.atk
            base_damage = int(realtime_atk * 100 + fresh_player.experience * 0.1)
            try:
                dmg_mult = float((p_stats.effects or {}).get("damage_multiplier", 1.0) or 1.0)
            except (TypeError, ValueError):
                dmg_mult = 1.0
            base_damage = max(0, int(base_damage * max(0.0, dmg_mult)))
            max_hp = max(1, int(boss.get("max_hp") or 0))
            damage_percent = min(25.0, (base_damage / max_hp) * 100)
            final_damage = int(max_hp * (damage_percent / 100))
            live_hp = max(0, int(boss.get("current_hp") or 0))
            final_damage = min(final_damage, live_hp)
            new_hp = max(0, live_hp - final_damage)
            is_kill = new_hp <= 0

            cur = await self.db.conn.execute(
                "UPDATE world_boss SET current_hp = ?, status = CASE WHEN ? <= 0 THEN 2 ELSE status END "
                "WHERE boss_id = ? AND status = 1",
                (new_hp, new_hp, boss["boss_id"])
            )
            if cur.rowcount == 0:
                await self.db.conn.rollback()
                return False, "❌ Boss已被其他道友击杀！"

            if rec:
                if last_day != today_str:
                    await self.db.conn.execute(
                        "UPDATE world_boss_damage SET total_damage = total_damage + ?, attack_count = 1, last_attack_time = ? WHERE id = ?",
                        (final_damage, now, rec.get("id"))
                    )
                else:
                    await self.db.conn.execute(
                        "UPDATE world_boss_damage SET total_damage = total_damage + ?, attack_count = attack_count + 1, last_attack_time = ? WHERE id = ?",
                        (final_damage, now, rec.get("id"))
                    )
            else:
                await self.db.conn.execute(
                    "INSERT INTO world_boss_damage (boss_id, user_id, total_damage, attack_count, last_attack_time) VALUES (?, ?, ?, 1, ?)",
                    (boss["boss_id"], player.user_id, final_damage, now)
                )
            # v3.97.0：尾刀击杀与全服奖励结算并入同一事务，结算失败整体回滚保留可重试
            settle_base = ""
            settle_boss_name = "灭世魔神"
            if is_kill:
                settled = await self._settle_boss_kill_in_tx(boss["boss_id"], player.user_id)
                if settled is None:
                    raise RuntimeError("世界Boss击杀结算状态异常：奖励已被提前标记")
                settle_base, settle_boss_name = settled
            await self.db.conn.commit()
        except Exception as e:
            await self.db.conn.rollback()
            logger.error(f"世界Boss战斗异常: {e}")
            return False, "❌ 战斗异常，请稍后再试。"

        self.last_challenge_ok[player.user_id] = True  # 真正打出伤害，供任务进度判定

        # v6.20 血量里程碑全服播报（25%/50%/75%，每档只播一次）
        try:
            new_pct = new_hp / max(1, boss["max_hp"])
            for threshold, label in ((0.75, "75%"), (0.50, "50%"), (0.25, "25%")):
                if new_pct <= threshold:
                    key = f"boss_hp_ann_{boss['boss_id']}_{label.replace('%','')}"
                    if await self.db.ext.syscfg_cas(key, "1", None):
                        self.last_milestone_msg[player.user_id] = (
                            f"📢【战况播报】【{boss['boss_name']}】血量已跌破 {label}！\n"
                            f"❤️ 剩余 {new_hp:,} / {boss['max_hp']:,}\n"
                            f"⚔️ 各位道友一鼓作气，尾刀奖励丰厚！"
                        )
                    break
        except Exception:
            pass

        # 5. 构造战报
        msg = [
            f"⚔️ 你对【{boss['boss_name']}】造成了 {final_damage:,} 点伤害！",
            "━━━━━━━━━━━━━━━",
            f"📊 伤害占比：{damage_percent:.2f}%",
            f"❤️ Boss剩余血量：{new_hp:,} / {boss['max_hp']:,}",
        ]

        # 6. 击杀结算（奖励已与尾刀同事务提交，此处仅开启战利品拍卖并同步调用方）
        if is_kill:
            settle_msg = await self._finalize_boss_settlement(
                settle_base, settle_boss_name, player.user_id
            )
            fresh = await self.db.get_player_by_id(player.user_id)
            if fresh:
                for field in ("gold", "storage_ring_items", "title", "permanent_bonus"):
                    if hasattr(fresh, field):
                        setattr(player, field, getattr(fresh, field))
            msg.append("\n" + settle_msg)
        else:
            msg.append("\n💡 使用 /世界Boss状态 查看当前状态")

        return True, "\n".join(msg)

    async def _settle_boss_kill_in_tx(self, boss_id: int, killer_id: str):
        """事务内世界Boss击杀结算（调用方负责开启/提交事务）。
        返回 (基础消息, boss_name)；若已结算返回 None。"""
        settle_key = f"world_boss_settled_{boss_id}"
        msg = [
            "🎉 世界Boss已被成功击杀！",
            "━━━━━━━━━━━━━━━",
        ]
        boss_name = "灭世魔神"
        async with self.db.conn.execute(
            "SELECT value FROM system_config WHERE key = ?", (settle_key,)
        ) as cur:
            claimed_row = await cur.fetchone()
        if claimed_row:
            return None
        now = int(time.time())
        await self.db.conn.execute(
            "INSERT INTO system_config (key, value, updated_at) VALUES (?, '1', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = excluded.updated_at",
            (settle_key, now),
        )
        async with self.db.conn.execute(
            "SELECT * FROM world_boss_damage WHERE boss_id = ? ORDER BY total_damage DESC",
            (boss_id,)
        ) as cursor:
            damages = [dict(r) for r in await cursor.fetchall()]
        try:
            async with self.db.conn.execute(
                "SELECT boss_name FROM world_boss WHERE boss_id = ?", (boss_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row and row[0]:
                    boss_name = row[0]
        except Exception:
            pass

        for i, dmg in enumerate(damages):
            rank = i + 1
            uid = dmg["user_id"]
            target_player = await self.db.get_player_by_id(uid)
            if not target_player:
                continue
            display_name = target_player.user_name or uid
            gold_reward = 2000
            stones = 0
            if uid == killer_id:
                gold_reward = 20000
                stones = 2
                if self.storage_ring_mgr:
                    try:
                        ok_s, smsg = await self.storage_ring_mgr.store_item(
                            target_player, "洗练石", stones, silent=True,
                            external_transaction=True,
                        )
                        if ok_s:
                            await self.db.update_player_fields(
                                uid,
                                storage_ring_items=target_player.storage_ring_items,
                                commit=False,
                            )
                        else:
                            logger.warning(f"世界Boss尾刀洗练石发放失败: {smsg}")
                    except Exception as e:
                        logger.warning(f"世界Boss尾刀洗练石发放异常: {e}")
                if not target_player.title or target_player.title != "灭世魔神":
                    target_player.title = "灭世魔神"
                    try:
                        from .title_manager import TitleManager
                        tm = TitleManager(self.db)
                        tm.grant(target_player, "灭世魔神")
                    except Exception as e:
                        logger.warning(f"尾刀称号写入图鉴失败: {e}")
                    await self.db.update_player_fields(
                        uid,
                        title="灭世魔神",
                        permanent_bonus=target_player.permanent_bonus,
                        commit=False,
                    )
                    msg.append(f"👑 恭喜【{display_name}】斩杀世界Boss，获得唯一称号：【灭世魔神】！")
                display_name = f"【灭世魔神】{display_name}"
                msg.append(f"🏆 {rank}. {display_name} - 尾刀大奖(洗练石x2, 2万灵石)")
            elif rank <= 3:
                gold_reward = 8000
                stones = 1
                if self.storage_ring_mgr:
                    try:
                        ok_s, smsg = await self.storage_ring_mgr.store_item(
                            target_player, "洗练石", stones, silent=True,
                            external_transaction=True,
                        )
                        if ok_s:
                            await self.db.update_player_fields(
                                uid,
                                storage_ring_items=target_player.storage_ring_items,
                                commit=False,
                            )
                        else:
                            logger.warning(f"世界Boss主力洗练石发放失败: {smsg}")
                    except Exception as e:
                        logger.warning(f"世界Boss主力洗练石发放异常: {e}")
                if target_player.title:
                    display_name = f"【{target_player.title}】{display_name}"
                msg.append(f"🥇 {rank}. {display_name} - 主力输出(洗练石x1, 8千灵石)")
            else:
                if target_player.title:
                    display_name = f"【{target_player.title}】{display_name}"
                msg.append(f"🥉 {rank}. {display_name} - 参与奖(2千灵石)")
            if gold_reward > 0:
                await self.db.conn.execute(
                    "UPDATE players SET gold = gold + ? WHERE user_id = ?",
                    (gold_reward, uid),
                )
        msg.append("━━━━━━━━━━━━━━━")
        msg.append("💡 奖励已发放至各位修士的储物戒/账户！")
        return "\n".join(msg), boss_name

    async def _finalize_boss_settlement(self, base_msg: str, boss_name: str, killer_id: str) -> str:
        """结算后置流程：开启战利品拍卖并记录广播文本（异常不影响已发奖励）"""
        msg = base_msg
        try:
            from .loot_auction_manager import LootAuctionManager
            ok, auction_msg = await LootAuctionManager(self.db).open_auction(boss_name, 1)
            if ok and auction_msg:
                msg = msg + "\n" + auction_msg
        except Exception as e:
            logger.warning(f"战利品拍卖开启失败: {e}")
        self.last_settle_msg[killer_id] = msg
        return msg

    async def settle_boss_kill(self, boss_id: int, killer_id: str) -> str:
        """结算Boss击杀奖励（单事务认领+发奖，重复调用幂等）"""
        await self.db.ext.ensure_system_config_table()
        await self.db.begin_immediate()
        try:
            settled = await self._settle_boss_kill_in_tx(boss_id, killer_id)
            if settled is None:
                await self.db.conn.rollback()
                return "⚠️ 该世界Boss奖励已结算，无需重复领取。"
            base_msg, boss_name = settled
            await self.db.conn.commit()
        except Exception:
            await self.db.conn.rollback()
            raise
        return await self._finalize_boss_settlement(base_msg, boss_name, killer_id)
