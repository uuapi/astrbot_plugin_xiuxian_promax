# managers/breakthrough_manager.py

import json
import random
import time
from typing import Optional, Tuple
from astrbot.api import logger

from ..models import Player
from ..data import DataBase
from ..config_manager import ConfigManager

__all__ = ["BreakthroughManager"]


class BreakthroughManager:
    """突破管理器 - 处理境界突破相关逻辑"""

    def __init__(self, db: DataBase, config_manager: ConfigManager, config: dict):
        self.db = db
        self.config_manager = config_manager
        self.config = config

    def check_breakthrough_requirements(self, player: Player) -> Tuple[bool, str]:
        """检查玩家是否满足突破条件"""
        level_data = self.config_manager.get_level_data(player.cultivation_type)

        if player.level_index >= len(level_data) - 1:
            return False, "你已经达到了最高境界，无法继续突破！"

        next_level_index = player.level_index + 1
        next_level_data = level_data[next_level_index]
        required_exp = next_level_data.get("exp_needed", 0)

        if player.experience < required_exp:
            current_level = level_data[player.level_index]["level_name"]
            next_level = next_level_data["level_name"]
            return False, (
                f"修为不足！\n"
                f"当前境界：{current_level}\n"
                f"当前修为：{player.experience}\n"
                f"突破至【{next_level}】需要修为：{required_exp}"
            )

        return True, ""

    async def calculate_breakthrough_success_rate(
        self,
        player: Player,
        pill_name: Optional[str] = None,
        temp_bonus: float = 0.0
    ) -> Tuple[float, str]:
        """计算突破成功率（v3.55.1 起纳入天象/黄历乘数——此前仅在 execute 实际生效，
        /突破信息 展示口径与结算脱钩）"""
        level_data = self.config_manager.get_level_data(player.cultivation_type)

        # v3.52.7 守卫：满级时无下一境界可索引——指令路径已由 check_breakthrough_requirements
        # 前置拦截，此处兜底防核心 API 在边界输入下 IndexError 崩溃
        if player.level_index >= len(level_data) - 1:
            return 0.0, "你已经达到了最高境界，无法继续突破！"

        next_level_index = player.level_index + 1
        next_level_data = level_data[next_level_index]
        base_success_rate = next_level_data.get("success_rate", 0.5)

        info_lines = [f"基础成功率：{base_success_rate:.1%}"]
        final_rate = base_success_rate + temp_bonus
        max_rate = 1.0

        if temp_bonus:
            info_lines.append(f"临时丹药加成：{temp_bonus:+.1%}")

        # 功德/业力修正：每点 ±1%，上限 ±10%
        karma = getattr(player, "karma", 0) or 0
        karma_bonus = 0.0
        if karma != 0:
            karma_bonus = max(-0.10, min(0.10, karma * 0.01))
            final_rate += karma_bonus
            if karma > 0:
                info_lines.append(f"功德庇佑：{karma_bonus:+.1%}（功德 {karma}）")
            else:
                info_lines.append(f"业力缠身：{karma_bonus:+.1%}（业力 {karma}，多行善可消解）")

        if pill_name:
            pill_data = self.config_manager.pills_data.get(pill_name)
            if pill_data and pill_data.get("subtype") == "breakthrough":
                breakthrough_bonus = pill_data.get("breakthrough_bonus", 0)
                max_rate = pill_data.get("max_success_rate", 1.0)
                # v3.57.1 修复：破境丹分支此前重算 final_rate 时丢弃了功德/业力修正
                final_rate = min(base_success_rate + temp_bonus + breakthrough_bonus + karma_bonus, max_rate)
                info_lines.append(f"破境丹加成：+{breakthrough_bonus:.1%}")
                info_lines.append(f"最大成功率限制：{max_rate:.1%}")
            else:
                logger.warning(f"无效的破境丹：{pill_name}")

        # v3.55.1：天象/黄历乘数纳入本口径（与 execute_breakthrough 的实际结算一致）
        try:
            from ..managers.weather_manager import WeatherManager
            wm = await WeatherManager(self.db).get_multiplier("breakthrough")
            if wm != 1.0:
                final_rate = min(0.98, final_rate * wm)
                info_lines.append(f"🌦️ 天象{'助道' if wm > 1 else '晦暗'}：{wm:.0%}倍")
        except Exception:
            pass
        try:
            from ..managers.almanac_manager import AlmanacManager
            alm = await AlmanacManager(self.db).get_multiplier("breakthrough")
            if alm != 1.0:
                final_rate = min(0.98, final_rate * alm)
                info_lines.append(f"📜 黄历{'宜突破' if alm > 1 else '忌突破'}：{alm:.0%}倍")
        except Exception:
            pass

        final_rate = max(0.0, min(final_rate, max_rate))
        info_lines.append(f"最终成功率：{final_rate:.1%}")

        return final_rate, "\n".join(info_lines)

    def get_breakthrough_cost(self, player: Player) -> int:
        """突破资费（显示与实扣共用此口径，避免两处公式漂移）：
        境界基础费 + 下一境界门槛的 0.2%（后期主要经济回收）"""
        level_data = self.config_manager.get_level_data(player.cultivation_type)
        next_required = 0
        if player.level_index + 1 < len(level_data):
            next_required = level_data[player.level_index + 1].get("exp_needed", 0)
        return 1000 + player.level_index * 800 + int(next_required * 0.002)

    async def execute_breakthrough(
        self,
        player: Player,
        pill_name: Optional[str] = None,
        temp_bonus: float = 0.0,
        death_rate_multiplier: float = 1.0,
        consume_temp_effects: bool = False
    ) -> Tuple[bool, str, bool]:
        """执行突破"""
        # 1. 检查突破条件
        can_breakthrough, error_msg = self.check_breakthrough_requirements(player)
        if not can_breakthrough:
            return False, error_msg, False

        # ===== 经济回收：突破需缴纳灵石（境界越高越贵，口径见 get_breakthrough_cost）=====
        # v3.18.4 数值平衡：资费与下一境界门槛挂钩（门槛的 0.2%）。
        # 旧公式满级封顶 2.8 万，后期经济回收几乎停摆；新公式渡劫期突破约 26 万灵石
        breakthrough_cost = self.get_breakthrough_cost(player)
        if player.gold < breakthrough_cost:
            return False, (
                f"❌ 突破需要缴纳 {breakthrough_cost:,} 灵石作为闭关资费（当前持有 {player.gold:,}）。\n"
                f"💡 无论成败资费皆消耗，请做好万全准备再闯关。"
            ), False

        # ===== 破境丹校验：先确认配置与持有，实际扣除放到资费扣除成功之后 =====
        # v3.57.2 修复：原实现先扣丹再扣资费，资费不足/扣款失败会白扣一颗破境丹
        pill_data = None
        if pill_name:
            pill_data = self.config_manager.pills_data.get(pill_name)
            if not pill_data or pill_data.get("subtype") != "breakthrough":
                return False, f"❌ 【{pill_name}】不是有效的破境丹，已中止突破（未消耗丹药）！", False
            target_level = pill_data.get("target_level_index", -1)
            if target_level != player.level_index + 1:
                return False, f"❌ 【{pill_name}】不适用于本次突破（它用于突破到第{target_level + 1}境界），已中止（未消耗丹药）！", False
            inventory = player.get_pills_inventory()
            if pill_name not in inventory or inventory[pill_name] <= 0:
                return False, f"❌ 你的背包中没有【{pill_name}】，无法使用！", False

        # 3. 判定突破结果（资费已缴，无论成败不退）
        # v3.56.0 修复：资费必须真正落库（原实现只改内存对象 player.gold，玩家可无限白嫖突破）
        paid = await self.db.deduct_player_gold_if(player.user_id, breakthrough_cost)
        if not paid:
            return False, (
                f"❌ 突破需要缴纳 {breakthrough_cost:,} 灵石作为闭关资费（余额不足，请稍后重试）。\n"
                f"💡 无论成败资费皆消耗，请做好万全准备再闯关。"
            ), False
        player.gold = max(0, player.gold - breakthrough_cost)
        cost_note = f"\n💰 突破资费：-{breakthrough_cost:,} 灵石（剩余 {player.gold:,}）"

        # 资费确认扣除后再扣破境丹（扣丹失败则退回资费，避免白扣）
        if pill_name:
            inventory = player.get_pills_inventory()
            if pill_name not in inventory or inventory[pill_name] <= 0:
                await self.db.add_player_gold(player.user_id, breakthrough_cost)
                player.gold += breakthrough_cost
                return False, f"❌ 你的背包中没有【{pill_name}】，无法使用！", False
            inventory[pill_name] -= 1
            if inventory[pill_name] <= 0:
                del inventory[pill_name]
            player.set_pills_inventory(inventory)
            await self.db.update_player_fields(
                player.user_id,
                pills_inventory=player.pills_inventory,
            )

        # 2. 计算成功率（v3.55.1：天象/黄历乘数已纳入 calculate 口径）
        success_rate, rate_info = await self.calculate_breakthrough_success_rate(player, pill_name, temp_bonus)

        level_data = self.config_manager.get_level_data(player.cultivation_type)

        # 破境丹最大成功率上限：后续突破卷/连败保底/周目加成均不得突破该上限
        pill_max_rate = 1.0
        if pill_name and pill_data:
            try:
                pill_max_rate = max(0.0, min(1.0, float(pill_data.get("max_success_rate", 1.0))))
            except (TypeError, ValueError):
                pill_max_rate = 1.0
        rate_cap = min(0.98, pill_max_rate)

        # v3.50.0 仙缘突破卷：自动消耗一张，成功率 +8%
        try:
            from ..managers.reincarnation_manager import ReincarnationManager
            charge_bonus, charge_note = await ReincarnationManager.consume_bt_charge(self.db, player)
            if charge_bonus > 0:
                success_rate = min(1.0, pill_max_rate, success_rate + charge_bonus)
                rate_info += charge_note
        except Exception:
            pass

        # ===== v6.20 连败保底（v3.18.4 调整）：连败3次后成功率提升。
        # 提升幅度随基础成功率衰减：≥5% 的境界固定 +15%；<5% 的境界 +3倍基础成功率
        # （如混元 0.01% → 0.04%），避免保底把末期设计概率整体击穿为"4次必近成功"；
        # 末期真正的兜底是渡劫道韵（满100必成）体系。 =====
        pity_data = {}
        try:
            pity_data = json.loads(player.permanent_bonus) if player.permanent_bonus else {}
        except Exception:
            pity_data = {}
        fail_streak = int(pity_data.get("bt_fail_streak", 0))
        if fail_streak >= 3:
            pity_bonus = 0.15 if success_rate >= 0.05 else success_rate * 3
            success_rate = min(rate_cap, success_rate + pity_bonus)
            cost_note += f"\n🌟 道心磨砺（连败{fail_streak}次）：本次成功率+{pity_bonus*100:.2f}%"

        # v3.19.0 新玩法：轮回周目成功率加成 + 天象对突破的影响（异常安全）
        try:
            from ..managers.samsara_manager import SamsaraManager
            sr_bonus = SamsaraManager.get_success_rate_bonus(player)
            if sr_bonus > 0:
                success_rate = min(rate_cap, success_rate + sr_bonus)
                cost_note += f"\n🔄 周目神通：成功率+{sr_bonus:.0%}"
        except Exception:
            pass
        # （v3.55.1：天象/黄历乘数已统一纳入 calculate 口径，此处不再重复结算）

        success_rate = max(0.0, min(success_rate, pill_max_rate))

        # 突破尝试已确认消耗资源：此时才消耗临时突破丹药效果（提前返回的失败不消耗）
        if consume_temp_effects:
            try:
                from .pill_manager import PillManager
                await PillManager(self.db, self.config_manager).consume_breakthrough_effects(player)
            except Exception as e:
                logger.warning(f"消耗临时突破效果失败: {e}")

        # 渡劫必成符（道韵满100积累）：直接成功
        guarantee = int(pity_data.get("daoyun_guarantee", 0))
        daoyun_auto_pass = False  # v3.51.0：道韵护体→天劫自动通过
        if guarantee:
            breakthrough_success = True
            daoyun_auto_pass = True
            cost_note += "\n🌠【道韵爆发】此前凝聚的道韵轰然引爆——这一步，天命所归！"
        else:
            random_value = random.random()
            breakthrough_success = random_value < success_rate

        current_level_name = level_data[player.level_index]["level_name"]
        next_level_index = player.level_index + 1
        next_level_data = level_data[next_level_index]
        next_level_name = next_level_data["level_name"]

        # v3.51.0 天劫系统（v3.57.1 修复：天劫改在境界/属性落库之前判定——原实现先突破写库
        # 再渡劫，天劫失败只扣修为却保留了新境界与属性，与"境界突破中止"文案矛盾）
        trib_msg = ""
        if breakthrough_success:
            boundaries = self._tribulation_boundaries()
            if next_level_index in boundaries:
                try:
                    trib_result, trib_msg = await self._tribulation(
                        player, next_level_index, auto_pass=daoyun_auto_pass
                    )
                except Exception as e:
                    logger.warning(f"[天劫] 结算异常（本次按通过处理）: {e}")
                    trib_result, trib_msg = True, ""
                if not trib_result:
                    loss_rate = self._tribulation_config_value("TRIB_FAIL_EXP_LOSS", 0.20)
                    try:
                        loss_rate = max(0.0, min(1.0, float(loss_rate)))
                    except (TypeError, ValueError):
                        loss_rate = 0.20
                    exp_loss = int(player.experience * loss_rate)
                    if exp_loss > 0:
                        await self.db.add_player_exp(player.user_id, -exp_loss)
                        player.experience = max(0, player.experience - exp_loss)
                    player.hp = max(1, player.hp // 5)
                    await self.db.update_player_fields(player.user_id, hp=player.hp)
                    # 观礼池按真实结果（未突破）封存
                    try:
                        from ..managers.tribulation_bet import TribulationBetManager
                        await TribulationBetManager(self.db).open_pool(player, success_rate, False)
                    except Exception:
                        pass
                    await self._record_breakthrough(
                        player, current_level_name, next_level_name, False, pill_name
                    )
                    return False, trib_msg + cost_note, False

        # v3.23.0 渡劫观礼（密封信封模型）：先掷点再开池，结果封存进奖池不下发，
        # 5 分钟下注窗口后由主控定时 tick() 揭晓开奖——保证下注时结果未公开
        try:
            from ..managers.tribulation_bet import TribulationBetManager
            tribbet = TribulationBetManager(self.db)
            tribbet_opened = await tribbet.open_pool(player, success_rate, breakthrough_success)
            if tribbet_opened:
                cost_note += "\n🎆【观礼开启】渡劫天威引来全服瞩目：5 分钟内 /观礼 可下注押成败！"
        except Exception:
            pass

        if breakthrough_success:
            # ===== 突破成功 =====
            player.level_index = next_level_index

            lifespan_gain = next_level_data.get("breakthrough_lifespan_gain", 0)
            mental_power_gain = next_level_data.get("breakthrough_mental_power_gain", 0)
            physical_damage_gain = next_level_data.get("breakthrough_physical_damage_gain", 0)
            magic_damage_gain = next_level_data.get("breakthrough_magic_damage_gain", 0)
            physical_defense_gain = next_level_data.get("breakthrough_physical_defense_gain", 0)
            magic_defense_gain = next_level_data.get("breakthrough_magic_defense_gain", 0)

            if player.cultivation_type == "体修":
                blood_qi_gain = next_level_data.get("breakthrough_blood_qi_gain", 0)
                player.max_blood_qi += blood_qi_gain
                player.blood_qi = player.max_blood_qi
                energy_gain = blood_qi_gain
            else:
                spiritual_qi_gain = next_level_data.get("breakthrough_spiritual_qi_gain", 0)
                player.max_spiritual_qi += spiritual_qi_gain
                player.spiritual_qi = player.max_spiritual_qi
                energy_gain = spiritual_qi_gain

            player.lifespan += lifespan_gain
            player.physical_damage += physical_damage_gain
            player.magic_damage += magic_damage_gain
            player.physical_defense += physical_defense_gain
            player.magic_defense += magic_defense_gain
            player.mental_power += mental_power_gain

            # 字段级写回：突破触达的全部属性列，单语句原子
            await self.db.update_player_fields(
                player.user_id,
                level_index=player.level_index,
                lifespan=player.lifespan,
                physical_damage=player.physical_damage,
                magic_damage=player.magic_damage,
                physical_defense=player.physical_defense,
                magic_defense=player.magic_defense,
                mental_power=player.mental_power,
                max_blood_qi=player.max_blood_qi,
                blood_qi=player.blood_qi,
                max_spiritual_qi=player.max_spiritual_qi,
                spiritual_qi=player.spiritual_qi,
            )
            
            loan_msg = await self._handle_breakthrough_loan_repay(player)

            if player.cultivation_type == "体修":
                success_msg = (
                    f"✨ 突破成功！✨\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"{rate_info}\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"恭喜你从【{current_level_name}】突破至【{next_level_name}】！\n"
                    f"境界提升，肉身更加强横！\n"
                    f"\n【属性增长】\n"
                    f"寿命 +{lifespan_gain}\n"
                    f"最大气血 +{energy_gain}\n"
                    f"物伤 +{physical_damage_gain}\n"
                    f"物防 +{physical_defense_gain}\n"
                    f"法防 +{magic_defense_gain}\n"
                    f"精神力 +{mental_power_gain}\n"
                    f"\n【当前属性】\n"
                    f"寿命：{player.lifespan}\n"
                    f"最大气血：{player.max_blood_qi}\n"
                    f"物伤：{player.physical_damage}\n"
                    f"物防：{player.physical_defense}\n"
                    f"法防：{player.magic_defense}\n"
                    f"精神力：{player.mental_power}"
                )
            else:
                success_msg = (
                    f"✨ 突破成功！✨\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"{rate_info}\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"恭喜你从【{current_level_name}】突破至【{next_level_name}】！\n"
                    f"境界提升，实力大增！\n"
                    f"\n【属性增长】\n"
                    f"寿命 +{lifespan_gain}\n"
                    f"最大灵气 +{energy_gain}\n"
                    f"法伤 +{magic_damage_gain}\n"
                    f"物伤 +{physical_damage_gain}\n"
                    f"法防 +{magic_defense_gain}\n"
                    f"物防 +{physical_defense_gain}\n"
                    f"精神力 +{mental_power_gain}\n"
                    f"\n【当前属性】\n"
                    f"寿命：{player.lifespan}\n"
                    f"最大灵气：{player.max_spiritual_qi}\n"
                    f"法伤：{player.magic_damage}\n"
                    f"物伤：{player.physical_damage}\n"
                    f"法防：{player.magic_defense}\n"
                    f"物防：{player.physical_defense}\n"
                    f"精神力：{player.mental_power}"
                )

            logger.info(f"玩家 {player.user_id} 突破成功：{current_level_name} -> {next_level_name}")

            if loan_msg:
                success_msg += f"\n\n{loan_msg}"
            success_msg += cost_note

            # 师徒联动：弟子突破，师父得师德（v6.16）
            try:
                from ..managers.social_manager import SocialManager
                social = SocialManager(self.db)
                _, mentor_msg = await social.on_disciple_breakthrough(player.user_id)
                if mentor_msg:
                    success_msg += mentor_msg
            except Exception:
                pass

            # 风味文案
            try:
                from ..managers.flavor import flavor
                success_msg += flavor("breakthrough_ok")
            except Exception:
                pass

            # 成功后清除连败计数与必成符
            try:
                pdata = json.loads(player.permanent_bonus) if player.permanent_bonus else {}
                if "bt_fail_streak" in pdata or "daoyun_guarantee" in pdata or "daoyun" in pdata:
                    pdata.pop("bt_fail_streak", None)
                    pdata.pop("daoyun_guarantee", None)
                    pdata.pop("daoyun", None)
                    player.permanent_bonus = json.dumps(pdata, ensure_ascii=False)
                    await self.db.update_player_fields(
                        player.user_id,
                        permanent_bonus=player.permanent_bonus,
                    )
            except Exception:
                pass

            if tribbet_opened:
                success_msg += "\n🎆 观礼奖池已封存，5 分钟后全服开奖，/观礼 查看下注情况！"
            if trib_msg:
                success_msg += "\n" + trib_msg

            # v3.47.0 突破心得录：记录成功
            await self._record_breakthrough(player, current_level_name, next_level_name, True, pill_name)
            # v3.49.0 周报记录
            try:
                await self.db.ext.syscfg_adjust_number(f"weekly_breakthrough_{player.user_id}_{__import__('time').strftime('%G-W%V')}", 1)
            except Exception:
                pass
            return True, success_msg, False

        else:
            # ===== 突破失败 =====
            death_probability_range = self.config.get("VALUES", {}).get("BREAKTHROUGH_DEATH_PROBABILITY", [0.01, 0.1])
            death_rate = random.uniform(death_probability_range[0], death_probability_range[1])
            death_rate = max(0.0, min(1.0, death_rate * death_rate_multiplier))
            died = random.random() < death_rate

            if died:
                # 死亡逻辑
                from .pill_manager import PillManager
                pill_manager = PillManager(self.db, self.config_manager)
                resurrected = await pill_manager.handle_resurrection(player)

                if resurrected:
                    resurrection_msg = (
                        f"💀 突破失败，走火入魔！💀\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"{rate_info}\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"你在突破【{next_level_name}】时走火入魔...\n"
                        f"\n"
                        f"⚡ 回生丹效果触发！⚡\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"🌟 你涅槃重生了！\n"
                        f"⚠️ 但所有属性降低到之前的一半\n"
                        f"💊 回生丹效果已消耗\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"请继续修炼，重回巅峰！"
                    )
                    logger.info(f"玩家 {player.user_id} 突破失败触发回生丹，成功复活")
                    await self._record_breakthrough(player, current_level_name, next_level_name, False, pill_name, resurrected=True)
                    return False, resurrection_msg, False

                # 真死
                await self._record_breakthrough(player, current_level_name, next_level_name, False, pill_name, died=True)
                await self.db.delete_player_cascade(player.user_id)
                death_msg = (
                    f"💀 突破失败，走火入魔！💀\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"{rate_info}\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"你在突破【{next_level_name}】时走火入魔，身死道消...\n"
                    f"所有修为和装备化为虚无\n"
                    f"若想重新修仙，请使用'我要修仙'命令重新开始"
                )
                logger.info(f"玩家 {player.user_id} 突破失败并死亡：{current_level_name} -> {next_level_name}，死亡概率 {death_rate:.2%}")
                return False, death_msg, True

            else:
                # 失败但未死
                exp_penalty = int(player.experience * 0.1)
                # v3.56.0 修复：修为惩罚必须落库（原实现只改内存，提示扣了实际未扣）
                await self.db.add_player_exp(player.user_id, -exp_penalty)
                player.experience = max(0, player.experience - exp_penalty)

                # 连败计数+1
                pity_data = {}
                try:
                    pity_data = json.loads(player.permanent_bonus) if player.permanent_bonus else {}
                except Exception:
                    pity_data = {}
                pity_data["bt_fail_streak"] = int(pity_data.get("bt_fail_streak", 0)) + 1

                # ===== v6.20 渡劫道韵：境界30+失败累积道韵，100点下次必定成功 =====
                pity_note = ""
                if player.level_index >= 30:
                    daoyun = int(pity_data.get("daoyun", 0)) + random.randint(18, 25)
                    pity_data["daoyun"] = daoyun
                    if daoyun >= 100:
                        pity_data["daoyun"] = 0
                        pity_data["daoyun_guarantee"] = 1
                        pity_note = "\n🌠 道韵圆满！你隐约触到了那扇门——下次突破【必定成功】"
                    else:
                        pity_note = f"\n🌠 渡劫道韵：{daoyun}/100（满100后下次突破必定成功）"

                player.permanent_bonus = json.dumps(pity_data, ensure_ascii=False)
                await self.db.update_player_fields(
                    player.user_id,
                    permanent_bonus=player.permanent_bonus,
                )

                fail_msg = (
                    f"❌ 突破失败 ❌\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"{rate_info}\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"突破【{next_level_name}】失败，但幸运地保住了性命\n"
                    f"修为受损，损失了 {exp_penalty} 点修为\n"
                    f"当前修为：{player.experience}\n"
                    f"请继续修炼，再接再厉！"
                )
                # v3.25.5 修复：pity_note 计算后从未拼入消息，玩家看不到道韵保底进度
                if pity_note:
                    fail_msg += pity_note
                logger.info(f"玩家 {player.user_id} 突破失败：{current_level_name} -> {next_level_name}，损失修为 {exp_penalty}")
                await self._record_breakthrough(player, current_level_name, next_level_name, False, pill_name)
                return False, fail_msg, False

    # ===== v3.47.0 突破心得录 =====

    BT_LOG_KEY = "bt_log_{uid}"
    BT_LOG_MAX = 50

    async def _record_breakthrough(self, player, from_level: str, to_level: str,
                                   success: bool, pill_name: str = None,
                                   resurrected: bool = False, died: bool = False):
        """记录突破尝试到心得录（FIFO 最多 50 条）"""
        uid = player.user_id
        key = self.BT_LOG_KEY.format(uid=uid)
        try:
            raw = await self.db.ext.get_system_config(key)
            entries = json.loads(raw) if raw else []
            if not isinstance(entries, list):
                entries = []
        except (json.JSONDecodeError, TypeError):
            entries = []
        entries.append({
            "ts": int(time.time()),
            "from": from_level,
            "to": to_level,
            "ok": success,
            "pill": pill_name or "",
            "died": died,
            "res": resurrected,
        })
        entries = entries[-self.BT_LOG_MAX:]
        await self.db.ext.set_system_config(key, json.dumps(entries, ensure_ascii=False))

    async def get_breakthrough_stats(self, player) -> str:
        """突破心得面板：统计 + 近期记录"""
        uid = player.user_id
        key = self.BT_LOG_KEY.format(uid=uid)
        try:
            raw = await self.db.ext.get_system_config(key)
            entries = json.loads(raw) if raw else []
            if not isinstance(entries, list):
                entries = []
        except (json.JSONDecodeError, TypeError):
            entries = []

        total = len(entries)
        wins = sum(1 for e in entries if e.get("ok"))
        fails = total - wins
        deaths = sum(1 for e in entries if e.get("died"))
        res = sum(1 for e in entries if e.get("res"))
        rate = f"{wins * 100 // total}%" if total else "—"

        lines = [
            "📊【突破心得录】",
            "━━━━━━━━━━━━━━━",
            f"📈 总尝试：{total} 次 · 成功 {wins} · 失败 {fails} · 成功率 {rate}",
        ]
        if deaths:
            lines.append(f"💀 走火入魔：{deaths} 次")
        if res:
            lines.append(f"💊 回生丹救回：{res} 次")
        if not entries:
            lines.append("（尚无突破记录——大道漫漫，试试 /突破？）")
        else:
            lines.append("—— 近期记录 ——")
            for e in entries[-10:]:
                import time as _t
                ts = _t.strftime("%m-%d %H:%M", _t.localtime(e["ts"]))
                mark = "✅" if e["ok"] else ("💀" if e.get("died") else "❌")
                pill = f"（{e['pill']}）" if e.get("pill") else ""
                lines.append(f"  {mark} {e['from']} → {e['to']} {ts}{pill}")
        lines.append("━━━━━━━━━━━━━━━")
        lines.append("💡 突破心得录自动记录最近 50 次突破尝试")
        return "\n".join(lines)

    # ===== v3.57.1 天劫配置（WebUI TRIBULATION_CONFIG 接入）=====

    def _tribulation_config_value(self, key: str, default):
        cfg = self.config.get("TRIBULATION_CONFIG", {}) if isinstance(self.config, dict) else {}
        if not isinstance(cfg, dict):
            cfg = {}
        val = cfg.get(key, default)
        return default if val is None else val

    def _tribulation_boundaries(self):
        raw = self._tribulation_config_value("MAJOR_REALM_BOUNDARIES", [12, 18, 24, 30])
        if isinstance(raw, str):
            raw = [p.strip() for p in raw.replace("，", ",").split(",")]
        if not isinstance(raw, (list, tuple, set)):
            raw = [12, 18, 24, 30]
        boundaries = set()
        for v in raw:
            try:
                boundaries.add(int(v))
            except (TypeError, ValueError):
                continue
        return boundaries

    async def _tribulation(self, player, next_level_index: int, auto_pass: bool = False):
        """v3.51.0 天劫系统：重大境界突破触发天劫，3 道天雷依次判定"""
        import random as _rnd
        waves = min(3, max(1, (next_level_index - 12) // 6 + 1))
        try:
            base_cfg = float(self._tribulation_config_value("BASE_SURVIVE_RATE", 0.55))
        except (TypeError, ValueError):
            base_cfg = 0.55
        base_survive = base_cfg + 0.10 * min(5, player.level_index // 12)
        try:
            talisman_per = float(self._tribulation_config_value("TALISMAN_BONUS", 0.15))
        except (TypeError, ValueError):
            talisman_per = 0.15
        try:
            bonus_pct = float(self._tribulation_config_value("TRIBULATION_BONUS_PCT", 0.05))
        except (TypeError, ValueError):
            bonus_pct = 0.05
        try:
            loss_pct = int(round(float(self._tribulation_config_value("TRIB_FAIL_EXP_LOSS", 0.20)) * 100))
        except (TypeError, ValueError):
            loss_pct = 20
        talisman_used = 0
        talisman_bonus = 0.0

        async def _grant_bonus():
            atk = max(1, int((player.physical_damage or 0) * bonus_pct))
            dfn = max(1, int((player.physical_defense or 0) * bonus_pct))
            mag = max(1, int((player.magic_damage or 0) * bonus_pct))
            hpx = max(1, int((player.max_blood_qi or 0) * bonus_pct))
            await self.db.conn.execute(
                "UPDATE players SET physical_damage=physical_damage+?,physical_defense=physical_defense+?,magic_damage=magic_damage+?,max_blood_qi=max_blood_qi+? WHERE user_id=?",
                (atk, dfn, mag, hpx, player.user_id))
            await self.db.conn.commit()
            # 同步内存对象：随后突破成功分支的字段级写回不会覆盖淬体奖励
            player.physical_damage = (player.physical_damage or 0) + atk
            player.physical_defense = (player.physical_defense or 0) + dfn
            player.magic_damage = (player.magic_damage or 0) + mag
            player.max_blood_qi = (player.max_blood_qi or 0) + hpx
            return atk, dfn, mag, hpx

        lines = ["⚡⚡⚡【天劫降临】⚡⚡⚡", "━━━━━━━━━━━━━━━",
                 "天空骤然阴沉，紫色雷云凝聚——重大境界突破引来天道试炼！"]
        if auto_pass:
            # v3.51.0 道韵护体：天韵爆发时天劫自动通过（防止道韵保底被天劫浪费）
            lines.append("🌠 道韵爆发形成的护体金光令天劫自行溃散——天道认可了你的积累！")
            lines.append("━━━━━━━━━━━━━━━")
            atk, dfn, mag, hpx = await _grant_bonus()
            lines.append(f"📈 淬体奖励：物伤+{atk} 物防+{dfn} 法伤+{mag} 气血+{hpx}")
            return True, "\n".join(lines)
        # v3.57.1：非必成时才消耗护体符（原实现先扣符再判断 auto_pass，道韵必成白扣符）；
        # 取符失败立即停止，防旧快照 has_item 为真导致死循环
        try:
            from .storage_ring_manager import StorageRingManager
            ring = StorageRingManager(self.db, self.config_manager)
            while talisman_used < 2 and ring.has_item(player, "护体符", 1):
                ok_ret, _ret_msg = await ring.retrieve_item(player, "护体符", 1)
                if not ok_ret:
                    break
                talisman_used += 1
        except Exception:
            pass
        talisman_bonus = talisman_per * talisman_used
        if talisman_used:
            lines.append(f"🛡️ 你祭出 {talisman_used} 张【护体符】，灵光护罩笼罩全身！")
        all_ok = True
        for wave in range(1, waves + 1):
            rate = min(0.95, base_survive + talisman_bonus - (wave - 1) * 0.10)
            lines.append(f"⚡ 第 {wave}/{waves} 道天雷轰然落下——")
            if _rnd.random() < rate:
                lines.append("   你咬牙硬抗，雷光入体淬炼筋骨！（存活）")
            else:
                lines.append("   雷光撕裂护罩，你被轰得倒飞出去！（被击中）")
                all_ok = False
                break
        lines.append("━━━━━━━━━━━━━━━")
        if all_ok:
            lines.append("🌟 天劫淬体成功！雷光洗涤经脉，境界稳固，属性额外提升！")
            atk, dfn, mag, hpx = await _grant_bonus()
            lines.append(f"📈 淬体奖励：物伤+{atk} 物防+{dfn} 法伤+{mag} 气血+{hpx}")
            return True, "\n".join(lines)
        lines.append("💀 天劫失败……雷光重创道体，境界突破中止。")
        lines.append(f"💔 修为 -{loss_pct}%，气血大损。养伤后再战！")
        return False, "\n".join(lines)

    async def _handle_breakthrough_loan_repay(self, player: Player) -> str:
        """处理突破贷款自动还款（事务内重读余额/气血，防过期快照与半结算）"""
        try:
            import time
            await self.db.ext.ensure_system_config_table()
            await self.db.begin_immediate()
            try:
                loan = await self.db.ext.get_active_loan(player.user_id)
                if not loan or loan["loan_type"] != "breakthrough":
                    await self.db.conn.rollback()
                    return ""
                fresh = await self.db.get_player_by_id(player.user_id)
                if not fresh:
                    await self.db.conn.rollback()
                    return ""

                now = int(time.time())
                days_borrowed = max(1, (now - loan["borrowed_at"]) // 86400)
                interest = int(loan["principal"] * loan["interest_rate"] * days_borrowed)
                total_due = loan["principal"] + interest
                fresh_gold = max(0, int(fresh.gold or 0))

                if fresh_gold >= total_due:
                    paid = await self.db.deduct_player_gold_if(
                        player.user_id, total_due, commit=False
                    )
                    if not paid:
                        await self.db.conn.rollback()
                        return ""
                    await self.db.conn.execute(
                        "UPDATE bank_loans SET status = 'closed' WHERE id = ? AND status IN ('active', 'overdue')",
                        (loan["id"],),
                    )
                    bank_data = await self.db.ext.get_bank_account(player.user_id)
                    balance = bank_data["balance"] if bank_data else 0
                    await self.db.ext.add_bank_transaction(
                        player.user_id, "auto_repay", -total_due, balance,
                        f"突破成功自动还款：本金{loan['principal']:,}+利息{interest:,}", now,
                        commit=False,
                    )
                    await self.db.conn.commit()
                    player.gold = fresh_gold - total_due
                    return (
                        f"💰 突破贷款自动还款成功！\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"已还本金：{loan['principal']:,} 灵石\n"
                        f"已还利息：{interest:,} 灵石\n"
                        f"当前持有：{player.gold:,} 灵石"
                    )

                # 余额不足：按事务内最新余额清空灵石并减半气血，贷款标记逾期
                penalty_gold = fresh_gold
                fresh_hp = max(1, int(fresh.hp or 1))
                new_hp = max(1, fresh_hp // 2)
                cur = await self.db.conn.execute(
                    "UPDATE players SET gold = MAX(0, gold - ?), hp = ? WHERE user_id = ? AND gold >= ?",
                    (penalty_gold, new_hp, player.user_id, penalty_gold),
                )
                if cur.rowcount == 0:
                    await self.db.conn.rollback()
                    return ""
                await self.db.ext.mark_loan_overdue(loan["id"], commit=False)
                bank_data = await self.db.ext.get_bank_account(player.user_id)
                balance = bank_data["balance"] if bank_data else 0
                if penalty_gold > 0:
                    await self.db.ext.add_bank_transaction(
                        player.user_id, "overdue_penalty", -penalty_gold, balance,
                        f"突破贷款自动还款失败，清空灵石 {penalty_gold:,}", now,
                        commit=False,
                    )
                await self.db.conn.commit()
                player.gold = max(0, fresh_gold - penalty_gold)
                player.hp = new_hp
                return (
                    f"⚠️ 危险！突破贷款自动还款失败！\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"应还金额：{total_due:,} 灵石\n"
                    f"你只有：{penalty_gold:,} 灵石\n"
                    f"【天道降罚】你的灵石被全部清空，气血减半！\n"
                    f"贷款已被标记为逾期，请立刻前往银行还款，否则将被追杀致死！"
                )
            except Exception:
                await self.db.conn.rollback()
                raise
        except Exception as e:
            logger.warning(f"处理突破贷款自动还款异常: {e}")
            return ""