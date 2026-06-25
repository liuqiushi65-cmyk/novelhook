# -*- coding: utf-8 -*-
"""投放回来一键跑：导入 → 算相关性/胜率/北极星 → few-shot 换血 → 出周报。

把分散的回流动作串成一条命令，对应设计文档 §6 的几条回路：
  信任回路（judge分 vs 完播/搜索 相关性，给放权建议）
  生成层学习（按维度的完播胜率）
  北极星（书级搜索）
  few-shot 换血（投放升/撤/回填）
  人评校准（一致率/误杀/漏放/高频失败标签）

CLI（项目根目录）：
  python -m pipeline.feedback --delivery d.csv --book-search b.csv [--conversion c.csv]
  python -m pipeline.feedback --delivery d.csv --platform douyin --report review/周报.md
"""
import os
import json
import argparse
import datetime
from typing import Optional, Dict, List

from . import store, fewshot, fewshot_sync


def _corr_judge_vs_search(conn, platform=None) -> Dict:
    """judge分 vs 估算搜索贡献（混合归因）的相关性——验证链第二段的近似。"""
    rows = store.material_search_share(conn, platform)
    pairs = [(r["judge_total"], r["est_search"]) for r in rows
             if r["judge_total"] is not None and r["est_search"] is not None]
    xs = [p[0] for p in pairs]; ys = [p[1] for p in pairs]
    return {"n": len(pairs), "metric": "est_search", "pearson": store._pearson(xs, ys)}


def _human_agreement(conn) -> Dict:
    rows = conn.execute(
        "SELECT judge_agree, COUNT(*) c FROM materials WHERE judge_agree IS NOT NULL GROUP BY judge_agree"
    ).fetchall()
    agg = {r["judge_agree"]: r["c"] for r in rows}
    total = sum(agg.values())
    tags = conn.execute("""SELECT human_reason_tag, COUNT(*) c FROM materials
                           WHERE human_reason_tag IS NOT NULL AND human_reason_tag!=''
                           GROUP BY human_reason_tag ORDER BY c DESC LIMIT 5""").fetchall()
    return {"reviewed": total, "agree_rate": round(agg.get("agree", 0) / total, 3) if total else None,
            "误杀": agg.get("误杀", 0), "漏放": agg.get("漏放", 0),
            "top_fail_tags": [(r["human_reason_tag"], r["c"]) for r in tags]}


def _delegation_advice(corr_finish: Dict) -> str:
    p, n = corr_finish.get("pearson"), corr_finish.get("n", 0)
    if p is None or n < 15:
        return "样本不足（<15 或无数据），judge 与完播的相关性还不可信，继续人评全评、积累数据，先别放权。"
    if p >= 0.5:
        return f"judge 与完播相关性较强（{p}），可考虑放权：让 judge 自动毙明显低分，人评只看临界带+离群。"
    if p >= 0.2:
        return f"judge 与完播弱相关（{p}），judge 还没完全对齐市场，维持人评校准，暂不放权。"
    return f"judge 与完播几乎不相关（{p}）——judge 在测错的东西，优先复盘 rubric，别用它自动过滤。"


def run_cycle(conn, delivery_csv: Optional[str] = None, book_search_csv: Optional[str] = None,
              conversion_csv: Optional[str] = None, pool_path: str = fewshot.DEFAULT_POOL,
              platform: Optional[str] = None, min_impr: int = 3000,
              promote_fr: float = 0.40, retire_fr: float = 0.18) -> Dict:
    rep: Dict = {"date": datetime.date.today().isoformat(), "platform": platform, "imported": {}}

    # ① 导入
    for tbl, path in (("delivery", delivery_csv), ("book_search", book_search_csv),
                      ("conversion", conversion_csv)):
        if path:
            rep["imported"][tbl] = store.import_csv(conn, tbl, path)

    # ② 信任信号
    rep["corr_finish"] = store.judge_corr(conn, "finish_rate")
    rep["corr_search"] = _corr_judge_vs_search(conn, platform)
    rep["advice"] = _delegation_advice(rep["corr_finish"])

    # ③ 生成层胜率（完播率）
    rep["winrate_event"] = store.winrate(conn, "event_type", "finish_rate", platform)
    rep["winrate_channel"] = store.winrate(conn, "channel", "finish_rate", platform)

    # ④ 北极星
    rep["book_rank"] = store.book_search_rank(conn, platform)

    # ⑤ few-shot 换血
    rep["fewshot"] = fewshot_sync.sync_from_delivery(
        conn, pool_path, min_impr, promote_fr, retire_fr, platform)

    # ⑥ 人评校准
    rep["human"] = _human_agreement(conn)
    return rep


