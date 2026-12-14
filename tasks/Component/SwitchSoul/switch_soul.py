# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
import re
from time import sleep
from typing import Union

import numpy as np

from module.atom.click import RuleClick
from module.atom.long_click import RuleLongClick
from module.atom.ocr import RuleOcr
from module.base.timer import Timer
from tasks.base_task import BaseTask
from tasks.Component.SwitchSoul.assets import SwitchSoulAssets
from module.logger import logger


def switch_parser(switch_str: str) -> tuple:
    switch_list = switch_str.split(',')
    if len(switch_list) != 2:
        raise ValueError('Switch_str must be 2 length')
    return int(switch_list[0]), int(switch_list[1])


class SwitchSoul(BaseTask, SwitchSoulAssets):

    # ---- 按名称查找的边界参数（对齐 GeneralBattle 预设面板的有界实现） ----
    # 滑动后等待列表渲染的时间；旧实现固定等 2.5/1.5/2.0 秒，实测动画 0.3 秒内完成
    SS_SWIPE_WAIT = 0.8
    # 单个列表的滑动次数上限，回顶与下翻各不超过该值
    SS_MAX_SWIPES = 5
    # 单个列表查找的总超时，兜住「滑动无效但文本恰好抖动」这类不收敛情况。
    # 单轮 = 拖动约 1.0s + 等待 0.8s + 读屏，为 5 轮留出余量
    SS_SEARCH_TIMEOUT = 18
    # 拖动时序：起点轻按 + 多段减速 + 抬手前停顿，让触摸速度在抬手瞬间归零
    SS_DRAG_HOLD = (0.08, 0.12)
    SS_DRAG_SWIPE_DURATION = 0.55
    SS_DRAG_RELEASE_HOLD = 0.3
    # 切换御魂最多点击预设按钮的次数
    SS_MAX_SWITCH_CLICKS = 4
    # 切换御魂阶段的总超时（两个素材各带 interval 限流，需要留出等待余量）
    SS_SWITCH_TIMEOUT = 20
    # 确认弹窗最多点几次；压在 click_record 的「同一素材 10 次」红线以下
    SS_MAX_CONFIRM_CLICKS = 5
    # 等待御魂预设面板打开的超时
    SS_PRESET_OPEN_TIMEOUT = 30

    def run_switch_soul(self, target: tuple | list[tuple] | str):
        """
        保证在式神录的界面，按序号切换御魂
        :return:
        """
        if isinstance(target, str):
            try:
                target = switch_parser(target)
            except ValueError:
                logger.error('御魂切换配置格式错误，应为「组,队」两段数字')
                return
        if not self.click_preset():
            logger.warning('御魂预设面板未打开，跳过本次按序号切换')
            return
        self.switch_souls(target)

    def click_preset(self) -> bool:
        """点击预设，打开御魂预设面板；超时返回 False。

        旧实现是无界循环：面板打不开时每 2 秒点一次「预设」，一路点到点击上限
        抛 GameTooManyClickError。这里加墙钟上界，超时交由调用方处理。
        """
        deadline = Timer(self.SS_PRESET_OPEN_TIMEOUT).start()
        while not deadline.reached():
            self.screenshot()
            if self.appear(self.I_SOU_SWITCH_1):
                break
            if self.appear(self.I_SOU_SWITCH_2):
                break
            if self.appear(self.I_SOU_SWITCH_3):
                break
            if self.appear(self.I_SOU_SWITCH_4):
                break
            if self.appear(self.I_SOU_TEAM_PRESENT):
                break
            if self.appear_then_click(self.I_SOUL_PRESET, interval=2):
                continue
        else:
            logger.warning(f'等待御魂预设面板超时（{self.SS_PRESET_OPEN_TIMEOUT} 秒）')
            return False
        logger.info('已进入御魂预设面板')
        return True

    def switch_soul_one(self, group: int, team: int) -> None:
        """
        设置一个队伍的预设御魂
        :param group: 只能是[1-7]
        :param team: 只能是[1-4]
        :return:
        """

        def get_group_assets(group: int) -> tuple:
            match = {
                1: tuple([self.C_SOU_GROUP_1, self.I_SOU_CHECK_GROUP_1]),
                2: tuple([self.C_SOU_GROUP_2, self.I_SOU_CHECK_GROUP_2]),
                3: tuple([self.C_SOU_GROUP_3, self.I_SOU_CHECK_GROUP_3]),
                4: tuple([self.C_SOU_GROUP_4, self.I_SOU_CHECK_GROUP_4]),
                5: tuple([self.C_SOU_GROUP_5, self.I_SOU_CHECK_GROUP_5]),
                6: tuple([self.C_SOU_GROUP_6, self.I_SOU_CHECK_GROUP_6]),
                7: tuple([self.C_SOU_GROUP_7, self.I_SOU_CHECK_GROUP_7]),
            }
            return match[group]

        def get_team_asset(team: int):
            match = {
                1: self.I_SOU_SWITCH_1,
                2: self.I_SOU_SWITCH_2,
                3: self.I_SOU_SWITCH_3,
                4: self.I_SOU_SWITCH_4,
            }
            return match[team]

        # 滑动至分组最上层(分組過多, 导致第一个分组显示不全)
        # 原来是无界 while：滑动失效时永不退出。改为次数上界，
        # 「连续两次读到的分组名一致」仍是到顶判据。
        cur_text = ""
        for _ in range(self.SS_MAX_SWIPES):
            self.screenshot()
            compare1 = self.O_SS_GROUP_NAME.detect_and_ocr(self.device.image)
            ocr_text = str([result.ocr_text for result in compare1])
            # 相等时 滑动到最上层
            if cur_text == ocr_text:
                break
            cur_text = ocr_text
            # 向上滑动
            self._ss_drag(self.S_SS_GROUP_SWIPE_UP)
            # 等待滑动动画
            sleep(0.5)

        if group < 1 or group > 7:
            raise ValueError('Switch soul_one group must be in [1-7]')
        if team < 1 or team > 4:
            raise ValueError('Switch soul_one team must be in [1-4]')
        # 这一步是选择组
        target_click, target_check = get_group_assets(group)
        # while 1:
        #     self.screenshot()
        #     if self.click(target_click, interval=1):
        #         continue
        #     if self.appear(target_check):
        #         break
        # 2023.8.5 修改为无反馈的点击切换
        for i in range(2):
            self.click(target_click)
            sleep(0.5)
        # 点击队伍
        target_team = get_team_asset(team)
        for i in range(3):
            sleep(0.8)
            self.screenshot()
            if self.appear(self.I_SOU_SWITCH_SURE):
                while 1:
                    self.click(self.I_SOU_SWITCH_SURE, 3)
                    self.screenshot()
                    if self.appear_then_click(self.I_CHECK_BLOCK, 3):
                        continue
                    if not self.appear(self.I_SOU_SWITCH_SURE):
                        break
                continue
            if not self.appear_then_click(target_team, interval=3):
                logger.warning(f'Click team {team} failed in group {group}')
        # 兜底若还出现确认按钮则点击
        self.ui_click_until_disappear(self.I_SOU_SWITCH_SURE)
        logger.info(f'Switch soul_one group {group} team {team}')

    def switch_souls(self, target: tuple or list[tuple]) -> None:
        """
        切换御魂
        :param target: [(1, 1), (2, 2), (3, 3), (4, 4)]  或者是单独的一个元组(4, 4) 第一个是组, 第二个是队伍
        :return:
        """
        if isinstance(target, tuple):
            target = [target]
        for group, team in target:
            group = int(group)
            team = int(team)
            self.switch_soul_one(group, team)

    def exit_shikigami_records(self) -> None:
        """
        退出式神录的界面
        :return:
        """
        while 1:
            self.screenshot()
            if not self.appear(self.I_SOU_CHECK_IN):
                break
            if self.appear_then_click(self.I_RECORD_SOUL_BACK, interval=3.5):
                continue
        logger.info('Exit shikigami records')

    def run_switch_soul_by_name(self, groupName, teamName) -> bool:
        """保证在式神录的界面，按分组名与阵容名切换御魂。

        :return: True 表示切换完成；False 表示未找到目标或中途放弃。
                 查找全程有界，失败时由调用方继续后续流程（沿用当前御魂），
                 不再以 GameTooManyClickError 崩溃收场。
        """
        if not (isinstance(groupName, str) and isinstance(teamName, str)):
            logger.warning(f'御魂切换参数不是字符串（{groupName!r}, {teamName!r}），跳过切换')
            return False
        if not self.click_preset():
            return False
        return self.switch_soul_by_name(groupName, teamName)

    @staticmethod
    def _ss_normalize(text) -> str:
        """去掉空白与常见标点，用于比较两次 OCR 读到的同一名字。"""
        return re.sub(r'[\s·•,，.。:：_\-—]+', '', str(text or ''))

    def _ss_read(self, ocr: RuleOcr) -> list:
        """读一屏列表，返回非空的 OCR 结果列表。"""
        self.screenshot()
        results = ocr.detect_and_ocr(self.device.image)
        return [result for result in results if str(result.ocr_text or '').strip()]

    @classmethod
    def _ss_match(cls, results, target: str):
        """精确匹配：OCR 文本与目标名逐字相等（忽略空白与标点）。命中返回结果，否则 None。

        只做完全相等，不做包含或模糊：阵容名必须与配置值一致才命中，
        读到的名字对不上时按「未找到」处理，不做猜测。
        """
        expected = cls._ss_normalize(target)
        if not expected:
            return None
        for result in results:
            if cls._ss_normalize(result.ocr_text) == expected:
                # 同名多行（同组内重名）任取一行即可，与旧实现的取法一致
                return result
        return None

    def _ss_drag(self, rule) -> None:
        """按 RuleSwipe 起终点走 press_and_drag。

        不走 base_task.swipe：那条是 insert_swipe 的快节奏，抬手时速度仍在，
        游戏会当作快速甩动继续惯性滚动，落点比拖距远得多。这里改成多段减速
        加抬手前停顿，手指先停住再松开，拖多少就走多少。

        control_check=False：查找型滑动不是点按钮，不进 click_record 参与
        「同一素材 10 次 / 两素材各 6 次」的卡死判据（见 OAS_pitfalls 坑位
        43、54）；次数上界由 _ss_search / switch_souls 自己保证。
        """
        x1, y1, x2, y2 = rule.coord()
        self.device.press_and_drag(
            (x1, y1), (x2, y2),
            hold_duration=self.SS_DRAG_HOLD,
            swipe_duration=self.SS_DRAG_SWIPE_DURATION,
            name=rule.name,
            release_hold=self.SS_DRAG_RELEASE_HOLD,
            control_check=False,
        )

    def _ss_search(self, ocr: RuleOcr, target: str, swipe_to_top, swipe_to_bottom,
                   max_swipes: int):
        """有界查找目标行：当前屏优先 → 回到顶部 → 逐屏下翻。

        到底判据是「连续两次读到的文本完全一致」，同时受 max_swipes 与
        SS_SEARCH_TIMEOUT 双重上界。命中返回 OCR 结果，未找到返回 None。

        滑动走 _ss_drag（不再依赖 fling），control_check=False 已在其中处理。
        """
        deadline = Timer(self.SS_SEARCH_TIMEOUT).start()

        results = self._ss_read(ocr)
        hit = self._ss_match(results, target)
        if hit is not None:
            logger.info(f'当前屏即命中「{hit.ocr_text}」')
            return hit

        # 回到顶部：文本指纹连续两次不变即认为到顶
        previous = tuple(str(result.ocr_text) for result in results)
        for _ in range(max_swipes):
            if deadline.reached():
                break
            self._ss_drag(swipe_to_top)
            sleep(self.SS_SWIPE_WAIT)
            results = self._ss_read(ocr)
            hit = self._ss_match(results, target)
            if hit is not None:
                logger.info(f'回顶途中命中「{hit.ocr_text}」')
                return hit
            fingerprint = tuple(str(result.ocr_text) for result in results)
            if fingerprint == previous:
                break
            previous = fingerprint

        # 逐屏往下翻，内容不再变化即判到底
        previous = None
        for _ in range(max_swipes):
            if deadline.reached():
                logger.warning(f'查找「{target}」超时（上限 {self.SS_SEARCH_TIMEOUT} 秒）')
                return None
            fingerprint = tuple(str(result.ocr_text) for result in results)
            if fingerprint == previous:
                logger.warning(f'列表已到底，未找到「{target}」，'
                               f'当前可见 {list(fingerprint)}')
                return None
            previous = fingerprint
            self._ss_drag(swipe_to_bottom)
            sleep(self.SS_SWIPE_WAIT)
            results = self._ss_read(ocr)
            hit = self._ss_match(results, target)
            if hit is not None:
                logger.info(f'翻屏途中命中「{hit.ocr_text}」')
                return hit

        logger.warning(f'已滑满 {max_swipes} 屏仍未找到「{target}」，'
                       f'当前可见 {[str(result.ocr_text) for result in results]}')
        return None

    @staticmethod
    def _ss_center(result) -> tuple:
        """OCR 命中框的中心坐标，用于点击该行。"""
        box = np.array(result.box, dtype=float)
        return int(round(box[:, 0].mean())), int(round(box[:, 1].mean()))

    def switch_soul_by_name(self, groupName, teamName) -> bool:
        """保证在式神录的界面，按分组名与阵容名切换御魂。

        :return: True 表示已点到目标阵容并完成切换；False 表示未找到或放弃。
        """
        logger.hr('按名称切换御魂')

        # 分组：先看当前屏，再回顶、逐屏下翻。
        # S_SS_GROUP_SWIPE_UP 是手指下滑（看上方），S_SS_GROUP_SWIPE_DOWN 是看下方
        group = self._ss_search(
            self.O_SS_GROUP_NAME, groupName,
            swipe_to_top=self.S_SS_GROUP_SWIPE_UP,
            swipe_to_bottom=self.S_SS_GROUP_SWIPE_DOWN,
            max_swipes=self.SS_MAX_SWIPES,
        )
        if group is None:
            logger.warning(f'未找到御魂分组「{groupName}」，跳过本次御魂切换，沿用当前御魂')
            return False
        group_x, group_y = self._ss_center(group)
        self.device.click(x=group_x, y=group_y, control_name='SS_GROUP_NAME')
        logger.info(f'已选中御魂分组「{group.ocr_text}」')
        # 等分组切换后右侧阵容列表重绘
        sleep(self.SS_SWIPE_WAIT)

        # 阵容：同一套有界查找。
        # S_SS_TEAM_SWIPE_DOWN 是手指下滑（看上方），S_SS_TEAM_SWIPE_UP 是看下方
        team = self._ss_search(
            self.O_SS_TEAM_NAME, teamName,
            swipe_to_top=self.S_SS_TEAM_SWIPE_DOWN,
            swipe_to_bottom=self.S_SS_TEAM_SWIPE_UP,
            max_swipes=self.SS_MAX_SWIPES,
        )
        if team is None:
            logger.warning(f'分组「{group.ocr_text}」下未找到阵容「{teamName}」，'
                           f'跳过本次御魂切换，沿用当前御魂')
            return False

        # 切换御魂：keyword 用实际读到的文本，而不是配置值。
        # 配置值与列表显示不一致时（例如改名后未同步配置），用配置值做 keyword 会永远点不中。
        logger.info(f'开始切换到阵容「{team.ocr_text}」')
        self.O_SS_TEAM_NAME.keyword = team.ocr_text
        # 两个素材的调用都带 interval 限流，未到窗口时返回 False（不是「不存在」），
        # 所以这里用墙钟上界收口，不能用「查到 False 就退出」。
        deadline = Timer(self.SS_SWITCH_TIMEOUT).start()
        clicked = 0
        sure_clicks = 0
        while clicked < self.SS_MAX_SWITCH_CLICKS \
                and sure_clicks < self.SS_MAX_CONFIRM_CLICKS \
                and not deadline.reached():
            self.screenshot()
            if self.appear_then_click(self.I_SOU_SWITCH_SURE, interval=0.8):
                sure_clicks += 1
                continue
            if self.ocr_appear_click_by_rule(self.O_SS_TEAM_NAME, self.I_SOU_CLICK_PRESENT, interval=1.5):
                clicked += 1
                continue
            # 两个素材都落在 interval 窗口内时空转，短等待避免忙轮询
            sleep(0.3)
        if clicked == 0:
            logger.warning(f'阵容「{team.ocr_text}」已定位但未点到预设按钮，'
                           f'跳过本次御魂切换，沿用当前御魂')
            return False
        logger.info(f'御魂切换完成：分组「{group.ocr_text}」阵容「{team.ocr_text}」')
        return True

    def ocr_appear_click_by_rule(self,
                                 target: RuleOcr,
                                 action: Union[RuleClick, RuleLongClick] = None,
                                 interval: float = None,
                                 duration: float = None) -> bool:
        """
        ocr识别目标，如果目标存在，则触发动作
        :param target:
        :param action:
        :param interval:
        :param duration:
        :return:
        """
        appear = self.ocr_appear(target, interval)

        if not appear:
            return False

        x1, y1 = target.coord()
        x, y = action.coord()

        self.device.click(x=x, y=y1, control_name=target.name)
        return True


if __name__ == '__main__':
    from module.config.config import Config
    from module.device.device import Device

    c = Config('oas1')
    d = Device(c)
    s = SwitchSoul(c, d)

    s.click_preset()
    # s.switch_soul_one(4, 1)
    # s.switch_soul_by_name('契灵', '茨球')
    s.switch_soul_by_name('默认分组', '队伍5')
