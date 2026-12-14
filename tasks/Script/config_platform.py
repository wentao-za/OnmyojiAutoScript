# This Python file uses the following encoding: utf-8
from enum import Enum

from pydantic import BaseModel, Field


class PlatformMode(str, Enum):
    """运行平台：二选一，选定后只走对应通路，另一条通路不检测也不影响。"""
    EMULATOR = 'emulator'
    DESKTOP_CLIENT = 'desktop_client'


class Platform(BaseModel):
    """运行平台与两种平台共用的设置。

    platform_mode 决定走模拟器还是桌面客户端。切换后必须重启脚本进程才生效，
    因为 Device 只在脚本启动时构建一次，连接通道与窗口绑定时即固化。
    其余三项与平台无关，改动无需重启脚本。
    """

    # 运行平台：模拟器 / 桌面客户端
    platform_mode: PlatformMode = Field(
        default=PlatformMode.EMULATOR,
        title='platform_mode',
        description='platform_mode_help',
    )
    # 连续任务休息开关（原属 device 组，两种平台共用）
    continuous_task_rest_enable: bool = Field(
        default=False,
        description='continuous_task_rest_enable_help',
    )
    # 连续任务休息间隔，格式 "最小分钟,最大分钟"
    continuous_task_rest_interval: str = Field(
        default='60,120',
        description='continuous_task_rest_interval_help',
    )
    # 启动时预先把 OCR 模型载入服务内存（两种平台共用）
    resource_precache_enable: bool = Field(
        default=False,
        description='resource_precache_enable_help',
    )