def _md(rep: Dict) -> str:
    L = [f"# 投放回流周报 · {rep['date']}"
         + (f"（平台 {rep['platform']}）" if rep["platform"] else ""), ""]
    if rep["imported"]:
        L.append("## 导入")
        L += [f"- {k}：{v} 行" for k, v in rep["imported"].items()]
        L.append("")

    cf, cs = rep["corr_finish"], rep["corr_search"]
    L.append("## 信任信号：judge 准不准（决定能否放权）")
    L.append(f"- judge分 vs 完播率：pearson **{cf['pearson']}**（n={cf['n']}）")
    L.append(f"- judge分 vs 估算搜索贡献：pearson {cs['pearson']}（n={cs['n']}）")
    L.append(f"- **放权建议**：{rep['advice']}")
    L.append("")

    def tbl(rows, dimname):
        if not rows:
            return ["（无投放数据）", ""]
        out = [f"| {dimname} | n | 完播均 | judge均分 |", "|---|--:|--:|--:|"]
        out += [f"| {r['dim']} | {r['n']} | {r['avg_metric']} | {r['avg_judge']} |" for r in rows]
        return out + [""]
    L.append("## 完播胜率（生成层学习：高的加权、低的降权）")
    L.append("### 按事件类型"); L += tbl(rep["winrate_event"], "事件类型")
    L.append("### 按频道"); L += tbl(rep["winrate_channel"], "频道")

    L.append("## 北极星：书级搜索")
    if rep["book_rank"]:
        L += ["| 书 | 搜索 | 进书 | judge均 | 完播均 |", "|---|--:|--:|--:|--:|"]
        L += [f"| {r['book_id']} | {r['search']} | {r['into_book']} | {r['avg_judge']} | {r['avg_finish']} |"
              for r in rep["book_rank"]]
    else:
        L.append("（无书级搜索数据）")
    L.append("")

    f = rep["fewshot"]
    L.append("## few-shot 换血（投放升/撤/回填）")
    L.append(f"- 升池(新) {len(f['promoted'])}：{f['promoted']}")
    L.append(f"- 升级(已在池→投放验证) {len(f['upgraded'])}：{f['upgraded']}")
    L.append(f"- **撤池(投放打脸) {len(f['retired'])}：{f['retired']}**")
    L.append(f"- 回填 win_rate {len(f['backfilled'])}｜曝光不足跳过 {len(f['low_data'])}")
    L.append("")

    h = rep["human"]
    L.append("## 人评校准")
    if h["reviewed"]:
        L.append(f"- 已评 {h['reviewed']}｜人-judge 一致率 **{h['agree_rate']}**｜误杀 {h['误杀']}｜漏放 {h['漏放']}")
        if h["top_fail_tags"]:
            L.append(f"- 高频失败标签（→ 补 rubric 反例）：{h['top_fail_tags']}")
    else:
        L.append("- 暂无人评数据")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=store.DEFAULT_DB)
    ap.add_argument("--delivery", default=None)
    ap.add_argument("--book-search", default=None)
    ap.add_argument("--conversion", default=None)
    ap.add_argument("--pool", default=fewshot.DEFAULT_POOL)
    ap.add_argument("--platform", default=None)
    ap.add_argument("--min-impr", type=int, default=3000)
    ap.add_argument("--promote-fr", type=float, default=0.40)
    ap.add_argument("--retire-fr", type=float, default=0.18)
    ap.add_argument("--report", default=None, help="周报输出路径（默认 review/周报_<date>.md）")
    args = ap.parse_args()

    conn = store.connect(args.db)
    rep = run_cycle(conn, args.delivery, args.book_search, args.conversion, args.pool,
                    args.platform, args.min_impr, args.promote_fr, args.retire_fr)
    out = args.report or os.path.join("review", f"周报_{rep['date']}.md")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(_md(rep))
    print(f"✅ 投放回流跑完 → 周报 {out}")
    print(f"   judge-完播 相关性 {rep['corr_finish']['pearson']}（n={rep['corr_finish']['n']}）")
    print(f"   few-shot：升{len(rep['fewshot']['promoted'])} 撤{len(rep['fewshot']['retired'])} "
          f"升级{len(rep['fewshot']['upgraded'])}")
    print(f"   建议：{rep['advice']}")


if __name__ == "__main__":
    main()
