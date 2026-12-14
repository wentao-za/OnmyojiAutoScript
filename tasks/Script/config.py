# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
from pydantic import BaseModel, Field, model_validator

from tasks.Script.config_device import Device
from tasks.Script.config_desktop import Desktop
from tasks.Script.config_error import Error
from tasks.Script.config_optimization import Optimization
from tasks.Script.config_antiban import AntiBan
from tasks.Script.config_platform import Platform
from module.logger import logger


class Script(BaseModel):
    # 运行平台置顶：组顺序即下发顺序，选定后只下发对应平台的一组设置
    platform: Platform = Field(default_factory=Platform)
    device: Device = Field(default_factory=Device)
    desktop: Desktop = Field(default_factory=Desktop)
    error: Error = Field(default_factory=Error)
    optimization: Optimization = Field(default_factory=Optimization)
    anti_ban: AntiBan = Field(default_factory=AntiBan)

    @model_validator(mode='before')
    @classmethod
    def _derive_platform_from_legacy(cls, data):
        """存量配置兼容：还没有 platform 键时，按旧的 desktop.enable 推导运行平台。

        升级前的唯一真相是 desktop.enable。若它原本为 True 而这里直接取
        platform_mode 的默认值 emulator，脚本会转去连模拟器，同时整组桌面
        设置被 settings_presentation 裁掉，界面表现为「桌面版设置全没了」。

        这里只做读取期推导，不回写配置文件；用户首次保存 platform_mode 后
        json 里就有了该键，后续一律以新字段为准。
        """
        if not isinstance(data, dict) or 'platform' in data:
            return data
        desktop = data.get('desktop')
        if isinstance(desktop, dict):
            enabled = bool(desktop.get('enable'))
        else:
            enabled = bool(getattr(desktop, 'enable', False))
        if enabled:
            logger.info('存量配置 desktop.enable=True，运行平台推导为桌面客户端')
            return {**data, 'platform': {'platform_mode': 'desktop_client'}}
        return data
