# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
from pydantic import BaseModel, Field, field_validator
from enum import Enum
from tasks.Component.GeneralBattle.config_general_battle import GeneralBattleConfig

from tasks.Component.config_scheduler import Scheduler
from tasks.Component.config_base import ConfigBase, DateTime, TimeDelta, Time, dynamic_hide
from tasks.Component.GeneralInvite.config_invite import FindMode, InviteConfig


class BondlingMode(str, Enum):
    MODE1 = '只刷探查(仅限单刷)'
    MODE2 = '只刷契灵(低级式盘)'
    MODE3 = '只刷契灵(中级式盘)'
    MODE4 = '只刷契灵(高级式盘)'
    MODE_AUTO = '智能选盘(自动识别)'


class BondlingPlatePriority(str, Enum):
    """智能选盘平局裁决: 数量相同时按此优先级选盘(未列出的档位按 低级→中级→高级 顺序排后)"""
    LOW_FIRST = '平局优先低级'
    MEDIUM_FIRST = '平局优先中级'
    HIGH_FIRST = '平局优先高级'


class BondlingClass(str, Enum):
    TOMB_GUARD = '镇墓兽'
    AZURE_BASAN = '火灵'
    SNOWBALL = '茨球'
    LITTLE_KURO = '小黑'

    BONDLING_2_1 = '针女'
    BONDLING_2_2 = '薙魂'
    BONDLING_2_3 = '月魔兔'
    BONDLING_2_4 = '狐火'

    @staticmethod
    def get_index(value) -> int:
        """根据枚举值或枚举返回对应顺序（从1开始）"""
        if isinstance(value, BondlingClass):
            member = value
        else:
            try:
                member = BondlingClass(value)
            except ValueError:
                return None
        return list(BondlingClass).index(member) + 1


class UserStatus(str, Enum):
    LEADER = 'leader'
    MEMBER = 'member'
    ALONE = 'alone'
    handoff1 = 'handoff1'
    handoff2 = 'handoff2'
    # WILD = 'wild'  # 还不打算实现


class BondlingConfig(ConfigBase):
    # 身份
    user_status: UserStatus = Field(default=UserStatus.ALONE, description='user_status_help')
    bondling_mode: BondlingMode = Field(default=BondlingMode.MODE1,description='bondling_mode_help')
    # 结契设置: 与识盘档位互不联动, 每次进入结契设置时按此项覆盖游戏内开关
    continuous: bool = Field(default=False, description='continuous_help')
    first_shikigami: bool = Field(default=False, description='first_shikigami_help')
    plate_tie_break: BondlingPlatePriority = Field(default=BondlingPlatePriority.LOW_FIRST, description='plate_tie_break_help')
    limit_time: Time = Field(default=Time(minute=30), description='limit_time_help')
    limit_count: int = Field(default=30, description='limit_count_help')
    bondling_stone_class: BondlingClass = Field(default=BondlingClass.TOMB_GUARD, description='bondling_stone_class_help')
    bondling_stone_enable: bool = Field(default=False, description='bondling_stone_enable_help')
    bondling_search_enable: bool = Field(default=False, description='bondling_search_enable_help')
    check_enable: bool = Field(default=True, description='check_enable_help')
    limit_num: int = Field(default=2000, description='limit_num_help')
    random_sleep: bool = Field(
        default=False,
        description='bondling_random_sleep_help',
    )

    @field_validator("bondling_mode", mode="before")
    def convert_old_value(cls, v):
        old_new_map = {
            "mode_1": "只刷探查(仅限单刷)",
            'mode_2': '只刷契灵(低级式盘)',
            'mode_3': '只刷契灵(中级式盘)'
        }
        return old_new_map.get(v, v)


class BondlingSwitchSoul(ConfigBase):
    enable: bool = Field(default=False, description='bondling_switch_soul_enable_help')
    search_switch: str = Field(default='', description='search_switch_help')
    tomb_guard_switch: str = Field(default='', description='tomb_guard_switch_help')
    azure_basan_switch: str = Field(default='', description='azure_basan_switch_help')
    snowball_switch: str = Field(default='', description='snowball_switch_help')
    little_kuro_switch: str = Field(default='', description='little_kuro_switch_help')
    bondling_2_1_switch: str = Field(default='', description='bondling_2_1_switch_help')
    bondling_2_2_switch: str = Field(default='', description='bondling_2_2_switch_help')
    bondling_2_3_switch: str = Field(default='', description='bondling_2_3_switch_help')
    bondling_2_4_switch: str = Field(default='', description='bondling_2_4_switch_help')

    def get_switch_by_enum(self, bondling_enum: BondlingClass) -> tuple[str, tuple[str | int, str | int]]:
        """根据枚举获取对应的 切换类型, (group,team)"""
        return self.get_switch_by_name(f"{bondling_enum.name.lower()}_switch")

    def get_switch_by_name(self, switch_name: str) -> tuple[str, tuple[str | int, str | int]]:
        """根据名称获取对应的御魂预设"""
        group_team = getattr(self, switch_name, None)
        if group_team is None or group_team.strip() == '' or ',' not in group_team or len(group_team.split(',')) != 2:
            return None, (None, None)
        group, team = group_team.split(',')
        if group.isdigit() and team.isdigit():
            return 'int', (int(group), int(team))
        return 'str', (group, team)


class BattleConfig(GeneralBattleConfig):
    battle_hide_fields = dynamic_hide('lock_team_enable', 'preset_enable', 'preset_group', 'preset_team')


class BondlingFairyland(ConfigBase):
    scheduler: Scheduler = Field(default_factory=Scheduler)
    bondling_config: BondlingConfig = Field(default_factory=BondlingConfig)
    invite_config: InviteConfig = Field(default_factory=InviteConfig)
    bondling_switch_soul: BondlingSwitchSoul = Field(default_factory=BondlingSwitchSoul)
    battle_config: BattleConfig = Field(default_factory=BattleConfig)
