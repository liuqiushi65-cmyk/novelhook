# -*- coding: utf-8 -*-
"""人评闸门（表格形态，盲判优先）。

两段式：
  export —— 导出待评 CSV（**不含 judge 分**，实现盲判）；专家用 Excel 填判断。
  import —— 导回，揭晓 judge 分、算「人 vs judge 一致率」、写回事实表、把标"好"的升进 few-shot 池。

判断信号 = 人和 judge 的分歧（误杀=judge毙了人觉得行；漏放=judge放了人觉得不行）——这才是校准 judge 的训练信号。

封闭枚举 fail_reason_tag（对齐 judge 五维 + 失败模式，便于聚合成 rubric 反例）：
  钩子弱-开头交代背景 / 钩子弱-第一句不勾人 / 信息差-后段说破 / 信息差-无缺口 /
  断点-太早 / 断点-太晚 / 口语-书面腔 / 口语-文艺腔 / 事实-捏造 / 不聚焦-多点堆砌 / 其他

CLI（项目根目录）：
  python -m pipeline.review export --out review/queue.csv        # 导出待评（默认未评过的）
  python -m pipeline.review export --out review/borderline.csv --band 6.5 7.5   # 只导临界带（放量期）
  python -m pipeline.review import review/queue.csv              # 填完导回
"""
import os
import csv
import json
import argparse
import datetime
from typing import Optional, List, Tuple

from . import store, fewshot

# 专家要填的列（导出时留空）；context 列在前，judge 分**故意不导出**以实现盲判
CONTEXT_COLS = ["material_id", "book_id", "channel", "event_type", "copy_text"]
HUMAN_COLS = ["human_verdict", "fail_reason_tag", "to_fewshot", "note", "reviewer"]
FAIL_TAGS = ["钩子弱-开头交代背景", "钩子弱-第一句不勾人", "信息差-后段说破", "信息差-无缺口",
             "断点-太早", "断点-太晚", "口语-书面腔", "口语-文艺腔", "事实-捏造",
             "不聚焦-多点堆砌", "其他"]
_YES = {"y", "Y", "是", "yes", "1", "true"}


