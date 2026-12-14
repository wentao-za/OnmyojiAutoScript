# This Python file uses the following encoding: utf-8
"""战斗预设面板的定位工具（组标签列 + 队伍列表）。

战斗准备页的「预设」弹窗：左侧是组标签列，右侧是队伍列表，列表每行开头带一个
组内序号（圆框内的阿拉伯数字）。原实现只按固定坐标点「第 N 组第 N 队」，队伍数
被一屏 4 行限死，配置里写不了名字。

本模块只负责「定位」与「校验」，把三件事解耦：

* 队伍行用序号做绝对锚点，读不到序号时退回「名字序列 + 行距」推算，再退回固定
  坐标（`C_PRESET_TEAM_n`，仅 1..4 且确认在顶屏时可用）；
* 组标签列没有序号，按名称匹配后滑动查找；
* 点击后用行外框的紫色描边确认选中态——注意列表里的交叉双刀徽记表示「已装备
  生效」，点选新队伍时不会跟着移动，不能当选中判据。

开面板、点「出战」仍留在 `GeneralBattle.switch_preset_team` 里，本模块不碰。
面板几何（行距、徽章列与名字列的 x 分界、滚动条位置）都是 1280x720 下的初值，
实机微调时只改本文件顶部的常量。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

import numpy as np

from module.base.timer import Timer
from module.base.utils import color_similar, get_color
from module.logger import logger

FULLWIDTH_DIGITS = str.maketrans('０１２３４５６７８９', '0123456789')
CIRCLED_DIGITS = '①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳'


@dataclass
class PresetRow:
    """预设列表中的一行。`index` 为 None 表示该行序号没读出来。"""

    index: int | None
    name: str
    y: int
    x: int

    def __str__(self) -> str:
        return f'{self.index if self.index is not None else "?"}:{self.name}@{self.y}'


class PresetOcrMixin:
    """给 GeneralBattle 用的预设面板定位能力。"""

    # ---- 面板几何（1280x720 初值，实机用 annotator 微调） ----
    # 行距：现有 C_PRESET_TEAM_1..4 的 y 差为 120
    PRESET_ROW_PITCH = 120
    # 徽章列与名字列的 x 分界：徽章圆框在 195..238，名字从 243 起
    PRESET_BADGE_SPLIT_X = 240
    # 行文字中心到行外框顶部的距离
    PRESET_ROW_TEXT_OFFSET = 22
    # 文字框高度低于该值视为已被可视区裁掉（半露行），丢弃。
    # 不用「距边界多少像素」判定：贴顶的完整行是有效目标，不能误杀。
    PRESET_MIN_TEXT_HEIGHT = 22
    # 同一行内多个 OCR 结果的 y 聚类容差
    PRESET_ROW_BAND = 40
    # 「包含匹配」允许的长度差（逢魔1 / 逢魔2 这类靠完全相等区分）
    PRESET_NAME_PAD = 2
    # 组标签列点击用色（沿用原 switch_preset_team 的未选中色）
    PRESET_GROUP_UNSELECTED_COLOR = (224.9, 208.3, 187.4)
    # 行外框紫色描边的采样点（相对行左上角）
    PRESET_ACCENT_SAMPLES = (
        (2, 12), (2, 34), (2, 56), (2, 78), (2, 96),
        (70, 2), (150, 2), (230, 2), (310, 2), (390, 2),
        (2, 108), (390, 108),
    )
    PRESET_ACCENT_MIN_HITS = 2
    # 滚动条滑块所在列（初值）
    PRESET_SCROLLBAR_X = (660, 664, 668)

    PRESET_SWIPE_WAIT = 0.6
    # 15 队按单次约 2.7 行算，下滑 6 次 + 回顶 6 次
    PRESET_MAX_TEAM_SWIPES = 12
    PRESET_MAX_GROUP_SWIPES = 8
    # 读屏慢时（单轮 3s 量级）也要留够两轮预算
    PRESET_TOTAL_TIMEOUT = 25
    # 拖动时序：起点轻按 + 多段减速 + 抬手前停顿，让触摸速度在抬手瞬间归零
    PRESET_DRAG_HOLD = (0.08, 0.12)
    PRESET_DRAG_SWIPE_DURATION = 0.55
    PRESET_DRAG_RELEASE_HOLD = 0.3

    # ---------------- 文本归一化与匹配 ----------------

    @classmethod
    def _preset_normalize(cls, text: str) -> str:
        """去掉空白与标点，保留数字与壹贰等区分字。"""
        return re.sub(r'[\s·•,，.。:：_\-—]+', '', str(text or ''))

    @classmethod
    def _preset_parse_index(cls, text: str):
        """把徽章文本解析成序号；不像序号的返回 None。"""
        value = str(text or '').strip()
        if not value:
            return None
        if len(value) == 1 and value in CIRCLED_DIGITS:
            return CIRCLED_DIGITS.index(value) + 1
        cleaned = value.translate(FULLWIDTH_DIGITS)
        if cleaned.isdigit() and len(cleaned) <= 2:
            return int(cleaned)
        digits = ''.join(ch for ch in cleaned if ch.isdigit())
        # 只剩少数杂字时才认为是「数字被圈号/装饰吞掉」
        if digits and len(digits) <= 2 and len(cleaned) - len(digits) <= 1:
            return int(digits)
        return None

    @classmethod
    def _preset_match_name(cls, rows, target: str):
        """三层匹配：完全相等 → 唯一包含 → 放弃。返回 (row, reason)。"""
        expected = cls._preset_normalize(target)
        if not expected:
            return None, 'empty'
        exact = [row for row in rows if cls._preset_normalize(row.name) == expected]
        if len(exact) == 1:
            return exact[0], 'exact'
        if len(exact) > 1:
            logger.warning(f'预设名称「{target}」精确命中 {len(exact)} 行：'
                           f'{[row.name for row in exact]}，放弃切换')
            return None, 'ambiguous'
        relaxed = []
        for row in rows:
            actual = cls._preset_normalize(row.name)
            if not actual:
                continue
            if (expected in actual or actual in expected) \
                    and abs(len(actual) - len(expected)) <= cls.PRESET_NAME_PAD:
                relaxed.append(row)
        if len(relaxed) == 1:
            return relaxed[0], 'relaxed'
        if len(relaxed) > 1:
            logger.warning(f'预设名称「{target}」放宽匹配命中 {len(relaxed)} 行：'
                           f'{[row.name for row in relaxed]}，放弃切换')
            return None, 'ambiguous'
        return None, 'not_found'

    @classmethod
    def _preset_match_index(cls, rows, index: int):
        for row in rows:
            if row.index == index:
                return row
        return None

    @classmethod
    def _preset_target_mode(cls, value):
        """解析配置值：返回 ('index' | 'name' | 'off', 值)。

        空串、0、-1 视为不切换；能解析成正整数就按序号，其余一律当名称。
        """
        text = str(value if value is not None else '').strip()
        if not text or text.lower() in ('0', '-1', 'none', 'off'):
            return 'off', text
        index = cls._preset_parse_index(text)
        if index is not None and index > 0:
            return 'index', index
        return 'name', text

    # ---------------- 队伍列表读取 ----------------

    def _preset_read_team_rows(self) -> list:
        """读一帧队伍列表，按行聚类成 PresetRow。"""
        start = time.perf_counter()
        self.screenshot()
        ocr = self.O_PRESET_TEAM_ROW
        results = ocr.detect_and_ocr(self.device.image, logDisplay=False)
        left, top, _, height = ocr.roi
        bottom = top + height
        clusters = []
        for result in results:
            text = str(result.ocr_text or '').strip()
            if not text:
                continue
            # 名字右侧的消耗标记（×6 / x4）不参与任何判断
            if '×' in text or text.lower().startswith('x'):
                continue
            # 被可视区裁掉一半的文字框高度会明显变小；完整的贴边行必须保留
            box_height = float(result.box[:, 1].max() - result.box[:, 1].min())
            if box_height < self.PRESET_MIN_TEXT_HEIGHT:
                continue
            y = int(round(float(np.mean(result.box[:, 1])))) + top
            x = int(round(float(np.mean(result.box[:, 0])))) + left
            if y < top - self.PRESET_ROW_PITCH or y > bottom + self.PRESET_ROW_PITCH:
                continue
            for cluster in clusters:
                if abs(cluster['y'] - y) <= self.PRESET_ROW_BAND:
                    cluster['items'].append((x, text))
                    break
            else:
                clusters.append({'y': y, 'items': [(x, text)]})

        rows = []
        for cluster in sorted(clusters, key=lambda item: item['y']):
            index = None
            name = ''
            name_x = None
            for x, text in sorted(cluster['items']):
                if x < self.PRESET_BADGE_SPLIT_X:
                    if index is None:
                        index = self._preset_parse_index(text)
                    continue
                if len(text) > len(name):
                    name, name_x = text, x
            if name_x is None:
                # 名字没读到：只剩徽章列结果时，用它自身的位置兜底
                if not cluster['items']:
                    continue
                name_x = cluster['items'][0][0]
                name = name or cluster['items'][0][1]
            rows.append(PresetRow(index=index, name=name, y=cluster['y'], x=name_x))
        self._preset_fill_indices(rows)
        logger.info(f'队伍列表读取耗时 {time.perf_counter() - start:.2f}s，'
                    f'本屏 {len(rows)} 行：{rows}')
        return rows

    def _preset_fill_indices(self, rows) -> None:
        """用最近的已知序号按行距补上漏读的行（头、中、尾都覆盖）。"""
        known = [(i, row.index) for i, row in enumerate(rows) if row.index is not None]
        if not known:
            return
        for i, row in enumerate(rows):
            if row.index is not None:
                continue
            base_i, base_index = min(known, key=lambda item: abs(item[0] - i))
            candidate = base_index + (i - base_i)
            if 1 <= candidate <= 20:
                row.index = candidate

    # ---------------- 通用滑动与查找 ----------------

    def _preset_items_fingerprint(self, items) -> tuple:
        return tuple(str(item) for item in items)

    def _preset_swipe_wait(self) -> None:
        time.sleep(self.PRESET_SWIPE_WAIT)

    def _preset_drag(self, rule) -> None:
        """按 RuleSwipe 的起终点走 press_and_drag。

        不走 base_task.swipe：那条是 insert_swipe 的快节奏，抬手时速度仍在，
        游戏会当作快速甩动继续惯性滚动，落点比拖距远得多。这里改成多段减速
        加抬手前停顿，手指先停住再松开，拖多少就走多少。
        """
        x1, y1, x2, y2 = rule.coord()
        self.device.press_and_drag(
            (x1, y1), (x2, y2),
            hold_duration=self.PRESET_DRAG_HOLD,
            swipe_duration=self.PRESET_DRAG_SWIPE_DURATION,
            name=rule.name,
            release_hold=self.PRESET_DRAG_RELEASE_HOLD,
        )

    def _preset_rewind(self, read, swipe_up, max_swipes: int, deadline=None) -> bool:
        """向上拖到顶：内容指纹连续两次不变即认为到顶。"""
        if self._preset_at_top():
            logger.info('预设列表已在顶部')
            return True
        previous = None
        for _ in range(max_swipes):
            if deadline is not None and deadline.reached():
                logger.warning('预设列表回顶超时，按已到顶处理')
                return True
            self._preset_drag(swipe_up)
            self._preset_swipe_wait()
            if self._preset_at_top():
                return True
            fingerprint = self._preset_items_fingerprint(read())
            if fingerprint and fingerprint == previous:
                return True
            previous = fingerprint
        logger.warning('预设列表回顶已达最大滑动次数，按已到顶处理')
        return True

    def _preset_scroll_find(self, read, swipe_up, swipe_down, matcher, max_swipes: int):
        """当前屏优先 → 回顶 → 逐屏下滑，滑到内容不再变化即到底。"""
        deadline = Timer(self.PRESET_TOTAL_TIMEOUT).start()
        hit = matcher(read())
        if hit is not None:
            return hit
        self._preset_rewind(read, swipe_up, max_swipes, deadline)
        hit = matcher(read())
        if hit is not None:
            return hit
        previous = None
        for _ in range(max_swipes):
            if deadline.reached():
                logger.warning('预设查找超时')
                return None
            fingerprint = self._preset_items_fingerprint(read())
            if fingerprint and fingerprint == previous:
                logger.info('预设列表已到底')
                return None
            previous = fingerprint
            self._preset_drag(swipe_down)
            self._preset_swipe_wait()
            hit = matcher(read())
            if hit is not None:
                return hit
        logger.warning('预设查找已达最大滑动次数')
        return None

    def _preset_at_top(self):
        """用滚动条滑块判断是否在顶。读不到时返回 None，由指纹判据接管。

        滑块颜色与轨道位置属于待实机标定的项：这里只做尽力而为的判断，任何异常
        都退化为「未知」，不阻断主流程。
        """
        try:
            image = self.device.image
        except Exception:
            return None
        if image is None:
            return None
        top = self.O_PRESET_TEAM_ROW.roi[1]
        for x in self.PRESET_SCROLLBAR_X:
            for y in range(top, top + 40):
                color = get_color(image, (x, y, x + 2, y + 2))
                if self._preset_is_accent(color):
                    return (y - top) <= 14
        return None

    # ---------------- 点击与选中校验 ----------------

    @staticmethod
    def _preset_is_accent(color) -> bool:
        """紫色系（选中描边 / 滚动条滑块）。"""
        r, g, b = float(color[0]), float(color[1]), float(color[2])
        return b > 175 and 95 <= r <= 205 and g <= b - 25 and r >= g + 15

    def _preset_click_row(self, row: PresetRow) -> None:
        logger.info(f'点击预设行 {row}')
        self.device.click(row.x, row.y, control_name='PRESET_TEAM_ROW')

    def _preset_row_selected(self, row: PresetRow) -> bool:
        """行外框出现紫色描边即认为选中（双刀徽记是「已装备」，不能当判据）。"""
        self.screenshot()
        image = self.device.image
        if image is None:
            return False
        left = self.O_PRESET_TEAM_ROW.roi[0] + 1
        top = row.y - self.PRESET_ROW_TEXT_OFFSET
        hits = 0
        for dx, dy in self.PRESET_ACCENT_SAMPLES:
            x, y = left + dx, top + dy
            color = get_color(image, (x, y, x + 3, y + 3))
            if self._preset_is_accent(color):
                hits += 1
        logger.info(f'预设行选中校验：紫色采样点命中 {hits}/{len(self.PRESET_ACCENT_SAMPLES)}')
        return hits >= self.PRESET_ACCENT_MIN_HITS

    def _preset_confirm_row(self, row: PresetRow, retry: int = 1) -> bool:
        """点击并校验选中；失败重试一次。"""
        for attempt in range(retry + 1):
            self._preset_click_row(row)
            time.sleep(0.15)
            if self._preset_row_selected(row):
                return True
            logger.warning(f'第 {attempt + 1} 次点击后预设行仍未呈现选中态')
        return False

    # ---------------- 组标签列 ----------------

    def _preset_read_groups(self) -> list:
        """读组标签列，返回 [(name, x, y)]，已按 y 排序并丢弃半露标签。"""
        self.screenshot()
        ocr = self.O_PRESET_GROUP_NAME
        results = ocr.detect_and_ocr(self.device.image, logDisplay=False)
        left, top, _, height = ocr.roi
        bottom = top + height
        groups = []
        for result in results:
            text = str(result.ocr_text or '').strip()
            if not text:
                continue
            y = int(round(float(np.mean(result.box[:, 1])))) + top
            x = int(round(float(np.mean(result.box[:, 0])))) + left
            # 组名可能已被 ROI 裁矮，这里只排除明显落在窗口外的结果，
            # 不用文字框高度判定——组标签字号比队伍名小，误杀风险更高。
            if y < top - self.PRESET_ROW_PITCH or y > bottom + self.PRESET_ROW_PITCH:
                continue
            groups.append((text, x, y))
        return sorted(groups, key=lambda item: item[2])

    def _preset_group_selected(self, y: int) -> bool:
        """组标签背景色不再是「未选中色」即认为选中。"""
        self.screenshot()
        image = self.device.image
        if image is None:
            return False
        x0 = 35
        y0 = y - 25
        color = get_color(image, (x0, y0, x0 + 25, y0 + 50))
        return not color_similar(color, self.PRESET_GROUP_UNSELECTED_COLOR)

    def _preset_select_group_by_name(self, name: str) -> bool:
        logger.info(f'按名称选择预设组：{name}')

        def matcher(groups):
            hit, reason = self._preset_match_name(
                [PresetRow(index=None, name=item[0], y=item[2], x=item[1]) for item in groups],
                name,
            )
            if hit is None:
                return None
            logger.info(f'预设组命中「{hit.name}」，匹配方式 {reason}')
            return (hit.x, hit.y)

        target = self._preset_scroll_find(
            self._preset_read_groups, self.S_PRESET_GROUP_UP, self.S_PRESET_GROUP_DOWN,
            matcher, self.PRESET_MAX_GROUP_SWIPES,
        )
        if target is None:
            logger.warning(f'未找到预设组：{name}')
            return False
        return self._preset_wait_group_selected(target)

    def _preset_wait_group_selected(self, target) -> bool:
        x, y = target
        for _ in range(3):
            self.device.click(x, y, control_name='PRESET_GROUP_NAME')
            time.sleep(0.3)
            if self._preset_group_selected(y):
                logger.info('预设组已切换')
                return True
        logger.warning('点击 3 次后预设组仍未切换')
        return False

    def _preset_select_group_by_index(self, index: int) -> bool:
        """沿用原逻辑：按固定坐标点第 N 个组，直到背景色离开未选中色。"""
        rule = getattr(self, f'C_PRESET_GROUP_{index}', None) or self.C_PRESET_GROUP_1
        color_size = [self.C_PRESET_GROUP_1.roi_back[2], self.C_PRESET_GROUP_1.roi_back[3]]
        timer = Timer(4).start()
        while True:
            if timer.reached():
                logger.warning('切换预设组超时，沿用当前组')
                return False
            self.screenshot()
            color = get_color(
                self.device.image,
                (rule.roi_back[0], rule.roi_back[1],
                 rule.roi_back[0] + color_size[0], rule.roi_back[1] + color_size[1]),
            )
            if color_similar(color, self.PRESET_GROUP_UNSELECTED_COLOR):
                self.click(rule, interval=0.2)
                continue
            return True

    # ---------------- 队伍行选择（对外的收口） ----------------

    def _preset_select_team_by_index(self, index: int) -> bool:
        logger.info(f'按序号选择预设队伍：{index}')

        def matcher(rows):
            return self._preset_match_index(rows, index)

        row = self._preset_scroll_find(
            self._preset_read_team_rows, self.S_PRESET_TEAM_UP, self.S_PRESET_TEAM_DOWN,
            matcher, self.PRESET_MAX_TEAM_SWIPES,
        )
        if row is None:
            # 兜底：徽章读不出且仍在顶屏时，退回固定坐标（仅 1..4 有素材）
            rule = getattr(self, f'C_PRESET_TEAM_{index}', None)
            if rule is not None and self._preset_at_top():
                logger.info(f'预设队伍序号定位失败，退回固定坐标 {rule.name}')
                self.click(rule)
                return True
            logger.warning(f'未找到预设队伍序号：{index}')
            return False
        logger.info(f'预设队伍命中 {row}')
        return self._preset_confirm_row(row)

    def _preset_select_team_by_name(self, name: str) -> bool:
        logger.info(f'按名称选择预设队伍：{name}')

        def matcher(rows):
            hit, reason = self._preset_match_name(rows, name)
            if hit is not None:
                logger.info(f'预设队伍命中「{hit.name}」，匹配方式 {reason}')
            return hit

        row = self._preset_scroll_find(
            self._preset_read_team_rows, self.S_PRESET_TEAM_UP, self.S_PRESET_TEAM_DOWN,
            matcher, self.PRESET_MAX_TEAM_SWIPES,
        )
        if row is None:
            logger.warning(f'未找到预设队伍：{name}')
            return False
        return self._preset_confirm_row(row)

    def _preset_close_panel(self) -> None:
        """放弃切换时把面板关掉，避免残留弹窗挡住「准备」。"""
        for _ in range(2):
            self.screenshot()
            if not self.appear(self.I_PRESET_ENSURE):
                return
            self.click(self.C_RANDOM_LEFT, interval=0.5)
