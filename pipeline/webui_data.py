# -*- coding: utf-8 -*-
"""管理界面的数据准备（跑一次）：
  ① 合并爆款数据 → webui/data/hot_samples.json（原文+结构化+骨架+judge分）
  ② 把现有 营销文案_*.md 灌进事实表 materials（供"小说营销文案"模块展示+人评）

用法：python -m pipeline.webui_data
"""
import os
import re
import csv
import json
import glob
import hashlib

from . import store

HOT_OUT = "webui/data/hot_samples.json"

# 已知 judge 分（取自《对比_盲跑vs应用_四本》应用版；其余书的文案暂无分=待打分）
_KNOWN_JUDGE = {
    "太荒吞天诀": {"scores": [8, 7, 7, 9], "total": 7.75},
    "都市最狂医仙": {"scores": [9, 6, 5, 9], "total": 7.25},
    "我的岳父是崇祯": {"scores": [9, 6, 5, 9], "total": 7.25},
    "全师门就我一个废柴": {"scores": [9, 6, 6, 9], "total": 7.5},
}


def build_hot():
    items = {}
    for fn in ("爆款拆解_前10条_校对版.json", "爆款拆解_11-61条.json"):
        for v in json.load(open(fn, encoding="utf-8")).get("items", []):
            items[int(v["copy_id"])] = v
    # 原文
    import openpyxl
    ws = openpyxl.load_workbook("起量素材.xlsx", data_only=True)["小说素材知识库"]
    texts = [str(r[0]).strip() for r in ws.iter_rows(min_row=2, values_only=True) if r[0]]
    # judge 分（解析 judge打分_61条爆款.md 的表格）
    scores = {}
    for ln in open("judge打分_61条爆款.md", encoding="utf-8"):
        m = re.match(r"\|\s*(\d+)\s*\|.*?\|.*?\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*\*\*([\d.]+)\*\*", ln)
        if m:
            i = int(m.group(1))
            scores[i] = {"dims": [int(m.group(k)) for k in (2, 3, 4, 5)], "total": float(m.group(6))}
    out = []
    for i, t in enumerate(texts, 1):
        v = items.get(i, {})
        ig = v.get("info_gap", {}) or {}
        out.append({
            "id": i, "channel_genre": v.get("channel_genre"), "hook_type": v.get("hook_type"),
            "text": t, "hook_sentence": v.get("hook_sentence"),
            "hook_skeleton": v.get("hook_skeleton"),
            "shuang_points": v.get("shuang_points", []),
            "info_gap": ig.get("concealed"), "breakpoint": v.get("breakpoint"),
            "judge": scores.get(i),
        })
    os.makedirs(os.path.dirname(HOT_OUT), exist_ok=True)
    json.dump(out, open(HOT_OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return len(out)


def _book_link(book_id):
    for f in glob.glob("*.txt"):
        stem = os.path.splitext(f)[0]
        if book_id in stem or stem.split("_")[-1] == book_id:
            return f
    return None


SEED_MARK = "（导入自历史文案）"


def _extract_copy(md_text):
    """只抽 '## 主文案' 段里的口播正文（跳过素材包表格/骨架依据/自检/落库json）。"""
    lines = md_text.splitlines()
    start = None
    for i, l in enumerate(lines):
        if l.lstrip().startswith("#") and "主文案" in l:
            start = i + 1
            break
    if start is None:
        return None
    body, started = [], False
    for l in lines[start:]:
        s = l.strip()
        if not started:                                   # 跳过正文前的说明引用/空行
            if not s or s.startswith((">", "#", "`", "-", "|")):
                continue
            started = True
            body.append(s)
        else:                                             # 正文是一段连续行，遇空行/标记即止
            if not s or s.startswith((">", "#", "`", "-", "|")):
                break
            body.append(s)
    return "\n".join(body).strip() or None


def seed_copies(conn):
    conn.execute("DELETE FROM materials WHERE gen_time=?", (SEED_MARK,))   # 先清旧种子，防脏数据残留
    n = 0
    for path in sorted(glob.glob("营销文案_*.md")):
        stem = os.path.splitext(os.path.basename(path))[0]      # 营销文案_书名_片段
        parts = stem.split("_")
        book = parts[1] if len(parts) > 1 else stem
        seg = parts[2] if len(parts) > 2 else ""
        copy = _extract_copy(open(path, encoding="utf-8").read())
        if not copy:
            continue
        mid = f"{book}-{hashlib.md5(copy.encode()).hexdigest()[:8]}"
        j = _KNOWN_JUDGE.get(book)
        sc = j["scores"] if j else [None] * 4
        total = j["total"] if j else None
        verdict = ("pass" if total and total >= 7 else "fail") if total else None
        conn.execute("""INSERT OR REPLACE INTO materials
            (material_id, book_id, channel, event_type, judge_total, judge_hook, judge_infogap,
             judge_breakpoint, judge_colloquial, verdict, status, copy_text, gen_time)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (mid, book, "", seg, total, sc[0], sc[1], sc[2], sc[3], verdict,
             "pass" if verdict == "pass" else "—", copy, SEED_MARK))
        n += 1
    conn.commit()
    return n


def main():
    nh = build_hot()
    conn = store.connect()
    nc = seed_copies(conn)
    print(f"✅ 爆款样本 {nh} 条 → {HOT_OUT}")
    print(f"✅ 营销文案 {nc} 条 → {store.DEFAULT_DB}（materials）")


if __name__ == "__main__":
    main()