def export_queue(conn, out_path: str, band: Optional[Tuple[float, float]] = None,
                 only_status: Optional[str] = None, include_reviewed: bool = False) -> int:
    q = f"SELECT {','.join(CONTEXT_COLS)} FROM materials WHERE 1=1"
    args: List = []
    if not include_reviewed:
        q += " AND (human_verdict IS NULL OR human_verdict='')"
    if only_status:
        q += " AND status=?"; args.append(only_status)
    if band:
        q += " AND judge_total>=? AND judge_total<=?"; args += [band[0], band[1]]
    q += " ORDER BY judge_total"
    rows = [[r[c] for c in CONTEXT_COLS] for r in conn.execute(q, args).fetchall()]
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    if out_path.endswith(".xlsx"):
        _write_xlsx(out_path, rows)
    else:
        with open(out_path, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig 防 Excel 乱码
            w = csv.writer(f)
            w.writerow(CONTEXT_COLS + HUMAN_COLS)
            for r in rows:
                w.writerow(r + [""] * len(HUMAN_COLS))
    return len(rows)


def _write_xlsx(out_path: str, rows: List[List]) -> None:
    """带数据有效性下拉的待评表：可投(pass/fail)、不过原因(枚举)、进范本(Y/N)。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = "待评"
    headers = CONTEXT_COLS + HUMAN_COLS
    ws.append(headers)
    for r in rows:
        ws.append(list(r) + [""] * len(HUMAN_COLS))
    n = len(rows)

    # 隐藏选项页，放枚举值供下拉引用（避免 255 字符公式上限）
    opts = wb.create_sheet("opts")
    opts["A1"] = "verdict"; opts["A2"], opts["A3"] = "pass", "fail"
    opts["C1"] = "yn"; opts["C2"], opts["C3"] = "Y", "N"
    opts["B1"] = "fail_tag"
    for i, tag in enumerate(FAIL_TAGS, start=2):
        opts[f"B{i}"] = tag
    opts.sheet_state = "hidden"

    # 列字母：F=human_verdict, G=fail_reason_tag, H=to_fewshot
    last = n + 1
    dvs = [("F", "opts!$A$2:$A$3"), ("G", f"opts!$B$2:$B${len(FAIL_TAGS)+1}"), ("H", "opts!$C$2:$C$3")]
    for col, ref in dvs:
        dv = DataValidation(type="list", formula1=ref, allow_blank=True)
        dv.error = "请从下拉里选"; dv.errorTitle = "取值无效"
        ws.add_data_validation(dv)
        dv.add(f"{col}2:{col}{max(last, 2)}")

    # 表头样式 + 列宽 + 文案列换行
    hdr_fill = PatternFill("solid", fgColor="F1EFE8")
    for c in ws[1]:
        c.font = Font(bold=True); c.fill = hdr_fill; c.alignment = Alignment(wrap_text=True, vertical="center")
    widths = {"A": 20, "B": 16, "C": 14, "D": 10, "E": 60, "F": 9, "G": 18, "H": 9, "I": 24, "J": 8}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=2, min_col=5, max_col=5):  # copy_text 列换行
        row[0].alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    wb.save(out_path)


def _read_rows(path: str) -> List[dict]:
    if path.endswith(".xlsx"):
        from openpyxl import load_workbook
        wb = load_workbook(path, data_only=True)
        ws = wb["待评"] if "待评" in wb.sheetnames else wb.active
        data = list(ws.iter_rows(values_only=True))
        headers = [str(h) for h in data[0]]
        return [dict(zip(headers, r)) for r in data[1:]]
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def import_reviews(conn, in_path: str, pool_path: str = fewshot.DEFAULT_POOL) -> dict:
    store.ensure_review_columns(conn)
    today = datetime.date.today().isoformat()
    s = {"reviewed": 0, "agree": 0, "误杀": [], "漏放": [], "promoted": [], "bad_tags": []}
    for row in _read_rows(in_path):
            mv = (str(row.get("human_verdict") or "")).strip()
            mid = (str(row.get("material_id") or "")).strip()
            if not mv or not mid:
                continue
            tag = (str(row.get("fail_reason_tag") or "")).strip() or None
            if tag and tag not in FAIL_TAGS:
                s["bad_tags"].append((mid, tag))
            jr = conn.execute("SELECT verdict FROM materials WHERE material_id=?", (mid,)).fetchone()
            if not jr:
                continue
            jv = jr["verdict"]
            if mv == jv:
                agree = "agree"; s["agree"] += 1
            elif jv == "fail" and mv == "pass":
                agree = "误杀"; s["误杀"].append(mid)
            elif jv == "pass" and mv == "fail":
                agree = "漏放"; s["漏放"].append(mid)
            else:
                agree = "other"
            to_fs = (str(row.get("to_fewshot") or "")).strip()
            note = (str(row.get("note") or "")).strip() or None
            reviewer = (str(row.get("reviewer") or "")).strip() or None
            conn.execute("""UPDATE materials SET human_verdict=?, human_reason_tag=?, human_note=?,
                            reviewer=?, review_date=?, human_to_fewshot=?, judge_agree=? WHERE material_id=?""",
                         (mv, tag, note, reviewer, today, to_fs or None, agree, mid))
            s["reviewed"] += 1
            if to_fs in _YES and mv == "pass":
                if _promote(conn, mid, pool_path):
                    s["promoted"].append(mid)
    conn.commit()
    return s


def _promote(conn, material_id: str, pool_path: str) -> bool:
    """把人评通过且标 to_fewshot 的生成文案升进 few-shot 池（source=自有-人评通过）。"""
    m = conn.execute("SELECT * FROM materials WHERE material_id=?", (material_id,)).fetchone()
    if not m:
        return False
    chan_full = m["channel"] or ""
    chan = chan_full.split("-")[0]
    genre = chan_full.split("-", 1)[1] if "-" in chan_full else ""
    try:
        with open(pool_path, encoding="utf-8") as f:
            pool = json.load(f)
    except FileNotFoundError:
        pool = {"examples": []}
    fid = f"fs_{material_id}"
    if any(e.get("id") == fid for e in pool["examples"]):
        return False                                   # 幂等去重
    pool["examples"].append({
        "id": fid, "channel": chan, "genre": genre,
        "shuang_points": json.loads(m["shuang_points"] or "[]"),
        "hook_type": None, "text": m["copy_text"],
        "source": "自有-人评通过", "judge_total": m["judge_total"], "win_rate": None,
        "collected_at": datetime.date.today().isoformat(), "status": "active",
    })
    with open(pool_path, "w", encoding="utf-8") as f:
        json.dump(pool, f, ensure_ascii=False, indent=2)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["export", "import"])
    ap.add_argument("csv", nargs="?", help="import 时的 CSV 路径")
    ap.add_argument("--db", default=store.DEFAULT_DB)
    ap.add_argument("--out", default="review/queue.xlsx", help="export 输出路径（.xlsx 带下拉 / .csv 轻量）")
    ap.add_argument("--band", nargs=2, type=float, metavar=("LO", "HI"), help="只导该 judge 分区间")
    ap.add_argument("--status", default=None, help="只导某 status（如 pass）")
    ap.add_argument("--pool", default=fewshot.DEFAULT_POOL)
    args = ap.parse_args()

    conn = store.connect(args.db)
    if args.cmd == "export":
        n = export_queue(conn, args.out, band=tuple(args.band) if args.band else None,
                         only_status=args.status)
        kind = "xlsx 带下拉" if args.out.endswith(".xlsx") else "csv"
        print(f"✅ 导出待评 {n} 条 → {args.out}（{kind}，不含 judge 分=盲判）")
        print(f"   填列：{HUMAN_COLS}；fail_reason_tag 取值见 review/标签说明.md")
    else:
        if not args.csv:
            ap.error("import 需要给 CSV 路径")
        s = import_reviews(conn, args.csv, args.pool)
        rate = round(s["agree"] / s["reviewed"], 3) if s["reviewed"] else None
        print(f"✅ 导回 {s['reviewed']} 条｜人-judge 一致率 {rate}")
        print(f"   误杀(judge严了) {len(s['误杀'])}：{s['误杀']}")
        print(f"   漏放(judge松了) {len(s['漏放'])}：{s['漏放']}")
        print(f"   升入 few-shot 池 {len(s['promoted'])}：{s['promoted']}")
        if s["bad_tags"]:
            print(f"   ⚠️ 非法 fail_reason_tag {len(s['bad_tags'])}（已存原值，建议改成枚举）：{s['bad_tags']}")


if __name__ == "__main__":
    main()
