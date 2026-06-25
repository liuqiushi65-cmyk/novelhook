# -*- coding: utf-8 -*-
"""Judge 校准框架（对应《MVP手册 §3.3》）。

流程：读正负样本 → 盲打分（judge 不知道标签）→ 看分布是否分离 → 报告误判与最弱维度。
判定口径：
  - 过线阈值 PASS_THRESHOLD（默认7）：正样本应 ≥阈值、负样本应 <阈值。
  - 校准健康（手册）：正样本均分≥8、负样本≤5、两组基本不重叠。
holdout=true 的样本单独汇报，不混入主统计（防 rubric 过拟合）。

用法（项目根目录，需配 judge 步骤对应 provider 的 key）：
    python -m pipeline.calibrate                       # 盲打分出校准报告
    python -m pipeline.calibrate --samples calibration/samples.json
    python -m pipeline.calibrate --dry-run             # 不调模型，只看样本分布
    python -m pipeline.calibrate --out calibration/report.json   # 同时落库明细
"""
import json
import argparse
import statistics
from typing import List, Dict

from .router import ModelRouter
from . import agents


def _load(path: str) -> List[Dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("samples", [])


def _mean(xs):
    return round(statistics.mean(xs), 2) if xs else None


def calibrate(router: ModelRouter, samples: List[Dict], threshold: float) -> Dict:
    scored = []
    for s in samples:
        res = agents.judge(router, s["text"], channel=s.get("channel"),
                           book=s.get("book"), threshold=threshold)
        scored.append({**s, "result": res})
        tag = "[holdout]" if s.get("holdout") else ""
        print(f"  {s['id']:16s} label={s['label']:3s} total={res['total']:<5} "
              f"verdict={res['verdict']:4s} 最弱={res['weakest_dim']} {tag}")
    return _report(scored, threshold)


def _report(scored: List[Dict], threshold: float) -> Dict:
    def split(hold):
        pos = [x for x in scored if x["label"] == "pos" and bool(x.get("holdout")) == hold]
        neg = [x for x in scored if x["label"] == "neg" and bool(x.get("holdout")) == hold]
        return pos, neg

    def block(pos, neg):
        pos_t = [x["result"]["total"] for x in pos]
        neg_t = [x["result"]["total"] for x in neg]
        # 误判：正样本被打到阈值以下=误杀；负样本到阈值及以上=漏放
        false_kill = [x["id"] for x in pos if x["result"]["total"] < threshold]
        false_pass = [x["id"] for x in neg if x["result"]["total"] >= threshold]
        sep = (round(min(pos_t) - max(neg_t), 2)
               if pos_t and neg_t else None)   # >0 表示两组完全分离
        return {
            "n_pos": len(pos), "n_neg": len(neg),
            "pos_mean": _mean(pos_t), "neg_mean": _mean(neg_t),
            "pos_min": min(pos_t) if pos_t else None,
            "neg_max": max(neg_t) if neg_t else None,
            "separation": sep,
            "false_kill": false_kill, "false_pass": false_pass,
            "health": {
                "pos_mean_ge_8": (_mean(pos_t) or 0) >= 8,
                "neg_mean_le_5": (_mean(neg_t) or 99) <= 5,
                "fully_separated": (sep or -1) > 0,
            },
        }

    main_pos, main_neg = split(False)
    hold_pos, hold_neg = split(True)
    rep = {"threshold": threshold, "calibration_set": block(main_pos, main_neg)}
    if hold_pos or hold_neg:
        rep["holdout_set"] = block(hold_pos, hold_neg)
    return rep


def _print_report(rep: Dict):
    def show(name, b):
        print(f"\n【{name}】正{b['n_pos']} / 负{b['n_neg']}")
        print(f"  正样本均分 {b['pos_mean']}（min {b['pos_min']}）｜负样本均分 "
              f"{b['neg_mean']}（max {b['neg_max']}）｜分离度 {b['separation']}（>0=完全分开）")
        h = b["health"]
        print(f"  健康检查：正均分≥8 {'✅' if h['pos_mean_ge_8'] else '❌'}｜"
              f"负均分≤5 {'✅' if h['neg_mean_le_5'] else '❌'}｜"
              f"完全分离 {'✅' if h['fully_separated'] else '❌'}")
        if b["false_kill"]:
            print(f"  ⚠️ 误杀(正样本<阈值): {b['false_kill']} → 该钩子形态可能没写进 rubric 分档")
        if b["false_pass"]:
            print(f"  ⚠️ 漏放(负样本≥阈值): {b['false_pass']} → 某维度高分标准太松")
    print("\n" + "=" * 50 + "\n校准报告（阈值 = %s）" % rep["threshold"])
    show("校准集", rep["calibration_set"])
    if "holdout_set" in rep:
        show("holdout 集（不参与迭代）", rep["holdout_set"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", default="calibration/samples.json")
    ap.add_argument("--threshold", type=float, default=agents.PASS_THRESHOLD)
    ap.add_argument("--dry-run", action="store_true", help="不调模型，只看样本标签分布")
    ap.add_argument("--out", default=None, help="把打分明细+报告落库到该 JSON")
    ap.add_argument("--config", default=None)
    args = ap.parse_args()

    samples = _load(args.samples)
    n_pos = sum(1 for s in samples if s["label"] == "pos")
    n_neg = sum(1 for s in samples if s["label"] == "neg")
    print(f"样本：{len(samples)} 条（正 {n_pos} / 负 {n_neg}）")
    if n_pos < 100 or n_neg < 50:
        print("  ⚠️ 远低于手册目标(正100/负50)，当前仅做口径冒烟，结论别当定论。")

    if args.dry_run:
        for s in samples:
            print(f"  {s['id']:16s} label={s['label']:3s} "
                  f"holdout={s.get('holdout', False)} book={s.get('book')}")
        return

    router = ModelRouter(args.config) if args.config else ModelRouter()
    print("\n盲打分中（judge 不知道标签）：")
    rep = calibrate(router, samples, args.threshold)
    _print_report(rep)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=2)
        print(f"\n报告已落库：{args.out}")


if __name__ == "__main__":
    main()
