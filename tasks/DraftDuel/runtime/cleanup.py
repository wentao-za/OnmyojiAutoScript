"""协同对弈：cleanup。"""

import time
from module.exception import TaskEnd
from module.logger import logger
from tasks.GameUi.assets import GameUiAssets
from tasks.GameUi.default_pages import page_main, random_click
from tasks.GameUi.page import page_town
from tasks.GlobalGame.assets import GlobalGameAssets
from tasks.GameUi.draft_duel_navigation import handle_draft_duel_exit


class DraftDuelCleanupMixin:
    def _finish_match_timeout(self):
        self._leave_draft_team('三次匹配超时')

    def _leave_draft_team(self, reason: str, *, success=True):
        """明确选择离队，确认返回町中后完成任务。

        下次运行时间在等待返回之前推进：队员退队后落点是庭院而不是町中，
        I_CHECK_TOWN 等不到，30 秒超时 raise 会跳过其后的 set_next_run，
        使 next_run 停在旧的过去值，调度器每次排空都重新排上本任务。
        """
        logger.info(f'DraftDuel {reason}，离队返回町中')
        self._publish_draft_abort(reason)
        self._finalize_round_stats(completed=False, reason=reason)
        self.set_next_run(task='DraftDuel', finish=success, success=success)
        deadline = time.monotonic() + 30
        last_blank_click = 0.0
        while True:
            self.device.stuck_record_clear()
            self.screenshot()
            # 队员退队落点是庭院，I_CHECK_TOWN 等不到，庭院判据一并认
            if self.appear(GameUiAssets.I_CHECK_TOWN) or page_main.recognizer.evaluate(self):
                break
            if time.monotonic() >= deadline:
                raise TaskEnd(f'协同对弈{reason}，离队返回町中未确认')
            # 番胜结算层只有「点击屏幕继续」，没有按钮可点：handle_draft_duel_exit
            # 对它完全无效，层留到任务结束会压暗庭院，使下一个任务页面识别失败。
            if self.appear(self.I_FIGHT_RESULT):
                if time.monotonic() - last_blank_click >= 1.5:
                    logger.info('DraftDuel 番胜结算层驻留，点击屏幕关闭')
                    self.click(random_click(ltrb=(True, False, True, False)))
                    last_blank_click = time.monotonic()
            else:
                handle_draft_duel_exit(self)
            time.sleep(0.3)
        self._clear_draft_checkpoint()
        self.config.notifier.push(title='协同对弈', content=f'{reason}，已离队返回町中并结束任务。')
        raise TaskEnd(f'协同对弈{reason}，已离队返回町中')

    def _finish_member_wait_timeout(self):
        self._finish_wait_timeout('等待开始过长', '600秒内队长未开始')

    def _finish_invite_wait_timeout(self):
        timeout = self.config.draft_duel.invite_config.wait_time_v.total_seconds()
        self._finish_wait_timeout('等待邀请过久', f'{timeout:g}秒内队友未接受邀请')

    def _finish_wait_timeout(self, message: str, detail: str):
        """队长/队员等待超时统一退出大厅，并按任务完成收尾。"""
        logger.warning(f'DraftDuel {message}：{detail}，返回町中并结束任务')
        # 复用已注册的黄色返回按钮路线；结束后停在町中。
        self.goto_page(page_town)
        self._clear_draft_checkpoint()
        self.set_next_run(task='DraftDuel', finish=True, success=True)
        self.config.notifier.push(
            title='协同对弈', content=f'{message}：{detail}，已返回町中并结束任务。',
        )
        raise TaskEnd(message)
