# -*- coding: utf-8 -*-
"""三步 agent：locate / extract / rewrite，全部经 ModelRouter 路由。

它们是无状态纯函数（router 注入），便于后续被自改进循环 / 批量编排复用。
判分(judge) 与自诊断(critique) 是后续步骤，本文件先不实现。
"""
import re
import json
from typing import List, Dict, Optional

from .router import ModelRouter
from . import prompts, textseg, fewshot, vocab


def _extract_json(s: str) -> dict:
    """从模型输出里抠出第一个 JSON 对象，容错 ```fence/多余文字。"""
    t = (s or "").strip()
    if "```" in t:                                   # 去掉 ```json ... ``` 围栏
        t = re.sub(r"```[a-zA-Z]*", "", t).replace("```", "")
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        raise ValueError("输出中未找到 JSON" + ("（疑似空输出）" if not t else ""))
    js = m.group(0)
    try:
        return json.loads(js)
    except json.JSONDecodeError:
        pass
    js = re.sub(r",\s*([}\]])", r"\1", js)             # 容错1：去尾逗号
    try:
        return json.loads(js)
    except json.JSONDecodeError:
        return json.loads(_repair_inner_quotes(js))   # 容错2：转义字符串内未转义的英文引号；仍失败才抛


def _repair_inner_quotes(s: str) -> str:
    """把 JSON 字符串值里"未转义的英文双引号"自动转义（模型把对白塞进 JSON 的常见崩法）。
    启发式：字符串里的 " 若后面不是结构符(: , } ])，就是内嵌引号，转义之。"""
    out, in_str, i, n = [], False, 0, len(s)
    while i < n:
        c = s[i]
        if not in_str:
            out.append(c)
            if c == '"':
                in_str = True
        else:
            if c == '\\' and i + 1 < n:               # 已转义，原样保留
                out.append(c); out.append(s[i + 1]); i += 2; continue
            if c == '"':
                j = i + 1
                while j < n and s[j] in " \t\r\n":
                    j += 1
                if j >= n or s[j] in ":,}]":           # 真·结束引号
                    out.append(c); in_str = False
                else:                                   # 内嵌引号 → 转义
                    out.append('\\"')
            else:
                out.append(c)
        i += 1
    return "".join(out)


WIN_CHAR_CAP = 14000   # 单窗文本上限，防 5 章过长导致输入超限 / 模型空返回


CRAFT_DIMS = ["钩子强度", "信息差", "断点位置", "口语化"]
PASS_THRESHOLD = 7.0          # 每条文案的过线阈值（《MVP手册 §3.3》：≥7 进人工抽检池）


# ---------- ⓪ Decompose（工具一爆款拆解 / Agent A）----------
def decompose(router: ModelRouter, copy_text: str, copy_id: Optional[str] = None) -> Dict:
    """一条市面爆款推文 → 结构化拆解（钩子/骨架/爽点/信息差/断点…）。枚举从 vocab 实时取。"""
    user = f"请拆解以下推文文案：\n【编号】{copy_id or ''}\n【文案全文】\n{copy_text}"
    out = router.complete("decompose", prompts.decompose_sys(), user)
    d = _extract_json(out.text)
    if copy_id is not None:
        d.setdefault("copy_id", copy_id)
    # "其他"+建议 → 沉淀为词表候选
    if d.get("hook_type") == "其他" and d.get("hook_type_suggestion"):
        vocab.add_candidate("hook_types", d["hook_type_suggestion"], "", source="decompose")
    for s in (d.get("shuang_points") or []):
        if s == "其他":
            vocab.add_candidate("shuang_points", "（拆解建议待补）", "", source="decompose")
    return d


