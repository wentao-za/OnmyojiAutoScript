# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey

from time import sleep

import random
from cached_property import cached_property
from datetime import datetime
from datetime import timedelta, time
from module.base.timer import Timer
from module.base.protect import random_sleep
from module.exception import ScriptError, TaskEnd
from module.logger import logger
from tasks.BondlingFairyland.assets import BondlingFairylandAssets
from tasks.BondlingFairyland.config import BondlingMode, BondlingClass, BondlingSwitchSoul, BondlingConfig, BondlingPlatePriority, UserStatus
from tasks.Component.GeneralBattle.config_general_battle import GeneralBattleConfig
from tasks.Component.GeneralBattle.general_battle import BattleAction, BattleContext, ExitMatcher, GeneralBattle
from tasks.Component.GeneralInvite.general_invite import GeneralInvite
from tasks.Component.GeneralRoom.general_room import GeneralRoom
from tasks.Component.SwitchSoul.switch_soul import SwitchSoul, switch_parser
from tasks.GameUi.default_pages import page_battle_result, random_click
from tasks.GameUi.game_ui import GameUi
from tasks.GameUi.matcher import any_of
from tasks.GameUi.page import page_main, page_bondling_fairyland, page_shikigami_records, page_mall, page_mall_recommend
from tasks.WeeklyPurchase.assets import WeeklyPurchaseAssets


class BondlingNumberMax(Exception):
    pass


PLATE_COUNT_MAX = 200  # 识盘数量上限(游戏内 x/200), 超出视为识别异常

# 地域序号 -> 中文名(仅用于日志)。界面上的地域文字是「点箭头要去的地方」而非当前地域, 不能拿来判定
AREA_NAME = {1: '平安京', 2: '逢魔之原'}

# _enter_target_ball 的三种返回
ENTER_OK = 'ok'              # 进了结契页且契灵名对得上(OCR 读不到时也放行)
ENTER_MISMATCH = 'mismatch'  # 两次尝试进的都是别的契灵
ENTER_NO_BALL = 'no_ball'    # 没点进去/没进结契页, 交回 run_stone / run_search 分支


