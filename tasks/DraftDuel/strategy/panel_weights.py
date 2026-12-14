"""Resolve a read-only detail Frame to the exported simulation template."""
from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path
from random import choice

import cv2
import numpy as np

from tasks.DraftDuel.strategy.lineup import normalize_name

ROOT = Path(__file__).resolve().parents[1]
DETAIL_FRAMES = ('LEFT', 'MEDIUM', 'RIGHT')


@lru_cache(maxsize=1)
def model():
    path = ROOT / 'panel_model.json'
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding='utf-8'))
    return data, {row['key']: row for row in data['templates']}


@lru_cache(maxsize=1)
def name_soul_index():
    index = defaultdict(list)
    data = model()
    if data:
        for row in data[1].values():
            name = normalize_name(row['name']) or row['name']
            index[name, row['soul']].append(row)
    return index


@lru_cache(maxsize=1)
def soul_templates():
    masks = {}
    for size in (52, 56, 60):
        y, x = np.ogrid[:size, :size]
        masks[size] = ((x - size / 2) ** 2 + (y - size / 2) ** 2 < (size * .38) ** 2).astype('uint8')
    templates = {}
    for path in sorted((ROOT / 'souls').glob('*.webp')):
        image = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            continue
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        templates[path.stem] = [(cv2.resize(rgb, (size, size)), mask) for size, mask in masks.items()]
    return templates


def recognize_soul(crop):
    scores = []
    for name, variants in soul_templates().items():
        values = [cv2.minMaxLoc(cv2.matchTemplate(crop, icon, cv2.TM_CCORR_NORMED, mask=mask))[1]
                  for icon, mask in variants if all(a >= b for a, b in zip(crop.shape[:2], icon.shape[:2]))]
        if values:
            scores.append((max(values), name))
    scores.sort(reverse=True)
    if not scores:
        return None, None, None
    best, name = scores[0]
    margin = best - (scores[1][0] if len(scores) > 1 else 0.)
    return (name if best >= .94 and margin >= .03 else None), best, margin


def _resolve_template(matches, sampled_templates=None):
    keys = tuple(row['key'] for row in matches)
    template_key = None
    if len(keys) == 1:
        template_key = keys[0]
    elif keys:
        if sampled_templates is None:
            template_key = choice(keys)
        else:
            if keys not in sampled_templates:
                sampled_templates[keys] = choice(keys)
            template_key = sampled_templates[keys]
    return template_key


def read_panel(result, sampled_templates=None):
    if not result or len(result) != 10:
        return None
    panel = tuple(result[:8])
    raw_name = result[8]
    name = normalize_name(raw_name)
    soul, similarity, margin = recognize_soul(result[9])
    matches = name_soul_index().get((name, soul), ())
    match_method = 'name_soul'
    for index, value in enumerate(panel):
        if len(matches) <= 1:
            break
        narrowed = [row for row in matches if row['panel'][index] == value]
        # An unreadable or misread field must not discard otherwise valid candidates.
        if narrowed and len(narrowed) < len(matches):
            matches = narrowed
            match_method = 'panel'
    template_key = _resolve_template(matches, sampled_templates)
    return dict(name=name, raw_name=raw_name, panel=panel, soul=soul,
                soul_similarity=similarity, soul_margin=margin,
                template_key=template_key,
                template_match=match_method if template_key else None)


def read_panel_lazy(task, frame, sampled_templates=None):
    """按「先名字+御魂、后逐行数值」顺序读取面板，候选唯一后立即停止 OCR。

    返回结构与 read_panel 一致，另附 `ocr_count` 表示本次实际读取的数值行数；
    未读取的行在 `panel` 中记为 0（未知），不冒充真实数值。
    """
    if frame is None:
        return None
    image = getattr(getattr(task, 'device', None), 'image', None)
    if not isinstance(image, np.ndarray):
        return None
    if not task.appear(frame):
        return None
    try:
        ranges = frame.matched_ranges
        frame.optional_ocr_ranges = tuple(range(8))
        _, targets = frame.range_targets(image.shape, allow_missing_image=True)
    except (TypeError, ValueError, AttributeError):
        return None
    if len(ranges) < 10 or len(targets) < 10:
        return None
    raw_name = targets[8].ocr(image)
    name = normalize_name(raw_name)
    x, y, w, h = (int(round(value)) for value in ranges[9])
    if w <= 0 or h <= 0:
        return None
    soul, similarity, margin = recognize_soul(image[y:y + h, x:x + w].copy())
    matches = list(name_soul_index().get((name, soul), ()))
    match_method = 'name_soul'
    panel = [0] * 8
    ocr_count = 0
    for index in range(8):
        if len(matches) <= 1:
            break
        value = targets[index].ocr(image)
        ocr_count += 1
        panel[index] = value if isinstance(value, int) else 0
        narrowed = [row for row in matches if row['panel'][index] == value]
        if narrowed and len(narrowed) < len(matches):
            matches = narrowed
            match_method = 'panel'
    template_key = _resolve_template(matches, sampled_templates)
    return dict(name=name, raw_name=raw_name, panel=tuple(panel), soul=soul,
                soul_similarity=similarity, soul_margin=margin,
                template_key=template_key,
                template_match=match_method if template_key else None,
                ocr_count=ocr_count)


def template_for(name, key):
    data = model()
    row = data[1].get(key) if data and isinstance(key, str) else None
    return row if row and (normalize_name(row['name']) or row['name']) == name else None