# ---------- ① Locate ----------
def locate(router: ModelRouter, book_id: str, channel: str,
           chapters: List[Dict], min_intensity: int = 3,
           progress=None, should_stop=None, max_windows: Optional[int] = None,
           stats: Optional[Dict] = None) -> List[Dict]:
    """滑窗标注全书，返回 intensity≥min_intensity 的候选事件（已按 location 粗去重）。

    progress(idx,total): 每个窗口前回调，报进度。
    should_stop(): 返回 True 则中途停止（用户取消）。
    max_windows: 只扫前 N 窗（限制大书的成本/时长），None=全扫。
    """
    windows = textseg.make_windows(chapters)
    if max_windows:
        windows = windows[:max_windows]
    total = len(windows)
    raw: List[Dict] = []
    done_n, fail_n, sample_err = 0, 0, ""
    for idx, (a, b, wtext) in enumerate(windows, 1):
        if should_stop and should_stop():
            break
        if progress:
            progress(idx, total)
        done_n += 1
        user = (f"【书名】{book_id}\n【频道-题材】{channel}\n"
                f"【窗口范围】第{a}-{b}章\n【章节文本】\n{wtext[:WIN_CHAR_CAP]}")
        raw_text = ""
        try:
            out = router.complete("locate", prompts.locate_sys(), user,
                                  channel=channel, book=book_id)
            raw_text = out.text
            events = _extract_json(raw_text).get("events", [])
        except Exception as e:                       # noqa: BLE001
            snip = (raw_text or "").strip()[:160].replace("\n", " ")
            print(f"   ⚠️ 窗口 {a}-{b} 跳过：{e}｜模型输出片段: {snip!r}")
            events = []
            fail_n += 1
            if not sample_err:
                sample_err = f"{e}｜输出片段: {snip}"
        for ev in events:
            ev["window"] = f"{a}-{b}"
            # Agent 跑出"其他"且给了命名建议 → 沉淀为词表候选，等编辑审核转正
            if ev.get("event_type") == "其他" and ev.get("type_suggestion"):
                vocab.add_candidate("shuang_points", ev["type_suggestion"], "", source=book_id)
        raw += events

    if stats is not None:
        stats.update(windows=done_n, failed=fail_n, ok=done_n - fail_n, raw_events=len(raw),
                     sample_error=sample_err)
    # 去重：同 location 保留 intensity 更高者；过滤低强度
    dedup: Dict[str, Dict] = {}
    for ev in raw:
        if int(ev.get("intensity", 0) or 0) < min_intensity:
            continue
        key = ev.get("location", "") or ev.get("one_line_summary", "")
        if key not in dedup or ev.get("intensity", 0) > dedup[key].get("intensity", 0):
            dedup[key] = ev
    return sorted(dedup.values(), key=lambda e: e.get("intensity", 0), reverse=True)


# ---------- ② Extract ----------
def extract(router: ModelRouter, book_id: str, channel: str, event: Dict) -> Dict:
    """单个候选事件 → 结构化素材包。"""
    user = "请把以下高能事件加工成素材包：\n" + json.dumps(event, ensure_ascii=False, indent=2)
    out = router.complete("extract", prompts.EXTRACT_SYS, user, channel=channel, book=book_id)
    pack = _extract_json(out.text)
    pack["_source_event"] = {k: event.get(k) for k in
                             ("event_type", "window", "location", "intensity")}
    # 事件类型枚举与爽点枚举对齐（见工具一/二映射），作为 few-shot 检索键
    if event.get("event_type"):
        pack.setdefault("shuang_points", [event["event_type"]])
    return pack


# ---------- ③ Rewrite ----------
def rewrite(router: ModelRouter, channel: str, book_id: str, material: Dict,
            pool: Optional[List[Dict]] = None, k: int = 2) -> str:
    """素材包（或事件）→ 营销文案正文。

    pool 提供时，按【频道+爽点】检索 k 条 few-shot（带回退）注入 prompt；
    爽点取自素材包的 shuang_points（缺省则只按频道回退）。
    """
    parts = []
    if pool:
        examples, level = fewshot.retrieve(pool, channel, material.get("shuang_points"), k=k)
        block = fewshot.format_block(examples)
        if block:
            parts.append(block)
    parts.append("请根据以下素材写一条营销推文文案：\n"
                 + json.dumps(material, ensure_ascii=False, indent=2))
    user = "\n\n".join(parts)
    out = router.complete("rewrite", prompts.REWRITE_SYS, user, channel=channel, book=book_id)
    return out.text


# ---------- ④ Judge ----------
def high_anchors(channel=None, material=None, k: int = 2) -> List[Dict]:
    """从 few-shot 池取同频道+爽点的高分范例，当 judge 的"好长这样"参照。"""
    try:
        pool = fewshot.load_pool()
    except Exception:                                 # noqa: BLE001
        return []
    sp = (material or {}).get("shuang_points")
    ex, _lvl = fewshot.retrieve(pool, channel, sp, k=k)
    # few-shot 池里都是验证过的好文案，直接用作好范例，不按分数筛
    return [{"text": e["text"], "total": None, "dims": None,
             "why": "范本库验证过的好文案", "label": "好"} for e in ex]


def _anchor_block(examples) -> str:
    """把高/低分范例拼成评分参照（先看例子再打分）。"""
    if not examples:
        return ""
    lines = ["【评分参照 · 先看这几条已定分的例子，校准后再给当前文案打分（学手感，不照搬剧情）】"]
    for e in examples:
        dims = e.get("dims")
        ds = ("｜" + " ".join(f"{k}{v}" for k, v in dims.items())) if dims else ""
        tot = f"总分{e['total']}" if e.get("total") is not None else "范本库好文案"
        snip = (e.get("text") or "")[:110].replace("\n", " ")
        lines.append(f"· [{e.get('label','')}] {tot}{ds} ← {e.get('why','')}\n  「{snip}…」")
    return "\n".join(lines) + "\n\n"


