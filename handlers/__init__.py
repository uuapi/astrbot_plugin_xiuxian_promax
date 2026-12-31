# handlers/__init__.py

# 基础指令
from .player_handler import PlayerHandler
from .misc_handler import MiscHandler
from .equipment_handler import EquipmentHandler
from .breakthrough_handler import BreakthroughHandler
from .pill_handler import PillHandler
from .shop_handler import ShopHandler
from .storage_ring_handler import StorageRingHandler

# 宗门与战斗
from .sect_handlers import SectHandlers
from .combat_handlers import CombatHandlers
from .ranking_handlers import RankingHandlers

# 探索与副业
from .rift_handlers import RiftHandlers
from .adventure_handlers import AdventureHandlers
from .alchemy_handlers import AlchemyHandlers
from .impart_handlers import ImpartHandlers
from .nickname_handler import NicknameHandler

# 经济与特殊系统
from .bank_handlers import BankHandlers
from .bounty_handlers import BountyHandlers
from .impart_pk_handlers import ImpartPkHandlers
from .blessed_land_handlers import BlessedLandHandlers
from .spirit_farm_handlers import SpiritFarmHandlers
from .dual_cultivation_handlers import DualCultivationHandlers
from .spirit_eye_handlers import SpiritEyeHandlers

# v6.1 核心扩展
from .daily_task_handlers import DailyTaskHandlers
from .world_boss_handlers import WorldBossHandlers
from .robbery_handlers import RobberyHandlers
from .reincarnation_handlers import ReincarnationHandlers

# v6.2 - v6.5 扩展
from .gamble_handlers import GambleHandlers
from .forge_handlers import ForgeHandlers
from .demon_invasion_handlers import DemonInvasionHandlers
from .pet_handlers import PetHandlers

# v6.6 交易坊市
from .auction_handlers import AuctionHandlers
# v3.58.0 组队秘境 & 玩家求购订单簿
from .team_rift_handlers import TeamRiftHandlers
from .buy_order_handlers import BuyOrderHandlers
# v3.59.0 宗门产业 & 肉鸽秘境
from .sect_industry_handlers import SectIndustryHandlers
from .roguelike_rift_handlers import RoguelikeRiftHandlers
# v3.60.0 灵兽繁育 & 器灵
from .pet_breed_handlers import PetBreedHandlers
from .artifact_spirit_handlers import ArtifactSpiritHandlers
# v3.61.0 结义副本 & 灵茶会
from .brotherhood_raid_handlers import BrotherhoodRaidHandlers
from .tea_party_handlers import TeaPartyHandlers
# v3.62.0 宗门联盟
from .sect_alliance_handlers import SectAllianceHandlers

__all__ = [
    "PlayerHandler", "MiscHandler", "EquipmentHandler", "BreakthroughHandler", 
    "PillHandler", "ShopHandler", "StorageRingHandler", "SectHandlers", 
    "CombatHandlers", "RankingHandlers", "RiftHandlers", 
    "AdventureHandlers", "AlchemyHandlers", "ImpartHandlers", "NicknameHandler", 
    "BankHandlers", "BountyHandlers", "ImpartPkHandlers", "BlessedLandHandlers", 
    "SpiritFarmHandlers", "DualCultivationHandlers", "SpiritEyeHandlers", 
    "DailyTaskHandlers", "WorldBossHandlers", "RobberyHandlers", "ReincarnationHandlers", 
    "GambleHandlers", "ForgeHandlers", "DemonInvasionHandlers", "PetHandlers",
    "AuctionHandlers", "TeamRiftHandlers", "BuyOrderHandlers",
    "SectIndustryHandlers", "RoguelikeRiftHandlers",
    "PetBreedHandlers", "ArtifactSpiritHandlers",
    "BrotherhoodRaidHandlers", "TeaPartyHandlers", "SectAllianceHandlers"
]