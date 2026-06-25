# -*- coding: utf-8 -*-
"""few-shot 范例池：两级标签（频道→爽点）+ 可回退检索 + 注入。

对应《Agent系统设计 §1③/§8 阶段1》与「分区现在搭、内容慢慢累计」的纪律：
- 消费按【频道】聚合（男频/女频），genre 暂不参与检索（只做数据标签）。
- 检索三级回退：L1 同频道且爽点重叠 → L2 同频道 → L3 任意 active。
  这样从第一条样本起就往正确的桶累计，桶空了自动回退，不必等填满才能用。
- MVP 不上向量检索，标签匹配 + 简单排序即可。
"""
import json
import datetime
from typing import List, Dict, Optional, Tuple

DEFAULT_POOL = "fewshot/pool.json"


def load_pool(path: str = DEFAULT_POOL) -> List[Dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("examples", [])


def _channel_of(channel_full: Optional[str]) -> str:
    """'男频-赘婿' → '男频'。"""
    return (channel_full or "").split("-")[0]


def _recency_bonus(collected_at: Optional[str], now: Optional[datetime.date]) -> float:
    """新鲜度加权（时间衰减：越近权重越高，最多 +1）。"""
    if not collected_at:
        return 0.0
    try:
        d = datetime.date.fromisoformat(collected_at)
    except ValueError:
        return 0.0
    now = now or datetime.date.today()
    weeks = max(0, (now - d).days) / 7.0
    return max(0.0, 1.0 - weeks * 0.05)        # 约 20 周衰减到 0


def _score(ex: Dict, want_sp: set, now) -> float:
    overlap = len(set(ex.get("shuang_points", [])) & want_sp)
    wr = ex.get("win_rate")
    quality = (wr * 5.0) if wr is not None else (ex.get("judge_total", 0) or 0) * 0.5
    return overlap * 10.0 + quality + _recency_bonus(ex.get("collected_at"), now)


def retrieve(pool: List[Dict], channel_full: Optional[str],
             shuang_points: Optional[List[str]], k: int = 2,
             now: Optional[datetime.date] = None) -> Tuple[List[Dict], int]:
    """返回 (命中的范例[:k], 回退层级 1/2/3)。无 active 范例则返回 ([],0)。"""
    chan = _channel_of(channel_full)
    want = set(shuang_points or [])
    active = [e for e in pool if e.get("status", "active") == "active"]
    if not active:
        return [], 0

    l1 = [e for e in active if e.get("channel") == chan and (set(e.get("shuang_points", [])) & want)]
    l2 = [e for e in active if e.get("channel") == chan]
    if l1:
        chosen, level = l1, 1
    elif l2:
        chosen, level = l2, 2
    else:
        chosen, level = active, 3
    chosen = sorted(chosen, key=lambda e: _score(e, want, now), reverse=True)
    return chosen[:k], level


def format_block(examples: List[Dict]) -> str:
    """把范例拼成可注入 user prompt 的文本块（带长度/禁抄约束）。"""
    if not examples:
        return ""
    lines = ["【参考范例（只学口播手感、节奏、钩子设计；禁止照抄剧情；长度控制在300字内）】"]
    for i, e in enumerate(examples, 1):
        tag = f"{e.get('channel','')}·{'/'.join(e.get('shuang_points', []))}"
        lines.append(f"范例{i}（{tag}）：{e['text']}")
    return "\n".join(lines)