def judge(router: ModelRouter, copy_text: str,
          material: Optional[Dict] = None,
          channel: Optional[str] = None, book: Optional[str] = None,
          threshold: float = PASS_THRESHOLD, examples=None) -> Dict:
    """对一条文案打分。总分/最弱维度/verdict 由程序计算，不信任模型算术。

    examples=锚点范例(高分+低分)，给定则注入；不给则自动取 few-shot 池的高分范例。
    返回：{scores, total, weakest_dim, verdict, consistency, reason, fix_hint, raw}
    """
    if examples is None:
        examples = high_anchors(channel, material)
    user = _anchor_block(examples) + "请对以下营销文案打分：\n【文案】\n" + copy_text
    if material:
        user += "\n\n【素材包（用于一致性核对）】\n" + json.dumps(material, ensure_ascii=False, indent=2)
    out = router.complete("judge", prompts.JUDGE_SYS, user, channel=channel, book=book)
    r = _extract_json(out.text)

    scores = {d: int(r.get("scores", {}).get(d, 0) or 0) for d in CRAFT_DIMS}
    total = round(sum(scores.values()) / len(CRAFT_DIMS), 2)
    weakest_dim = min(scores, key=scores.get)
    consistency = (r.get("consistency", {}) or {}).get("verdict", "na")

    if consistency == "fail":
        verdict = "fail"
    else:
        verdict = "pass" if total >= threshold else "fail"

    return {
        "scores": scores,
        "total": total,
        "weakest_dim": weakest_dim,
        "verdict": verdict,
        "consistency": r.get("consistency", {"verdict": "na", "reason": ""}),
        "reason": (r.get("dim_reasons", {}) or {}).get(weakest_dim, ""),
        "fix_hint": r.get("fix_hint", ""),
        "raw": r,
    }


# ---------- ⑤ Critique：定向改写 ----------
def improve(router: ModelRouter, copy_text: str, judge_result: Dict,
            material: Optional[Dict] = None,
            channel: Optional[str] = None, book: Optional[str] = None) -> str:
    """根据 judge 的最弱维度 + fix_hint 定向改写一条文案。"""
    fb = (f"【最弱维度】{judge_result['weakest_dim']}（当前分 "
          f"{judge_result['scores'][judge_result['weakest_dim']]}）\n"
          f"【问题】{judge_result['reason']}\n"
          f"【改进建议】{judge_result['fix_hint']}")
    user = f"【原文案】\n{copy_text}\n\n【审核反馈】\n{fb}"
    if material:
        user += "\n\n【素材包（改写不得偏离）】\n" + json.dumps(material, ensure_ascii=False, indent=2)
    out = router.complete("critique", prompts.CRITIQUE_SYS, user, channel=channel, book=book)
    return out.text


# ---------- 自改进循环：Rewrite ⇄ Judge ----------
def generate_and_refine(router: ModelRouter, channel: str, book: str, material: Dict,
                        max_rounds: int = 2, threshold: float = PASS_THRESHOLD,
                        pool: Optional[List[Dict]] = None, k: int = 2) -> Dict:
    """生成→打分→(低分定向改写→重打分) 循环，最多 max_rounds 轮。

    护栏：① 轮数硬上限 ② 每轮只定向改最弱维度 ③ 全程留最佳（改写非单调，可能越改越差）
    ④ 一致性 fail 立即短路（捏造无法靠改写救）。
    返回：{final_copy, final_judge, status, rounds_used, trace}
      status: pass / rejected_consistency / failed_max_rounds
    """
    trace = []
    fewshot_used = []
    if pool:
        ex, _lvl = fewshot.retrieve(pool, channel, material.get("shuang_points"), k=k)
        fewshot_used = [e["id"] for e in ex]

    copy = rewrite(router, channel, book, material, pool=pool, k=k)
    jr = judge(router, copy, material, channel=channel, book=book, threshold=threshold)
    trace.append({"round": 0, "action": "rewrite", "copy": copy, "judge": jr})

    rounds_used = 0
    while jr["verdict"] != "pass" and rounds_used < max_rounds:
        if jr["consistency"].get("verdict") == "fail":      # 捏造：短路，不浪费改写
            break
        rounds_used += 1
        copy = improve(router, copy, jr, material, channel=channel, book=book)
        jr = judge(router, copy, material, channel=channel, book=book, threshold=threshold)
        trace.append({"round": rounds_used, "action": "improve", "copy": copy, "judge": jr})

    # 全程留最佳：先按是否 pass，再按总分（一致性 fail 视为最差）
    def rank(step):
        j = step["judge"]
        consistent = j["consistency"].get("verdict") != "fail"
        return (consistent, j["verdict"] == "pass", j["total"])
    best = max(trace, key=rank)
    bj = best["judge"]

    if bj["consistency"].get("verdict") == "fail":
        status = "rejected_consistency"
    elif bj["verdict"] == "pass":
        status = "pass"
    else:
        status = "failed_max_rounds"

    return {
        "final_copy": best["copy"],
        "final_judge": bj,
        "status": status,
        "best_round": best["round"],
        "rounds_used": rounds_used,
        "fewshot_used": fewshot_used,
        "trace": trace,
    }
