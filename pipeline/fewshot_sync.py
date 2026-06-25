# -*- coding: utf-8 -*-
"""投放数据 → few-shot 池 的升/撤/回填（设计文档 §6 回路2）。

投放是比人评更高权威的信号。回来后做三件事（带最低曝光地板，防拿噪声做决定）：
  ① 升池：表现好(完播≥promote_fr)但还没在池里的 → 自动入池，source=自有-真实转化验证，win_rate 回填。
  ② 撤池：表现差(完播≤retire_fr)的池内条目 → status=retired（含"人评升了但投放打脸"的，数据否决人评）。
  ③ 回填：中间档的、已在池里的 → 只回填 win_rate，让检索排序自动重排。

完播率(finish_rate)是素材级干净代理；后续可换成混合归因的估算搜索贡献。
池内条目 id 形如 fs_<material_id>，据此映射回素材。外部爆款(无对应素材)不动。

CLI：
  python -m pipeline.fewshot_sync                       # 默认阈值跑一遍
  python -m pipeline.fewshot_sync --promote-fr 0.45 --retire-fr 0.15 --min-impr 5000
  python -m pipeline.fewshot_sync --dry-run             # 只看会怎么动，不写池
"""
import json
import argparse
import datetime
from typing import Optional, Dict

from . import store, fewshot


def sync_from_delivery(conn, pool_path: str = fewshot.DEFAULT_POOL,
                       min_impressions: int = 3000, promote_fr: float = 0.40,
                       retire_fr: float = 0.18, platform: Optional[str] = None,
                       dry_run: bool = False) -> Dict:
    pf, args = "", []
    if platform:
        pf = " AND d.platform=?"; args = [platform]
    perf = conn.execute(f"""
      SELECT m.material_id AS mid, m.channel AS channel, m.shuang_points AS shuang,
             m.copy_text AS copy, m.judge_total AS judge,
             SUM(d.impressions) AS impr, AVG(d.finish_rate) AS fr
      FROM materials m JOIN delivery d ON m.material_id=d.material_id
      WHERE 1=1 {pf} GROUP BY m.material_id
    """, args).fetchall()

    with open(pool_path, encoding="utf-8") as f:
        pool = json.load(f)
    idx = {e["id"]: e for e in pool["examples"]}
    today = datetime.date.today().isoformat()
    s = {"promoted": [], "upgraded": [], "retired": [], "backfilled": [], "low_data": []}

    for r in perf:
        mid, fr, impr = r["mid"], round(r["fr"] or 0, 3), int(r["impr"] or 0)
        fid = f"fs_{mid}"
        entry = idx.get(fid)
        if impr < min_impressions:
            s["low_data"].append(mid)
            continue
        if fr >= promote_fr:
            if entry:                                   # 已在池：回填+升级来源（投放验证最权威）
                entry.update(win_rate=fr, source="自有-真实转化验证", status="active")
                s["upgraded"].append((mid, fr))
            else:                                       # 不在池但投放好：自动升池
                chan_full = r["channel"] or ""
                pool["examples"].append({
                    "id": fid, "channel": chan_full.split("-")[0],
                    "genre": chan_full.split("-", 1)[1] if "-" in chan_full else "",
                    "shuang_points": json.loads(r["shuang"] or "[]"), "hook_type": None,
                    "text": r["copy"], "source": "自有-真实转化验证",
                    "judge_total": r["judge"], "win_rate": fr,
                    "collected_at": today, "status": "active",
                })
                s["promoted"].append((mid, fr))
        elif fr <= retire_fr:
            if entry and entry.get("status", "active") == "active":   # 投放打脸 → 撤池（数据否决人评）
                entry.update(status="retired", win_rate=fr)
                s["retired"].append((mid, fr))
        else:
            if entry:                                   # 中间档：只回填 win_rate
                entry.update(win_rate=fr)
                s["backfilled"].append((mid, fr))

    if not dry_run:
        with open(pool_path, "w", encoding="utf-8") as f:
            json.dump(pool, f, ensure_ascii=False, indent=2)
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=store.DEFAULT_DB)
    ap.add_argument("--pool", default=fewshot.DEFAULT_POOL)
    ap.add_argument("--min-impr", type=int, default=3000, help="最低曝光地板，低于则不动")
    ap.add_argument("--promote-fr", type=float, default=0.40, help="完播≥此值→升池")
    ap.add_argument("--retire-fr", type=float, default=0.18, help="完播≤此值→撤池")
    ap.add_argument("--platform", default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = store.connect(args.db)
    s = sync_from_delivery(conn, args.pool, args.min_impr, args.promote_fr,
                           args.retire_fr, args.platform, args.dry_run)
    tag = "（dry-run，未写池）" if args.dry_run else ""
    print(f"few-shot 池同步{tag}：")
    print(f"  升池(新) {len(s['promoted'])}：{s['promoted']}")
    print(f"  升级(已在池→投放验证) {len(s['upgraded'])}：{s['upgraded']}")
    print(f"  撤池(投放打脸) {len(s['retired'])}：{s['retired']}")
    print(f"  回填win_rate {len(s['backfilled'])}")
    print(f"  曝光不足跳过 {len(s['low_data'])}")


if __name__ == "__main__":
    main()
