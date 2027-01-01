# managers/combat_snapshot.py
"""统一战斗属性快照构建

v3.97.0：各 PVE/PVP 系统此前各自拼装 CombatStats，部分系统漏算传承、装备/功法特效、
称号、套装固定攻防、灵兽战斗特效/协战或配置五行。此模块按统一口径构建属性，
供各战斗入口在事务内读取最新玩家对象后调用。
"""

from typing import Optional

from ..models import Player
from .combat_manager import CombatManager, CombatStats

__all__ = ["build_player_combat_stats"]


def _equipment_fixed_bonus(player: Player, config_manager) -> dict:
    bonus = {"atk": 0, "defense": 0}
    if not config_manager:
        return bonus
    items = getattr(config_manager, "items_data", {}) or {}
    weapons = getattr(config_manager, "weapons_data", {}) or {}
    if player.weapon:
        data = weapons.get(player.weapon) or items.get(player.weapon)
        if data:
            bonus["atk"] += (
                int(data.get("atk", 0) or 0)
                + int(data.get("physical_damage", 0) or 0)
                + int(data.get("magic_damage", 0) or 0)
            )
            bonus["defense"] += (
                int(data.get("physical_defense", 0) or 0)
                + int(data.get("magic_defense", 0) or 0)
            )
    if player.armor:
        data = items.get(player.armor) or weapons.get(player.armor)
        if data:
            bonus["defense"] += (
                int(data.get("physical_defense", 0) or 0)
                + int(data.get("magic_defense", 0) or 0)
            )
            bonus["atk"] += (
                int(data.get("atk", 0) or 0)
                + int(data.get("physical_damage", 0) or 0)
                + int(data.get("magic_damage", 0) or 0)
            )
    return bonus


async def build_player_combat_stats(
    db,
    player: Player,
    combat_mgr: Optional[CombatManager] = None,
    config_manager=None,
    storage_ring_mgr=None,
    include_pet: bool = True,
    include_title: bool = True,
    include_equipment_bonus: bool = True,
    include_sect_defense: bool = False,
    refresh_player: bool = True,
    include_impart: bool = True,
) -> CombatStats:
    """按玩家最新快照构建完整战斗属性（调用方应在事务内重读 player 后调用）"""
    cm = combat_mgr or CombatManager()
    impart_hp = impart_mp = impart_atk = impart_crit = 0.0
    if include_impart:
        try:
            info = await db.ext.get_impart_info(player.user_id)
            if info:
                impart_hp = float(info.impart_hp_per or 0)
                impart_mp = float(info.impart_mp_per or 0)
                impart_atk = float(info.impart_atk_per or 0)
                impart_crit = float(info.impart_know_per or 0)
        except Exception:
            pass
    if refresh_player:
        try:
            latest = await db.get_player_by_id(player.user_id)
            if latest is not None:
                player = latest
        except Exception:
            pass

    try:
        if impart_hp or impart_mp:
            hp, mp = cm.calculate_hp_mp(player.experience, impart_hp, impart_mp)
        else:
            hp, mp = cm.calculate_hp_mp(player.experience)
    except TypeError:
        hp, mp = cm.calculate_hp_mp(player.experience)
    try:
        atk = cm.calculate_atk(
            player.experience, player.atkpractice, impart_atk,
            player.physical_damage, player.magic_damage, player.cultivation_type,
        )
    except TypeError:
        atk = cm.calculate_atk(
            player.experience, player.atkpractice, 0,
            player.physical_damage, player.magic_damage, player.cultivation_type,
        )

    effects = {}
    try:
        from ..core import EquipmentManager
        effects = EquipmentManager(db, config_manager).get_combat_effects(player) or {}
    except Exception:
        effects = {}

    defense = 0
    if include_equipment_bonus:
        try:
            fixed = _equipment_fixed_bonus(player, config_manager)
            atk += int(fixed.get("atk", 0) or 0)
            defense += int(fixed.get("defense", 0) or 0)
        except Exception:
            pass
        try:
            from .enhance_systems import EquipSetManager
            for entry in EquipSetManager(db).match_sets(player):
                st = entry.get("stats") or {}
                atk += int(st.get("atk", 0) or 0) + int(st.get("magic", 0) or 0)
                defense += int(st.get("phys_def", 0) or 0) + int(st.get("magic_def", 0) or 0)
        except Exception:
            pass

    if include_title:
        try:
            from .title_manager import TitleManager
            tstats = TitleManager(db).get_active_bonus(player) or {}
            atk += int(tstats.get("atk", 0) or 0) + int(tstats.get("magic", 0) or 0)
            defense += int(tstats.get("phys_def", 0) or 0) + int(tstats.get("magic_def", 0) or 0)
            effects["crit_rate"] = effects.get("crit_rate", 0) + int(tstats.get("crit", 0) or 0)
            effects["lifesteal"] = effects.get("lifesteal", 0) + int(tstats.get("lifesteal", 0) or 0)
        except Exception:
            pass

    if include_pet:
        try:
            from .pet_manager import PetManager
            pet_mgr = PetManager(db, storage_ring_mgr)
            pet = await pet_mgr.get_pet(player.user_id)
            if pet:
                pet_effects = pet_mgr.get_pet_combat_effects(pet) or {}
                for k, v in pet_effects.items():
                    effects[k] = effects.get(k, 0) + v
                coop_rate, coop_mult = await pet_mgr.get_coop_profile(pet, user_id=player.user_id)
                if coop_rate > 0 and coop_mult > 0:
                    effects["pet_damage_mult"] = coop_mult
                    effects["pet_coop_rate"] = coop_rate
        except Exception:
            pass

    if include_sect_defense and getattr(player, "sect_id", 0):
        try:
            from .sect_tech_manager import SectTechManager
            sect_def_bonus = await SectTechManager(db).get_defense_bonus(int(player.sect_id))
            if sect_def_bonus > 0:
                defense += int(defense * sect_def_bonus)
        except Exception:
            pass

    element = ""
    try:
        if config_manager and hasattr(config_manager, "get_item_element"):
            element = (
                config_manager.get_item_element(player.main_technique)
                or config_manager.get_item_element(player.weapon)
                or ""
            )
    except Exception:
        element = ""
    if not element:
        try:
            element = (
                cm.get_element_from_name(player.main_technique)
                or cm.get_element_from_name(player.weapon)
            )
        except Exception:
            element = ""

    return CombatStats(
        user_id=player.user_id,
        name=player.user_name or f"道友{player.user_id[:6]}",
        hp=hp, max_hp=hp, mp=mp, max_mp=mp,
        atk=atk, defense=defense,
        crit_rate=int(impart_crit * 100),
        exp=player.experience,
        effects=effects, element=element,
    )