class ScriptTask(GameUi, GeneralInvite, GeneralRoom, GeneralBattle, SwitchSoul, BondlingFairylandAssets, WeeklyPurchaseAssets):
    """ 契灵 """

    last_plate_count: int = None  # 上一次识别到的契灵盘子数量
    plate_interval: int = None  # 契灵盘子数量间隔(一般为1)
    _effective_mode: BondlingMode = None  # 生效模式: 智能选盘解析后的 MODE2/3/4; 非 MODE_AUTO 时恒等于配置值
    _auto_degraded: bool = False  # 本轮(单个契灵球)智能选盘识别失败已降级, 降级期间不再重复识别
    _area_confirmed: int = None  # 本轮已确认站在哪个地域(1 平安京 / 2 逢魔之原); None 表示未知
    _verify_fail_count: int = 0  # 连续未命中目标契灵的轮数, 达到 3 轮收手

    def random_sleep_before_action(self) -> bool:
        """沿用式神活动的行动前随机休息，并在休息后重新检查时间限制。"""
        if self.config.bondling_fairyland.bondling_config.random_sleep:
            random_sleep(probability=0.2)
        if datetime.now() - self.start_time >= self.limit_time:
            logger.info('BondlingFairyland time limit reached after random sleep')
            return False
        return True

    def _exit_matcher(self) -> ExitMatcher | None:
        return any_of(self.I_BALL_FIRE, self.I_CHECK_BONDLING_FAIRYLAND, self.I_GI_EMOJI_1, self.I_GI_EMOJI_2)

    def _register_custom_pages(self) -> None:
        page_result = self.navigator.resolve_page(page_battle_result)
        if page_result is None:
            return
        logger.info('Update page_battle_result')
        page_result.recognizer = any_of(self.I_BATTLE_FAIL_ABANDON, self.I_CAP_AGAIN, self.I_CAP_SUCCESS,
                                        self.I_CAP_FAILURE, self.I_BATTLE_FAIL, self.I_BATTLE_SUCCESS,
                                        page_result.recognizer)
        # 契灵结算弹窗会叠在战斗页面上，需要更高优先级避免被底层战斗页抢先识别。
        page_result.priority = 50

    def _handle_result(self, context: BattleContext, cfg: GeneralBattleConfig) -> BattleAction:
        context.reward_no_battle_ts = None
        # 连战判断跟随结契设置(与识盘档位无关, 智能选盘也不再联动)
        cap_again = self.config.bondling_fairyland.bondling_config.continuous
        clicked = False
        if cap_again:
            # 开启连续结契需要重置点击记录(连点10次)
            if self.appear_then_click(self.I_CAP_AGAIN, interval=1):
                clicked = True
            self.device.click_record_clear()
        else:
            clicked = self._handle_battle_fail_abandon()
        context.is_win = self.appear(self.I_CAP_SUCCESS) or self.appear(self.I_BATTLE_SUCCESS)
        if not clicked:
            self.click(random_click(), interval=1.2)
        return BattleAction.CONTINUE

    def _handle_battle_fail_abandon(self, timeout: float = 3.0, max_attempts: int = 3) -> bool:
        """等待并点击“放弃结契”，确认按钮消失后再继续处理结算页。"""
        # 成功结算没有“放弃结契”，不要为正常成功页面增加等待。
        if self.appear(self.I_CAP_SUCCESS) or self.appear(self.I_BATTLE_SUCCESS):
            return False

        logger.info('Wait for battle fail abandon')
        timeout_timer = Timer(timeout).start()
        attempts = 0
        while not timeout_timer.reached():
            if attempts == 0 and (
                self.appear(self.I_CAP_SUCCESS)
                or self.appear(self.I_BATTLE_SUCCESS)
            ):
                logger.info('Bondling result confirmed successful, skip abandon')
                return False
            if not self.appear(self.I_BATTLE_FAIL_ABANDON):
                if attempts > 0:
                    logger.info('Battle fail abandon disappeared')
                    return True
            elif attempts < max_attempts and self.appear_then_click(
                self.I_BATTLE_FAIL_ABANDON,
                interval=0.5,
            ):
                attempts += 1
                logger.info(f'Click battle fail abandon: {attempts}/{max_attempts}')
            self.screenshot()

        if attempts > 0:
            if self.appear(self.I_BATTLE_FAIL_ABANDON):
                logger.warning(
                    'Battle fail abandon did not disappear after '
                    f'{attempts} click(s)'
                )
            else:
                logger.info('Battle fail abandon disappeared')
            # 已点击过时禁止同一轮再执行安全区随机点击，避免误触其他结算操作。
            return True

        logger.warning(
            f'Battle fail abandon did not appear within {timeout:g} seconds'
        )
        return False

    def _handle_reward(self, context: BattleContext, config: GeneralBattleConfig) -> BattleAction:
        is_win = context.is_win
        # 抓捕成功才算成功, 奖励不算成功
        ret = super()._handle_reward(context, config)
        context.is_win = is_win
        return ret

    def click_fire(self):
        # 队友进房后、点开始挑战前, 采样房间锁定状态(契灵锁定后系统会自动开战)
        self.screenshot()
        self._room_locked = self.is_in_room(False) and bool(self.appear(self.I_LOCK))
        logger.info(f'Bondling room locked: {self._room_locked}')
        return super().click_fire()

    def _prepare_click_ready(self, context: BattleContext, config: GeneralBattleConfig) -> bool:
        # 已锁定则跳过准备按钮点击(避免误匹配点到右侧式神), 等系统自动开战
        if getattr(self, '_room_locked', False):
            return False
        return super()._prepare_click_ready(context, config)

    def _handoff_role(self) -> UserStatus:
        """handoff1/handoff2 按绝对天数序号奇偶决定本次运行身份(严格一天一换)。

        用 date.toordinal() 而不是 day: toordinal 是从公元 1 年 1 月 1 日起算的
        连续天数, 每过一天严格 +1, 因此奇偶必然交替, 跨月/跨年/闰年都不会出现
        连任(day % 2 会有 31 号 -> 次月 1 号连续两天为奇数日的偏差)。

        toordinal 为奇数: handoff1 当队长, handoff2 当队员
        toordinal 为偶数: handoff2 当队长, handoff1 当队员
        跨零点时以任务启动时的日期为准, 运行过程中不再重算。
        """
        status = self.config.bondling_fairyland.bondling_config.user_status
        if status not in (UserStatus.handoff1, UserStatus.handoff2):
            return status
        today = datetime.now()
        ordinal = today.toordinal()
        is_odd = ordinal % 2 == 1
        weekday_cn = '一二三四五六日'[today.weekday()]
        if status == UserStatus.handoff1:
            role = UserStatus.LEADER if is_odd else UserStatus.MEMBER
        else:
            role = UserStatus.MEMBER if is_odd else UserStatus.LEADER
        logger.info(
            f'契灵 handoff: 今天 {today:%Y-%m-%d} 周{weekday_cn} {today:%H:%M:%S}, '
            f'天数序号 {ordinal} 为{"奇数" if is_odd else "偶数"}, '
            f'配置 {status.value} 本次身份 = {role.value}'
        )
        return role

    def run(self):
        cong = self.config.bondling_fairyland
        self._effective_mode = cong.bondling_config.bondling_mode  # 智能选盘在 switch_ball 中解析覆盖, 其余模式恒等于配置值

        if cong.bondling_config.check_enable:
            logger.hr('第一步, 检查契忆数量', 2)
            self.goto_page(page_mall_recommend, confirm_wait=2.5, accepted_pages=(page_mall,))
            self.ui_click(self.I_MALL_SCCALES, self.I_MALL_SCCALES_CHECK)
            self.ui_click(self.I_MALL_BONDLINGS_SURE, self.I_MALL_BONDLINGS_ON)
            MAX_COUNT = cong.bondling_config.limit_num
            cu, re, total = self.O_BL_CHECK_MONEY.ocr_digit_counter(self.device.image)
            if cu > 10000:  # 识别出现问题进行补正
                cu = int(str(cu)[1:])
            if cu >= MAX_COUNT:
                logger.info(f'契忆数量: {cu} 大于 {MAX_COUNT}')
                self.finish_task_navigation()
                self.set_next_run(task='BondlingFairyland', finish=True, success=True)
                raise TaskEnd
            logger.info(f'契忆数量: {cu} 小于 {MAX_COUNT}, 继续任务')
        logger.hr('第二步, 切换御魂', 2)
        self.switch_soul()
        logger.hr('第三步, 前往契灵主界面', 2)
        self.goto_page(page_bondling_fairyland)
        logger.hr('第四步, 开始战斗准备', 2)
        self.current_count = 0
        self.limit_count = cong.bondling_config.limit_count  # 默认limit_count值
        self._area_confirmed = None
        self._verify_fail_count = 0
        logger.hr('前往契灵地域')
        idx = BondlingClass.get_index(cong.bondling_config.bondling_stone_class)
        if idx is None:
            logger.error(f'无法解析契灵配置: {cong.bondling_config.bondling_stone_class}')
        else:
            self.goto_ball_area(idx)

        if cong.bondling_config.bondling_mode == BondlingMode.MODE1:  # model1只刷探查
            if cong.bondling_config.user_status != UserStatus.ALONE:
                raise ValueError(
                    f'Now is model1, but user status is not alone, current: {cong.bondling_config.user_status.value}')
            self.run_search(cong.bondling_config)
            self.finish_task_navigation()
            self.set_next_run(task='BondlingFairyland', finish=True, success=True)
            raise TaskEnd
        match cong.bondling_config.user_status:
            case UserStatus.handoff1 | UserStatus.handoff2:
                # 严格一天一换: 天数序号为奇数时 handoff1 当队长, 偶数时 handoff2 当队长, 全程不再互切身份
                if self._handoff_role() == UserStatus.LEADER:
                    self.switch_ball()
                else:
                    self.run_member()
            case UserStatus.LEADER | UserStatus.ALONE:
                self.switch_ball()
            case UserStatus.MEMBER:
                self.run_member()
            case _:
                logger.error(f'未知的用户身份: {cong.bondling_config.user_status}')

    def _create_private_bond_team(self):
        if not self.ensure_private():
            raise ScriptError('契灵建房失败：未能确认不公开，取消创建房间')
        logger.info('Bondling private confirmed, create team')
        return self.create_ensure(ensure_rules=[self.I_CREATE_TEAM])

    def _room_cooperation(self):
        """覆写 GeneralInvite._room_cooperation：peer 改从自身配置的
        invite_config.cooperation_script 解析（对齐 DraftDuel 参照实现）。

        不依赖 _battle_cooperation_task：调度器对 BATTLE_TASKS 预置
        _battle_cooperation_prepared=True 使 prepare_battle_cooperation 短路，
        该属性在调度路径下永远为空，基类取 peer 恒为 ''
        （2026-11-07 实测：7 天 0 次 Cooperation completed，队员 9 次全部靠超时结束）。
        """
        runtime = getattr(self.config, 'cooperation_runtime', None)
        peer = self.config.bondling_fairyland.invite_config.cooperation_script.strip()
        if runtime is None or not peer:
            return runtime, 'BondlingFairyland', ''
        if self.config.bondling_fairyland.bondling_config.user_status == UserStatus.ALONE:
            return runtime, 'BondlingFairyland', ''
        return runtime, 'BondlingFairyland', peer

    def _begin_bondling_completion_phase(self):
        runtime, task, peer = self._room_cooperation()
        self._bondling_completion_since = (
            runtime.begin_completion_phase(task, peer) if peer else datetime.now().timestamp()
        )

    def _notify_bondling_completion(self, reason):
        runtime, task, peer = self._room_cooperation()
        if not peer:
            return False
        runtime.notify_task_completion(task, peer, reason)
        return True

    def _bondling_peer_finished(self):
        runtime, task, peer = self._room_cooperation()
        if not peer:
            return False
        since = getattr(self, '_bondling_completion_since', None)
        if since is None:
            return False
        reason = runtime.peer_task_completion(task, peer, since)
        if reason:
            logger.info(f'契灵：队长已结束本轮任务，队员收尾退出：{reason}')
            return True
        return False

    def run_leader(self):
        self.prepare_battle_cooperation('BondlingFairyland')
        self._begin_bondling_completion_phase()
        """  点击 求援， 组队模式  """
        logger.hr('Start run leader', 2)
        success = True
        is_first = True
        while 1:
            def create_bond_team():
                click_count = 0
                while 1:
                    self.screenshot()
                    if self.appear(self.I_GI_IN_ROOM):
                        return True
                    if click_count >= 6:
                        logger.error('Click fire failed')
                        logger.error(
                            'You might need to check your bondling number. It most possibly arrived to the max 500')
                        raise BondlingNumberMax
                    if self.check_and_invite(True):
                        continue
                    # 某些活动的时候出现 “选择共鸣的阴阳师”
                    if self.appear_then_click(self.I_UI_CONFIRM, interval=1):
                        continue
                    if self.appear(self.I_CREATE_TEAM, interval=1):
                        self._create_private_bond_team()
                        continue
                    # 求援
                    if self.appear(self.I_BALL_AREA, interval=1):
                        return False
                    if self.appear(self.I_BALL_HELP, interval=1):
                        cu, res, total = self.O_B_BALL_NUMBER.ocr(self.device.image)
                        logger.info(f'ball is cu {cu}, total {total}')
                        if cu <= 0 and total == 99:
                            logger.info('ball is not enough')
                            return False
                        if self.appear_then_click(self.I_BALL_HELP, interval=2):
                            sleep(1)
                            click_count += 1
                            continue

            self.screenshot()

            if success:
                is_first = True
                if not create_bond_team():
                    # 战斗胜利后 create_bond_team 返回 False 有两种情况：
                    # ① 球数耗尽('ball is not enough')；② 回到球区(I_BALL_AREA)——
                    # 这是正常回合结束(每颗球单独建房重邀)，不代表任务结束。
                    # 任务级结束通知统一放在 switch_ball 出口，不在此发：
                    # 否则队员在第一轮战斗后收到 no_bondling_available 提前退出，
                    # 队长后续每颗球都在向已退出的队员空发邀请
                    # (2026-11-07 15:33 oas1/oas2 实例，通知链修复后首次显形)。
                    return True

            self.check_and_invite(True)

            if self.current_count >= self.limit_count:
                if self.appear(self.I_GI_IN_ROOM):
                    # 次数达到也要邀请好友进房间,然后退出,不然队员无法判断是否完成契灵,出现异常
                    notified = self._notify_bondling_completion('count_limit_reached')
                    if not notified:
                        self.invite_friends(self.config.bondling_fairyland.invite_config)
                    # 等待三秒让队员进房间,避免队员没进房间出现异常
                    sleep(3)
                    logger.info(f'契灵次数:{self.current_count}已完成,退出')
                    break

            if datetime.now() - self.start_time >= self.limit_time:
                if self.appear(self.I_GI_IN_ROOM):
                    logger.info('bondling_fairyland time limit out')
                    self._notify_bondling_completion('time_limit_reached')
                    break

            if self.appear(self.I_GI_IN_ROOM):
                if not self.random_sleep_before_action():
                    break
                # 点击挑战
                if not is_first:
                    if self.run_invite(config=self.config.bondling_fairyland.invite_config):
                        success = self.run_general_battle(self.config.bondling_fairyland.battle_config)
                        is_first = False
                    else:
                        # 邀请失败，退出任务
                        logger.warning('Invite failed and exit this bondling_fairyland task')
                        success = False
                        break

                # 第一次会邀请队友
                elif is_first:
                    if not self.run_invite(config=self.config.bondling_fairyland.invite_config, is_first=is_first):
                        logger.warning('Invite failed and exit this bondling_fairyland task')
                        success = False
                        break
                    else:
                        is_first = False
                        success = self.run_general_battle(self.config.bondling_fairyland.battle_config)
                        continue
        self._notify_bondling_completion('leader_stopped')
        # 当结束或者是失败退出循环的时候只有两个UI的可能，在房间或者是在组队界面
        # 如果在房间就退出
        if self.exit_room():
            pass
        # 如果在组队界面就退出
        if self.exit_team():
            pass

        self.finish_task_navigation()
        self.set_next_run(task='BondlingFairyland', finish=True, success=True)
        raise TaskEnd

    def run_member(self):
        self.prepare_battle_cooperation('BondlingFairyland')
        self._begin_bondling_completion_phase()
        logger.hr('Start run member', 2)
        # 开始等待队长拉人
        wait_time = self.config.bondling_fairyland.invite_config.wait_time
        wait_timer = Timer(wait_time.minute * 60)
        wait_timer.start()
        success = True

        # 进入战斗流程
        self.device.stuck_record_add('BATTLE_STATUS_S')

        while 1:

            if self._bondling_peer_finished():
                break
            self.screenshot()

            if wait_timer.reached():
                logger.info(f"队员等待超时:{wait_timer.current()}, 退出")
                break

            if datetime.now() - self.start_time >= self.limit_time:
                logger.info('BondlingFairyland time limit out')
                break

            if self.check_then_accept():
                continue

            if self.is_in_room(False):
                logger.info("契灵：已经在组队房间中")
                # 开战前采样锁定状态。锁定房间会自动准备，进入准备页后不应再点击。
                self.screenshot()
                self._room_locked = bool(self.appear(self.I_LOCK))
                logger.info(f'Bondling room locked: {self._room_locked}')
                battle_state = self.wait_battle(
                    wait_time=self.config.bondling_fairyland.invite_config.wait_time
                )
                if battle_state is True:
                    self.run_general_battle(self.config.bondling_fairyland.battle_config)
                    wait_timer.reset()
                    # 进入战斗流程
                    self.device.stuck_record_add('BATTLE_STATUS_S')
                elif battle_state is None:
                    # 接受邀请时队长已经开战，游戏会把队员退回契灵主界面。
                    # 这不是房间销毁，继续等待队长下一轮邀请。
                    logger.info('契灵：邀请接受过慢，未赶上本轮战斗，继续等待下一次邀请')
                    continue
                else:
                    break
            # 队长秒开的时候，检测是否进入到战斗中
            elif self.is_in_battle(False):
                self.run_general_battle(self.config.bondling_fairyland.battle_config)
                wait_timer.reset()
                # 进入战斗流程
                self.device.stuck_record_add('BATTLE_STATUS_S')
                continue

        while 1:
            # 有一种情况是本来要退出的，但是队长邀请了进入的战斗的加载界面
            if self.appear(self.I_CHECK_MAIN) or self.appear(self.I_CHECK_EXPLORATION) or self.appear(
                    self.I_CHECK_BONDLING_FAIRYLAND) or self.appear(self.I_BALL_AREA) or self.appear(
                    self.I_BALL_HELP):
                break
            # 如果可能在房间就退出
            if self.exit_room():
                pass
            # 如果还在战斗中，就退出战斗
            if self.exit_battle():
                pass
        # member 与 handoff 在这条路径上都是以队员身份收尾, 需要自行结束任务
        if self.config.bondling_fairyland.bondling_config.user_status in (
                UserStatus.MEMBER, UserStatus.handoff1, UserStatus.handoff2):
            self.finish_task_navigation()
            self.set_next_run(task='BondlingFairyland', finish=True, success=True)
            raise TaskEnd

    def _is_auto_mode(self) -> bool:
        return self.config.bondling_fairyland.bondling_config.bondling_mode == BondlingMode.MODE_AUTO

    @staticmethod
    def _valid_or_zero(cu: int, res: int, total: int) -> int:
        """识盘数量合法性校验(纯函数, 供离线测试): 解析失败或超出 [0, PLATE_COUNT_MAX] 按 0 处理, 单项异常不中断"""
        if cu < 0 or cu > PLATE_COUNT_MAX or (cu == 0 and cu + res == total):
            return 0
        return cu

    @staticmethod
    def _majority_value(values: list) -> int:
        """采样取众数(纯函数, 供离线测试); 无众数(各值互不相同)时取首个采样值"""
        for v in set(values):
            if values.count(v) >= 2:
                return v
        return values[0]

    @staticmethod
    def _select_plate(readings: dict, tie_break: BondlingPlatePriority) -> BondlingMode | None:
        """按三档识盘数量选盘(纯函数, 供离线测试): 数量最多者胜, 平局按 tie_break 优先级(其余档位按低→中→高排后);
        三档全部为 0 时返回 None。readings 形如 {MODE2: 低级, MODE3: 中级, MODE4: 高级}"""
        priority = {
            BondlingPlatePriority.LOW_FIRST: (BondlingMode.MODE2, BondlingMode.MODE3, BondlingMode.MODE4),
            BondlingPlatePriority.MEDIUM_FIRST: (BondlingMode.MODE3, BondlingMode.MODE2, BondlingMode.MODE4),
            BondlingPlatePriority.HIGH_FIRST: (BondlingMode.MODE4, BondlingMode.MODE2, BondlingMode.MODE3),
        }.get(tie_break, (BondlingMode.MODE2, BondlingMode.MODE3, BondlingMode.MODE4))
        best = None
        for mode in priority:
            if readings.get(mode, 0) > 0 and (best is None or readings[mode] > readings[best]):
                best = mode
        return best

    def _read_plate_counts(self) -> dict:
        """单帧识别三档识盘数量(百物/千咒/万象)。解析失败或超出合法范围的项按 0 处理, 不中断"""
        readers = {
            BondlingMode.MODE2: self.O_B_LOW_NUMBER,
            BondlingMode.MODE3: self.O_B_MEDIUM_NUMBER,
            BondlingMode.MODE4: self.O_B_HIGH_NUMBER,
        }
        self.screenshot()
        readings = {}
        raws = {}
        for mode, ocr in readers.items():
            cu, res, total = ocr.ocr(self.device.image)
            raws[mode] = (cu, res, total)
            readings[mode] = self._valid_or_zero(cu, res, total)
        if any(v == 0 for v in readings.values()):
            # 顶栏读不到数字多半是界面还没切到结契页, 这里把原始读数打出来便于定位
            logger.info(f'识盘原始读数: 低级={raws[BondlingMode.MODE2]}, 中级={raws[BondlingMode.MODE3]}, 高级={raws[BondlingMode.MODE4]}')
        return readings

    def _wait_catch_ui(self, timeout: float = 15) -> bool:
        """等待进入结契界面(以「挑战」按钮 I_BALL_FIRE 为准); 顶栏三档数量只在该界面存在"""
        timer = Timer(timeout).start()
        while not timer.reached():
            if self.in_catch_ui(screenshot=True):
                return True
            sleep(0.5)
        return False

    def _detect_effective_mode(self) -> BondlingMode | None:
        """智能选盘: 采样识别三档识盘数量并选出生效模式; 三档均为 0 时返回 None。

        采样规则: 前两帧逐项一致且非 0 则采纳; 出现不一致或 0 结果时补采第三帧,
        逐项取众数(0 结果若被第三帧非 0 有效值挽救则采纳挽救值)。
        三档全 0 时按 2s/4s 递增等待重试, 排除切页动画期误识别。"""
        if not self._wait_catch_ui(timeout=15):
            logger.warning('智能选盘: 15 秒内未进入结契界面, 本次跳过识别')
            return None
        sleep(1)  # 等顶栏数字渲染稳定
        tie_break = self.config.bondling_fairyland.bondling_config.plate_tie_break
        modes = (BondlingMode.MODE2, BondlingMode.MODE3, BondlingMode.MODE4)
        readings = {}
        for attempt in range(3):
            if attempt:
                sleep(2 * attempt)
            s1 = self._read_plate_counts()
            s2 = self._read_plate_counts()
            need_third = any(s1[m] != s2[m] or s1[m] == 0 for m in modes)
            s3 = self._read_plate_counts() if need_third else None
            readings = {}
            for m in modes:
                values = [s1[m], s2[m]] + ([s3[m]] if s3 is not None else [])
                if s1[m] == s2[m] == 0 and s3 is not None and s3[m] != 0:
                    readings[m] = s3[m]  # 0 结果被第三帧有效值挽救
                else:
                    readings[m] = self._majority_value(values)
            if any(v > 0 for v in readings.values()):
                break
        logger.info(
            f'识盘数量识别: 低级(百物)={readings[BondlingMode.MODE2]}, '
            f'中级(千咒)={readings[BondlingMode.MODE3]}, 高级(万象)={readings[BondlingMode.MODE4]}')
        selected = self._select_plate(readings, tie_break)
        if selected is None:
            logger.warning('智能选盘: 三档识盘数量均为 0')
        else:
            logger.info(f'智能选盘选中: {selected.value}')
        return selected

    def _switch_effective_mode(self, detected: BondlingMode) -> None:
        """写入生效模式并切换结契设置; 盘子档位变化后重置数量追踪, 避免跨档误判"""
        logger.info(f'智能选盘生效模式切换: {self._effective_mode} -> {detected}')
        self._effective_mode = detected
        self.last_plate_count = None
        self.plate_interval = None
        self.capture_setting(detected)

    def switch_ball(self):
        logger.hr('开始切换契灵柱位', 2)
        cong = self.config.bondling_fairyland

        bondling_config = cong.bondling_config
        battle_config = cong.battle_config

        logger.info(f'抓捕契灵: [{bondling_config.bondling_stone_class}] ')
        idx = BondlingClass.get_index(bondling_config.bondling_stone_class)
        current_ball_index = idx if idx is not None else 1
        capture_setting_checked = False
        while 1:
            if not self.in_search_ui(screenshot=True):
                self.goto_page(page_bondling_fairyland)
                continue
            if bondling_config.bondling_mode != BondlingMode.MODE1:
                target_name = bondling_config.bondling_stone_class.value
                enter_ret = self._enter_target_ball(target_name, current_ball_index)
                if enter_ret == ENTER_OK:
                    self._verify_fail_count = 0
                    logger.info(f'当前柱位: {current_ball_index}')
                elif enter_ret == ENTER_MISMATCH:
                    # 契灵不符只是选错了位置, 不消耗式盘, 直接进下一轮; 连续 3 轮说明地域/柱位假设失效
                    self._verify_fail_count += 1
                    logger.error(f'目标契灵[{target_name}] 第 {self._verify_fail_count} 轮未命中')
                    if self._verify_fail_count >= 3:
                        logger.error('连续 3 轮未命中目标契灵, 结束本轮任务')
                        break
                    continue
                else:
                    if self.run_stone(bondling_config.bondling_stone_enable):
                        continue
                    elif bondling_config.bondling_search_enable and bondling_config.user_status == UserStatus.ALONE:
                        if self.run_search(bondling_config, limit_cnt=random.randint(5, 20)):
                            logger.info('探查完成, 尝试结契')
                            continue
                        else:
                            break  # 时间到了或次数到了直接退出
                    else:
                        logger.info('没有鸣契石可用, 退出')
                        break
                # 检查结契设置
                if self._is_auto_mode():
                    self._auto_degraded = False
                    detected = self._detect_effective_mode()
                    if detected is None:
                        # 多次采样仍读不到数量(界面异常/三档确实为空): 降级为低级盘继续,
                        # 由 run_catch 的盘子检查决定是否真的没得打, 不让识别异常直接结束任务
                        logger.error('智能选盘: 采样失败, 本轮降级为低级盘继续')
                        self._auto_degraded = True
                        detected = BondlingMode.MODE2
                    if detected != self._effective_mode or not capture_setting_checked:
                        self._switch_effective_mode(detected)
                    capture_setting_checked = True
                elif not capture_setting_checked:
                    self.capture_setting(bondling_config.bondling_mode)
                    capture_setting_checked = True
                try:
                    # 执行捕捉
                    if self.run_catch(bondling_config, battle_config):
                        logger.info(f'结契成功, 当前柱位: {current_ball_index}')
                    else:
                        break
                except BondlingNumberMax:
                    logger.error('结契数量已达上限, 退出')
                    break
            else:
                # 否则就是模式1
                break

        logger.info('契灵之境任务结束')
        # 队长整个任务到此结束(无结契石/盘子耗尽/球数耗尽/BondlingNumberMax/
        # run_catch 内次数或时间到)，统一在这里通知队员收尾退出；
        # peer 为空或 ALONE 时 _notify_bondling_completion 内部自动跳过。
        # run_leader 内 break 的路径(次数到/时间到/邀请失败)会在 run_leader
        # 内部直接 TaskEnd，走不到这里，那些路径已有各自通知
        # (count_limit_reached / time_limit_reached / leader_stopped)。
        self._notify_bondling_completion('no_bondling_available')
        self.finish_task_navigation()
        self.set_next_run(task='BondlingFairyland', finish=True, success=True)
        raise TaskEnd

    def run_stone(self, bondling_stone_enable: bool):
        """
        使用结契石 进行召唤 契灵
        :param bondling_stone_enable:
        :return:
        (0) 不开启使用结契石，(探查界面)返回False
        (1) 没有结契石了，(探查界面)返回False
        """
        # 没有启用使用石头购买契灵或者当前不在购买界面则直接退出
        if not bondling_stone_enable or not self.appear(self.I_STONE_SURE):
            self.ui_click_until_disappear(self.I_STONE_CLOSE, interval=1.2)
            return False
        cu, res, total = self.O_B_STONE_NUMBER.ocr(self.device.image)
        # 如果没有石头了
        if cu == 0 and cu + res == total:
            self.ui_click_until_disappear(self.I_STONE_CLOSE, interval=1.2)
            logger.warning(f'已经没有鸣契石召唤契灵了')
            return False
        while 1:
            self.screenshot()
            if not self.appear(self.I_STONE_SURE):
                sleep(random.uniform(1.5, 2))  # 等待购买后的动画, 否则已经买了但是下次再点击还会出现该界面
                return True
            for i in range(3):
                if self.appear_then_click(self.I_BUY_PLUS, interval=1):
                    sleep(0.5)
            if self.appear_then_click(self.I_GI_SURE, interval=1):
                continue
            if self.appear_then_click(self.I_STONE_SURE, interval=1):
                continue

    def run_search(self, bondling_config: BondlingConfig, limit_cnt: int = None):
        """
        运行探查
        :return:
        (1) 超出战斗的次数的了，(探查页面)返回False
        (2) 超过时间限制了，(探查页面)返回False
        (3) 打满五只球了，(探查界面)返回True
        (4) 打满对应limit_cnt次, (探查界面)返回True
        """
        self.lock_team()
        while 1:
            # 检查是不是在探查界面，
            if not self.in_search_ui(screenshot=True):
                continue
            # 检查是否打满limit_cnt次
            if limit_cnt is not None and limit_cnt <= 0:
                return True
            # 检查是否有挑战次数
            if self.current_count >= bondling_config.limit_count:
                logger.warning(f'No challenge count, exit')
                return False
            # 检查是否到了限制时间
            if datetime.now() - self.start_time >= self.limit_time:
                logger.warning(f'No time, exit')
                return False
            if not self.random_sleep_before_action():
                return False
            if self.click_search():
                self.run_general_battle(self.general_battle_config, exit_matcher=self.I_BF_STORE)
                if limit_cnt is not None:
                    limit_cnt = limit_cnt - 1
                    logger.info(f'Remain search battle: {limit_cnt}')
            else:
                logger.warning(f'Full five ball')
                return True

    def run_catch(self, bondling_config: BondlingConfig, battle_config: GeneralBattleConfig):
        """
        执行捕捉的(确保进入了结契界面)
        :return:
        (1) 盘子没了，返回False (退出页面是结契界面)
        (2) 时间到了，返回False (退出页面是结契界面)
        (3) 挑战次数到了，返回False (退出页面是结契界面)
        (4) 捕获成功，返回True (退出页面是捕获的页面)
        """
        logger.hr('Start run catch', 2)
        self.lock_team()

        def check_plate_number():
            match self._effective_mode:
                case BondlingMode.MODE2:
                    target_plate = self.O_B_LOW_NUMBER
                case BondlingMode.MODE3:
                    target_plate = self.O_B_MEDIUM_NUMBER
                case BondlingMode.MODE4:
                    target_plate = self.O_B_HIGH_NUMBER
                case _:
                    logger.error('Invalid bondling mode')
                    return False
            self.screenshot()
            cu, res, total = target_plate.ocr(self.device.image)
            # TODO: 优化此处, 仅用上一次识别结果来判断, 可能还会继续引起偏差, 但是用有限队列存储则强制需要多个正确识别结果, 要求较高
            if cu == 0 and cu + res == total:
                # 识别成0, 但是和上次数据之间波动较大, 认为当前这次识别出错
                if self.plate_interval and self.last_plate_count and cu != self.last_plate_count - self.plate_interval:
                    logger.warning(f'Plate number maybe recognize error, continue fire. last plate number:{self.last_plate_count}')
                    self.last_plate_count = self.last_plate_count - self.plate_interval  # 计算本次真实值
                    return True
                # 智能选盘: 当前目标盘读数为 0, 重新识别是否还有其他档位可打
                if self._is_auto_mode() and not self._auto_degraded:
                    detected = self._detect_effective_mode()
                    if detected is not None and detected != self._effective_mode:
                        self._switch_effective_mode(detected)
                        return True
                logger.warning(f'No plate number, exit')
                return False
            if self.last_plate_count and not self.plate_interval:
                self.plate_interval = self.last_plate_count - cu
            self.last_plate_count = cu
            return True

        def check_ball_number():
            self.screenshot()
            cu, res, total = self.O_B_BALL_NUMBER.ocr(self.device.image)
            if cu == 0 and cu + res == total and total == 99:
                logger.warning(f'No ball number, exit')
                return False
            return True

        # 检查盘子
        if not check_plate_number():
            return False
        # 检查抓捕契灵剩余数量
        if not check_ball_number():
            return False

        # 开始执行循环
        success = True
        logger.hr(f'开始执行战斗循环', 2)
        while 1:
            self.screenshot()

            if self.appear(self.I_BALL_AREA):
                return True

            # 如果不在结契界面，就等待
            if not self.in_catch_ui():
                continue

            # 检查是否有盘子
            if not check_plate_number():
                logger.warning(f'No plate number, exit')
                return False
            # 检查是否有挑战次数
            if self.current_count >= bondling_config.limit_count:
                logger.warning(f'No challenge count, exit')
                return False
            # 检查是否到了限制时间
            if datetime.now() - self.start_time >= self.limit_time:
                logger.warning(f'No time, exit')
                return False

            # 引用配置
            cong = self.config.bondling_fairyland
            match cong.bondling_config.user_status:
                case UserStatus.ALONE:
                    if not self.random_sleep_before_action():
                        return False
                    self.run_alone()
                    self.run_general_battle(battle_config)
                case _:
                    if self.run_leader():
                        return success

    def is_room_dead(self) -> bool:
        # 如果在探索界面或者是出现在组队界面，那就是可能房间死了
        sleep(0.5)
        if self.appear(self.I_MATCHING) or self.appear(self.I_CHECK_EXPLORATION):
            sleep(0.5)
            if self.appear(self.I_MATCHING) or self.appear(self.I_CHECK_EXPLORATION):
                return True
        return False

    def ball_click(self, index: int) -> bool:
        """
        点击球, 进去结契战斗的界面
        :param index:
        :return:
        """

        def get_click_target(ind: int):
            """获取对应契灵点击位置

            每地域 4 根柱、契灵位置固定, 8 种契灵按序号折回地域内柱位 1..4:
            1-4 落在平安京柱 1-4, 5-8 落在逢魔之原柱 1-4。
            """
            match = {
                1: self.C_STONE_1,
                2: self.C_STONE_2,
                3: self.C_STONE_3,
                4: self.C_STONE_4,
            }
            return match[(ind - 1) % 4 + 1]

        click_target = get_click_target(index)
        click_count = 0
        logger.info(f'点击柱位: {index}')
        while 1:
            self.screenshot()
            if self.appear(self.I_BALL_HELP):
                return True
            if click_count >= 3:
                return False
            # 点击
            if self.click(click_target, interval=1):
                click_count += 1

    def goto_ball_area(self, index: int):
        """进入契灵对应地域, 最终停在探查界面(保留旧接口, 内部统一走 ensure_area)"""
        self.ensure_area(self._area_of_index(index), force=True)

    def _area_of_index(self, index: int) -> int:
        """契灵序号 -> 地域序号: 1-4 平安京, 5-8 逢魔之原"""
        return 1 if 1 <= index <= 4 else 2

    def ensure_area(self, area: int, force: bool = False) -> bool:
        """确保当前站在目标地域

        旧实现用「左下地域按钮重新出现」当切换完成信号, 而它在地域页消失、一点下去
        切换动画期就回来了, 于是 0.7 秒就宣告成功(2026-12-03 打到错误契灵的直接原因)。
        改用「地图插画 I_CHECK_AREA 消失 + 探查界面元素出现 + 1 秒稳定」判定。

        :param area: 1 平安京 / 2 逢魔之原
        :param force: 本轮已确认过也强制重切(契灵名对不上时用)
        """
        if not force and self._area_confirmed == area:
            return True
        if not self._open_area_page():
            logger.error('无法打开地域选择页面')
            return False
        btn_name = 'area_1' if area == 1 else 'area_2'
        btn = self.C_AREA_1 if area == 1 else self.C_AREA_2
        for attempt in range(3):
            logger.info(f'切换地域: 目标={AREA_NAME.get(area, area)}, 点击 {btn_name} (第{attempt + 1}次)')
            self.click(btn, interval=1.5)
            if self._wait_area_page_closed():
                self._area_confirmed = area
                return True
        logger.error(f'切换地域失败: {AREA_NAME.get(area, area)}')
        self._area_confirmed = None
        return False

    def _open_area_page(self, timeout: float = 15) -> bool:
        """打开地域选择页, 以地图插画 I_CHECK_AREA 出现为准(该图仅此页命中 0.99, 其余页面 <=0.47)"""
        timer = Timer(timeout).start()
        while not timer.reached():
            self.screenshot()
            if self.appear(self.I_CHECK_AREA):
                return True
            if self.appear_then_click(self.I_BALL_AREA, interval=1.2):
                continue
            sleep(0.3)
        return False

    def _wait_area_page_closed(self, timeout: float = 12) -> bool:
        """等地域页真正关闭并回到探查界面"""
        timer = Timer(timeout).start()
        while not timer.reached():
            self.screenshot()
            if self.appear(self.I_CHECK_AREA):
                sleep(0.5)
                continue
            if self.in_search_ui():
                sleep(1.0)  # 等地域切换动画与柱位渲染稳定
                return True
            sleep(0.5)
        return False

    def _read_bondling_class(self, retry: int = 3) -> str:
        """读结契页左侧的契灵名(竖排 2~3 字, Single 模式原生可读, 实测 0.99~1.00)"""
        for i in range(retry):
            if i:
                sleep(0.6)
            self.screenshot()
            name = (self.O_B_BONDLING_CLASS.ocr(self.device.image) or '').strip()
            if name:
                return name
        return ''

    @staticmethod
    def _name_match(actual: str, target: str) -> bool:
        """契灵名比对: 去掉空白后完全相等, 或互相包含(容忍 OCR 漏字)"""
        a = (actual or '').replace(' ', '')
        t = (target or '').replace(' ', '')
        return bool(a) and bool(t) and (a == t or a in t or t in a)

    def _leave_catch_page(self) -> bool:
        """从结契页退回探查界面; 左上返回连续失效时回落为重进契灵之境"""
        for _ in range(3):
            self.screenshot()
            if self.in_search_ui():
                return True
            if self.appear_then_click(self.I_GI_SURE, interval=0.8):  # 万一弹出确认框
                continue
            if self.appear_then_click(self.I_BACK_YELLOW, interval=0.8):
                continue
        logger.warning('左上返回未生效, 回落为重进契灵之境')
        self.goto_page(page_bondling_fairyland)
        self._area_confirmed = None
        return self.in_search_ui(screenshot=True)

    def _enter_target_ball(self, target_name: str, index: int) -> str:
        """进入目标契灵的结契页并校验契灵名; 不符则强制重切地域再试一次

        :return: ENTER_OK / ENTER_MISMATCH / ENTER_NO_BALL
        """
        slot = (index - 1) % 4 + 1
        area = self._area_of_index(index)
        if not self.ensure_area(area):
            return ENTER_NO_BALL

        for attempt in (1, 2):
            if not self.ball_click(slot):
                logger.warning(f'柱位{slot}点击后未进入结契界面')
                if self.in_catch_ui(screenshot=True):
                    self._leave_catch_page()
                return ENTER_NO_BALL
            if not self._wait_catch_ui(8):
                logger.warning(f'柱位{slot}进入结契界面超时')
                if self.in_catch_ui(screenshot=True):
                    self._leave_catch_page()
                return ENTER_NO_BALL

            actual = self._read_bondling_class()
            if not actual:
                # 读不到不等于错: 放行, 避免把偶发空读当成选错而白扔一次式盘
                logger.warning(f'契灵校验跳过: 未读到契灵名, 地域={AREA_NAME.get(area, area)} 柱位={slot}')
                return ENTER_OK
            if self._name_match(actual, target_name):
                logger.info(f'契灵校验通过: 期望[{target_name}] 实际[{actual}] '
                            f'地域={AREA_NAME.get(area, area)} 柱位={slot}')
                return ENTER_OK

            logger.warning(f'契灵不符: 期望[{target_name}] 实际[{actual}] '
                           f'地域={AREA_NAME.get(area, area)} 柱位={slot}')
            self._leave_catch_page()
            if attempt == 1:
                self.ensure_area(area, force=True)
            else:
                break
        return ENTER_MISMATCH

    def capture_setting(self, mode: BondlingMode) -> None:
        """
        第一次进入任务的时候触发这一项方法：为了确保用户的选择默认是正确的
        在结契的跳转页面，进入结契设置：识盘档位按 mode 勾选，
        自动结契/极简模式固定为开/关，连续结契与羁绊式神按配置项写入
        :param mode: 本轮生效的识盘档位
        :return:
        """
        if mode == BondlingMode.MODE1:
            return None
        cfg = self.config.bondling_fairyland.bondling_config
        logger.info(f'Capture setting mode: {mode}, continuous: {cfg.continuous}, first: {cfg.first_shikigami}')
        self.ui_click(self.I_CLICK_CAPTION, self.I_CAPTION_ENSURE, interval=1)  # 打开结契设置
        self.ui_click_until_appear(self.I_C_AUTO_FALSE,
            page_check=self.I_CAPTION_ENSURE,
            expected_present=False,
            interval=1)  # 自动结契: 固定开启
        self.ui_click_until_appear(self.I_C_MINIMAL_MODE_DISABLE,
            page_check=self.I_CAPTION_ENSURE,
            expected_present=False,
            interval=0.8)  # 极简模式: 固定关闭

        # 识盘档位(= 面板上的"设置战斗策略"本身)
        plate_false, plate_true = {
            BondlingMode.MODE2: (self.I_C_LOW_FALSE, self.I_C_LOW_TRUE),
            BondlingMode.MODE3: (self.I_C_MIDUM_FALSE, self.I_C_MIDUM_TRUE),
            BondlingMode.MODE4: (self.I_C_HIGH_FALSE, self.I_C_HIGH_TRUE),
        }[mode]
        self.ui_click(plate_false, plate_true, interval=1)

        # 连续结契/羁绊式神: 与档位互不联动, 每次进设置按配置写一遍(已达标时 0 点击)
        # 素材语义: _ENABLE 模板出现在"当前关闭"态, 传它=点一次变为开启; 凭素材名反推会写反
        self.ui_click_until_disappear(
            self.I_C_CONTINUOUS_ENABLE if cfg.continuous else self.I_C_CONTINUOUS_DISABLE,
            interval=1, timeout=10)  # 连续结契
        self.ui_click_until_disappear(
            self.I_C_FIRST_ENABLE if cfg.first_shikigami else self.I_C_FIRST_DISABLE,
            interval=1, timeout=10)  # 羁绊式神

        # 点击确定退出
        self.ui_click_until_disappear(self.I_CAPTION_ENSURE, interval=1)
        return None

    def lock_team(self):
        """
        锁定队伍(在探查或者是结契的界面)
        :return:
        """
        while 1:
            self.screenshot()
            if self.appear(self.I_BALL_LOCK):
                break
            if self.appear(self.I_BF_LOCK):
                break
            if self.appear_then_click(self.I_BALL_UNLOCK, interval=1):
                continue
            if self.appear_then_click(self.I_BF_UNLOCK, interval=1):
                continue

    @cached_property
    def limit_time(self) -> timedelta:
        if not self.config.bondling_fairyland.bondling_config.limit_time:
            return timedelta(minutes=20)
        limit_time = self.config.bondling_fairyland.bondling_config.limit_time
        return timedelta(hours=limit_time.hour, minutes=limit_time.minute, seconds=limit_time.second)

    def run_alone(self):
        """
        单人 挑战， 主要是结契时的挑战
        """
        click_count = 0
        while 1:
            self.screenshot()
            if not self.appear(self.I_BALL_FIRE, threshold=0.7):
                break
            if self.appear_then_click(self.I_BALL_FIRE, interval=1):
                click_count += 1
                continue
            if click_count >= 3:
                logger.error('Click fire failed')
                logger.error('You might need to check your bondling number. It most possibly arrived to the max 500')
                raise BondlingNumberMax
            # 某些活动的时候出现 “选择共鸣的阴阳师”
            if self.appear_then_click(self.I_UI_CONFIRM, interval=1):
                continue

    def wait_battle(self, wait_time: time) -> bool | None:
        """
        在房间等待,(要求保证在房间里面) 队长开启战斗
        如果队长跑路了，或者的等待了很久还没开始
        :return: 如果成功进入战斗（反正就是不在房间 ）返回 True
                 如果失败了，（退出房间）返回 False
                 如果接受邀请过慢而回到契灵主界面，返回 None，继续等待下一轮邀请
        """
        wait_second = wait_time.second + wait_time.minute * 60
        self.timer_wait = Timer(wait_second)
        self.timer_wait.start()
        logger.info(f'Wait battle {wait_second} seconds')
        success = True
        while 1:
            if self._bondling_peer_finished():
                return False
            self.screenshot()

            if self.appear(self.I_EXIT):
                success = True
                logger.info("契灵：已经在战斗场景中")
                break

            # 队员接受邀请过慢时，队长可能已经开始战斗。游戏会短暂显示
            # 房间后把队员退回契灵主界面；该状态应继续等待下一轮邀请，
            # 不能按房间销毁结束整个队员任务。
            if not self.is_in_room(False) and (
                    self.appear(self.I_CHECK_BONDLING_FAIRYLAND)
                    or self.appear(self.I_BALL_AREA)
                    or self.appear(self.I_BALL_HELP)):
                self.screenshot()
                if not self.is_in_room(False) and (
                        self.appear(self.I_CHECK_BONDLING_FAIRYLAND)
                        or self.appear(self.I_BALL_AREA)
                        or self.appear(self.I_BALL_HELP)):
                    logger.warning('Late invitation: returned to bondling fairyland, wait for next invite')
                    success = None
                    break

            # 只有稳定回到庭院或探索页，才按房间确实已经销毁处理。
            if self.appear(self.I_CHECK_MAIN) or self.appear(self.I_CHECK_EXPLORATION):
                self.screenshot()
                if self.appear(self.I_CHECK_MAIN) or self.appear(self.I_CHECK_EXPLORATION):
                    logger.warning('Room destroyed')
                    success = False
                    break

            if self.timer_wait.reached():
                logger.warning('Wait battle time out')
                success = False
                break

        # 调出循环只有这些可能性：
        # 1. 进入战斗（ui是战斗）
        # 2. 队长跑路（自己还是在房间里面）
        # 3. 等待时间到没有开始（还是在房间里面）
        # 4. 房间的时间到了被迫提出房间（这个时候来到了探索界面）
        # 5. 接受邀请过慢，回到契灵主界面等待下一轮邀请
        if success is False:
            logger.info('Leave room')
            self.exit_room()

        return success

    def in_catch_ui(self, screenshot=False) -> bool:
        """
        判断是否在结契的总界面
        :return:
        """
        if screenshot:
            self.screenshot()
        return self.appear(self.I_BALL_FIRE)

    def in_search_ui(self, screenshot=False) -> bool:
        """
        判断是否在探查的总界面
        :return:
        """
        if screenshot:
            self.screenshot()
        return self.appear(self.I_BF_STORE)

    def click_search(self) -> bool:
        """
        点击探查
        :return: 如果五个球满了 就返回False。如果进入战斗不出现点击按钮那就是返回True
        """
        count = 0
        while 1:
            self.screenshot()
            if count >= 3:
                return False
            if not self.appear(self.I_BF_SEARSH):
                return True
            if self.appear_then_click(self.I_UI_CONFIRM, interval=1):
                continue
            if self.appear_then_click(self.I_UI_CONFIRM_SAMLL, interval=1):
                continue
            if self.appear_then_click(self.I_BF_SEARSH, interval=2):
                count += 1
                continue
        return False

    @cached_property
    def general_battle_config(self):
        gbc = GeneralBattleConfig()
        gbc.lock_team_enable = True
        gbc.preset_enable = False
        gbc.green_enable = False
        gbc.random_click_swipt_enable = False
        return gbc

    def switch_soul(self):
        def do_switch_soul(ts: str, g: str | int, te: str | int):
            if ts is None:
                raise ValueError(f'Invalid switch soul config on {bondling_config.bondling_stone_class.value}')
            if ts == 'int':
                self.run_switch_soul((g, te))
            if ts == 'str':
                self.run_switch_soul_by_name(g, te)

        cong = self.config.bondling_fairyland
        if not cong.bondling_switch_soul.enable:
            return
        bondling_config = cong.bondling_config
        bondling_switch_soul = cong.bondling_switch_soul
        self.goto_page(page_shikigami_records)
        # 单刷探查配置
        if bondling_config.bondling_mode == BondlingMode.MODE1:
            type_str, (group, team) = bondling_switch_soul.get_switch_by_name('search_switch')
            do_switch_soul(type_str, group, team)
            return
        # 刷契灵配置
        type_str, (group, team) = bondling_switch_soul.get_switch_by_enum(bondling_config.bondling_stone_class)
        do_switch_soul(type_str, group, team)
        # 启用了刷契灵时开启探查且是单人模式
        if bondling_config.bondling_search_enable and bondling_config.user_status == UserStatus.ALONE:
            type_str, (group, team) = bondling_switch_soul.get_switch_by_name('search_switch')
            do_switch_soul(type_str, group, team)


if __name__ == '__main__':
    from module.config.config import Config
    from module.device.device import Device

    config = Config('SWITCH')
    device = Device(config)
    t = ScriptTask(config, device)
    t.run()
    # image = task.screenshot()

    # con = config.bondling_fairyland
    # task.lock_team()
    # t.switch_ball()
    # t.run_stone(True,BondlingClass.TOMB_GUARD)
    # task.run_invite(config=config.bondling_fairyland.invite_config, is_over=False, is_first=True)
