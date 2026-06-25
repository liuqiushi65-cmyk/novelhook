# -*- coding: utf-8 -*-
"""小说章节解析与滑窗。

章节标记兼容两种：【第N章 标题】 与 裸 第N章。
滑窗参数对应《工具二》：默认 5 章/窗、相邻重叠 1 章（防事件跨窗被切断）。
"""
import re
from typing import List, Dict, Tuple

WIN_SIZE = 5
WIN_OVERLAP = 1


def parse_chapters(text: str) -> List[Dict]:
    """切成章节列表 [{'n': 章号, 'title': 标题, 'text': 含标记的整章文本}]。"""
    marks = list(re.finditer(r"【第([0-9]+)章\s*([^】]*)】", text))
    has_title = bool(marks)
    if not marks:
        marks = list(re.finditer(r"第([0-9]+)章", text))
    chapters = []
    for i, m in enumerate(marks):
        start = m.start()
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        chapters.append({
            "n": int(m.group(1)),
            "title": (m.group(2).strip() if has_title else ""),
            "text": text[start:end],
        })
    return chapters


def make_windows(chapters: List[Dict],
                 win_size: int = WIN_SIZE,
                 overlap: int = WIN_OVERLAP) -> List[Tuple[int, int, str]]:
    """返回 [(起始章号, 结束章号, 窗口文本)]。"""
    windows = []
    step = max(1, win_size - overlap)
    i = 0
    n = len(chapters)
    while i < n:
        grp = chapters[i:i + win_size]
        if not grp:
            break
        windows.append((grp[0]["n"], grp[-1]["n"], "".join(c["text"] for c in grp)))
        if i + win_size >= n:
            break
        i += step
    return windows
