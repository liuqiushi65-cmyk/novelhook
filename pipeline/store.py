# -*- coding: utf-8 -*-
"""归因事实表（对应《Agent系统设计 §6》《MVP手册 §4》）。

以 material_id 为主键的全链路三段表：
  materials   —— 素材维度（生成时写入，铁律①：生成参数随素材落库）
  delivery    —— 投放维度（平台回流，CSV 导入；带 platform 维，先抖音单平台也预留）
  conversion  —— 转化维度（自有埋点，CSV 导入；优化锚定深度指标=铁律②）

轻量 SQLite，本机可查。生成侧 record_generation() 自动写；投放/转化侧 import_csv() 半自动导。

CLI（项目根目录）：
    python -m pipeline.store --init                                  # 建库建表
    python -m pipeline.store --import delivery   attribution/delivery.csv
    python -m pipeline.store --import conversion attribution/conversion.csv
    python -m pipeline.store --summary                              # 各表计数 + 过线率
    python -m pipeline.store --winrate event_type --metric read10_rate  # 胜率聚合
    python -m pipeline.store --judge-corr --metric read10_rate          # judge分 vs 转化 相关性
"""
import os
import csv
import json
import time
import hashlib
import sqlite3
import argparse
from typing import Optional, List, Dict

DEFAULT_DB = os.path.join("attribution", "pipeline.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS materials (
  material_id     TEXT PRIMARY KEY,
  book_id         TEXT, channel TEXT,
  fragment_window TEXT, event_type TEXT, intensity INTEGER,
  hook_type       TEXT, skeleton_id TEXT, shuang_points TEXT,   -- 映射/骨架库接入后回填
  judge_total     REAL, judge_hook INTEGER, judge_infogap INTEGER,
  judge_breakpoint INTEGER, judge_colloquial INTEGER,
  consistency     TEXT, verdict TEXT, status TEXT, rounds_used INTEGER,
  prompt_version  TEXT, fewshot_source TEXT,
  model_rewrite   TEXT, model_judge TEXT, params TEXT,
  human_verdict   TEXT, human_reason_tag TEXT,                  -- 人评后回填（judge校准信号）
  copy_text       TEXT, gen_time TEXT
);
CREATE TABLE IF NOT EXISTS delivery (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  material_id TEXT, platform TEXT, stat_date TEXT,
  impressions INTEGER, finish_rate REAL, click_rate REAL,
  cpm REAL, spend REAL, time_slot TEXT, budget_tier TEXT,
  UNIQUE(material_id, platform, stat_date)
);
CREATE TABLE IF NOT EXISTS conversion (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  material_id TEXT, platform TEXT, stat_date TEXT,
  downloads INTEGER, activate INTEGER, into_book_rate REAL,
  read10_rate REAL, retain_7d REAL, first_pay_rate REAL, ltv_30d REAL,
  UNIQUE(material_id, platform, stat_date)
);
CREATE TABLE IF NOT EXISTS book_search (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  book_id TEXT, platform TEXT, stat_date TEXT,
  search_count INTEGER, into_book_count INTEGER, first_pay_count INTEGER,
  UNIQUE(book_id, platform, stat_date)
);
"""

# 各表 CSV 导入列（第一段是 upsert 主键）
_IMPORT_COLS = {
    "delivery": ["material_id", "platform", "stat_date", "impressions", "finish_rate",
                 "click_rate", "cpm", "spend", "time_slot", "budget_tier"],
    "conversion": ["material_id", "platform", "stat_date", "downloads", "activate",
                   "into_book_rate", "read10_rate", "retain_7d", "first_pay_rate", "ltv_30d"],
    "book_search": ["book_id", "platform", "stat_date", "search_count",
                    "into_book_count", "first_pay_count"],
}
_TABLE_KEYS = {"delivery": ["material_id", "platform", "stat_date"],
               "conversion": ["material_id", "platform", "stat_date"],
               "book_search": ["book_id", "platform", "stat_date"]}

# 列名 → 中文表头（导出 CSV 用中文；导入时中英都认）
_COL_LABELS = {
    "delivery": {"material_id": "素材ID", "platform": "平台", "stat_date": "日期",
                 "impressions": "曝光", "finish_rate": "完播率", "click_rate": "点击率",
                 "cpm": "CPM", "spend": "消耗", "time_slot": "投放时段", "budget_tier": "预算档"},
    "conversion": {"material_id": "素材ID", "platform": "平台", "stat_date": "日期",
                   "downloads": "下载", "activate": "激活", "into_book_rate": "进书率",
                   "read10_rate": "读完10章率", "retain_7d": "7日留存",
                   "first_pay_rate": "首付费率", "ltv_30d": "30日LTV"},
    "book_search": {"book_id": "书ID", "platform": "平台", "stat_date": "日期",
                    "search_count": "搜索量", "into_book_count": "进书量",
                    "first_pay_count": "首付费量"},
}


def _label2col(table):
    """中文表头 → 英文列名（导入时反查）；英文表头原样保留。"""
    return {label: col for col, label in _COL_LABELS.get(table, {}).items()}

# 指标 → 所在表（用于 winrate/judge_corr 自动路由）
_DELIVERY_METRICS = {"impressions", "finish_rate", "click_rate", "cpm", "spend"}
_CONVERSION_METRICS = {"downloads", "activate", "into_book_rate", "read10_rate",
                       "retain_7d", "first_pay_rate", "ltv_30d"}
# 优化锚点：素材级用完播率(平台直给)做代理；书级看搜索（北极星，见 book_search_rank）
DEFAULT_METRIC = "finish_rate"


def _table_for_metric(metric: str) -> str:
    if metric in _DELIVERY_METRICS:
        return "delivery"
    if metric in _CONVERSION_METRICS:
        return "conversion"
    raise ValueError(f"未知素材级指标 {metric}（书级搜索用 book_search_rank）")


def connect(db_path: str = DEFAULT_DB) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=8000")        # 后台任务写库 + 页面读库并发时，等锁而非报错
    conn.executescript(SCHEMA)
    ensure_review_columns(conn)
    return conn


# 人评回流列（human_verdict/human_reason_tag 已在 SCHEMA；其余按需补，老库可平滑升级）
# human_hook/infogap/breakpoint/colloquial = 人对四维的打分；human_total = 自动算的总分（四维均值）
_REVIEW_COLS = {"human_note": "TEXT", "reviewer": "TEXT", "review_date": "TEXT",
                "human_to_fewshot": "TEXT", "judge_agree": "TEXT",
                "human_hook": "INTEGER", "human_infogap": "INTEGER",
                "human_breakpoint": "INTEGER", "human_colloquial": "INTEGER",
                "human_total": "REAL",
                "material_pack": "TEXT",     # 生成时的素材包(JSON)，供 judge 一致性核对
                "edited_from": "TEXT",       # 若是人工改写版：指回被改的原文案 material_id
                "published_platform": "TEXT", "published_date": "TEXT"}  # 投放登记：发到哪个平台、哪天


def ensure_review_columns(conn: sqlite3.Connection) -> None:
    have = {r["name"] for r in conn.execute("PRAGMA table_info(materials)")}
    for col, typ in _REVIEW_COLS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE materials ADD COLUMN {col} {typ}")
    conn.commit()


def material_id(book_id: str, copy_text: str) -> str:
    """可读且稳定：书号前缀 + 文案内容哈希。同一文案重跑得到同一 id（幂等）。"""
    code = book_id.split("_")[0][:8] or "bk"
    h = hashlib.md5(f"{book_id}|{copy_text}".encode("utf-8")).hexdigest()[:8]
    return f"{code}-{h}"


def record_generation(conn: sqlite3.Connection, router, book_id: str, channel: str,
                      pack: Dict, result: Dict) -> str:
    """把一条文案的生成维度写入 materials（铁律①）。返回 material_id。

    result 来自 agents.generate_and_refine；router 用于解析本次实际命中的模型。
    """
    from . import prompts
    copy = result["final_copy"]
    mid = material_id(book_id, copy)
    j = result.get("final_judge") or {}
    sc = j.get("scores", {})
    src = pack.get("_source_event", {})

    # 解析本次实际用的模型（考虑 by_book/by_channel 覆盖）
    def model_of(step):
        prof = router.profiles[router.resolve(step, channel, book_id)]
        return f"{prof['provider']}:{prof['model']}"
    params = {"rewrite": router.profiles[router.resolve("rewrite", channel, book_id)],
              "judge": router.profiles[router.resolve("judge", channel, book_id)]}

    conn.execute("""
      INSERT OR REPLACE INTO materials (
        material_id, book_id, channel, fragment_window, event_type, intensity,
        shuang_points, judge_total, judge_hook, judge_infogap, judge_breakpoint,
        judge_colloquial, consistency, verdict, status, rounds_used,
        prompt_version, fewshot_source, model_rewrite, model_judge, params, copy_text, gen_time,
        material_pack
      ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        mid, book_id, channel, src.get("window"), src.get("event_type"), src.get("intensity"),
        json.dumps(pack.get("shuang_points", []), ensure_ascii=False),
        j.get("total"), sc.get("钩子强度"), sc.get("信息差"), sc.get("断点位置"),
        sc.get("口语化"), (j.get("consistency", {}) or {}).get("verdict"),
        j.get("verdict"), result.get("status"), result.get("rounds_used"),
        prompts.PROMPT_VERSION, json.dumps(result.get("fewshot_used", []), ensure_ascii=False),
        model_of("rewrite"), model_of("judge"),
        json.dumps(params, ensure_ascii=False), copy, time.strftime("%Y-%m-%d %H:%M:%S"),
        json.dumps(pack, ensure_ascii=False),
    ))
    conn.commit()
    return mid


def mark_published(conn: sqlite3.Connection, material_ids, platform: str, date: str) -> int:
    """投放登记：把选中的素材标记为已投放到某平台/某天。"""
    n = 0
    for mid in material_ids:
        conn.execute("UPDATE materials SET published_platform=?, published_date=? WHERE material_id=?",
                     (platform, date, mid))
        n += 1
    conn.commit()
    return n


def export_template(conn: sqlite3.Connection, kind: str) -> str:
    """生成"待回填"CSV：已投放素材的 material_id/平台/日期已填好，指标列留空让你填后再导回。"""
    import io
    cols = _IMPORT_COLS[kind]
    labels = _COL_LABELS.get(kind, {})
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([labels.get(c, c) for c in cols])      # 中文表头
    if kind in ("delivery", "conversion"):
        rows = conn.execute("""SELECT material_id, published_platform, published_date FROM materials
                               WHERE published_platform IS NOT NULL ORDER BY book_id""").fetchall()
        keyed = [("material_id", "material_id"), ("platform", "published_platform"),
                 ("stat_date", "published_date")]
    else:  # book_search：按书去重
        rows = conn.execute("""SELECT DISTINCT book_id, published_platform, published_date FROM materials
                               WHERE published_platform IS NOT NULL ORDER BY book_id""").fetchall()
        keyed = [("book_id", "book_id"), ("platform", "published_platform"),
                 ("stat_date", "published_date")]
    for r in rows:
        line = {c: "" for c in cols}
        for col, src in keyed:
            line[col] = r[src]
        w.writerow([line[c] for c in cols])
    return buf.getvalue()


def record_human_edit(conn: sqlite3.Connection, parent_id: str, new_text: str,
                      reviewer: str = "webui", model_label: str = "人工改写") -> Optional[str]:
    """改写落新版本（人工改写 / 自诊断改写都用它）：edited_from 指回原条，保留原条。"""
    p = conn.execute("""SELECT book_id,channel,fragment_window,event_type,intensity,
                        shuang_points,material_pack FROM materials WHERE material_id=?""",
                     (parent_id,)).fetchone()
    if not p:
        return None
    mid = material_id(p["book_id"], new_text)
    conn.execute("""INSERT OR REPLACE INTO materials
        (material_id, book_id, channel, fragment_window, event_type, intensity, shuang_points,
         status, prompt_version, model_rewrite, copy_text, gen_time, material_pack, edited_from)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (mid, p["book_id"], p["channel"], p["fragment_window"], p["event_type"], p["intensity"],
         p["shuang_points"], "待评", "human", model_label, new_text,
         time.strftime("%Y-%m-%d %H:%M:%S"), p["material_pack"], parent_id))
    conn.commit()
    return mid


def update_judge(conn: sqlite3.Connection, material_id: str, jr: dict) -> None:
    """把 agents.judge 的结果写回某条素材（批量评分用）。
    若该条已有人评，顺便重算 judge_agree（处理"先人评后补judge分"的情况）。"""
    sc = jr.get("scores", {})
    conn.execute("""UPDATE materials SET judge_total=?, judge_hook=?, judge_infogap=?,
                    judge_breakpoint=?, judge_colloquial=?, consistency=?, verdict=? WHERE material_id=?""",
                 (jr.get("total"), sc.get("钩子强度"), sc.get("信息差"), sc.get("断点位置"),
                  sc.get("口语化"), (jr.get("consistency", {}) or {}).get("verdict"),
                  jr.get("verdict"), material_id))
    conn.execute("""UPDATE materials SET judge_agree = CASE
                      WHEN human_verdict IS NULL OR human_verdict='' THEN judge_agree
                      WHEN verdict IS NULL THEN 'na'
                      WHEN human_verdict = verdict THEN 'agree'
                      WHEN verdict='fail' AND human_verdict='pass' THEN '误杀'
                      WHEN verdict='pass' AND human_verdict='fail' THEN '漏放'
                      ELSE 'other' END
                    WHERE material_id=?""", (material_id,))
    conn.commit()


def import_csv(conn: sqlite3.Connection, table: str, csv_path: str) -> int:
    """从 CSV 导入投放/转化/书级搜索数据，按各表主键 upsert（delivery/conversion 用 material_id，book_search 用 book_id）。"""
    if table not in _IMPORT_COLS:
        raise ValueError(f"只支持导入 {list(_IMPORT_COLS)}")
    cols = _IMPORT_COLS[table]
    keys = _TABLE_KEYS[table]
    key_clause = " AND ".join(f"{k}=?" for k in keys)
    l2c = _label2col(table)
    n = 0
    with open(csv_path, encoding="utf-8-sig") as f:
        for raw in csv.DictReader(f):
            row = {l2c.get(k, k): v for k, v in raw.items()}   # 中文表头→英文列名（英文原样）
            if not row.get(keys[0]):
                continue
            vals = [row.get(c) or None for c in cols]
            ph = ",".join("?" * len(cols))
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (id,{','.join(cols)}) VALUES "
                f"((SELECT id FROM {table} WHERE {key_clause}),{ph})",
                [row.get(k) for k in keys] + vals,
            )
            n += 1
    conn.commit()
    return n


def summary(conn: sqlite3.Connection) -> Dict:
    def cnt(t):
        return conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
    m = cnt("materials")
    passed = conn.execute("SELECT COUNT(*) c FROM materials WHERE status='pass'").fetchone()["c"]
    return {
        "materials": m, "delivery_rows": cnt("delivery"), "conversion_rows": cnt("conversion"),
        "book_search_rows": cnt("book_search"),
        "pass_rate": round(passed / m, 3) if m else None,
        "with_delivery": conn.execute(
            "SELECT COUNT(DISTINCT material_id) c FROM delivery").fetchone()["c"],
    }


def winrate(conn: sqlite3.Connection, dim: str, metric: str = DEFAULT_METRIC,
            platform: Optional[str] = None) -> List[Dict]:
    """按某维度（event_type/hook_type/channel…）聚合素材级指标（默认完播率），降序。"""
    tbl = _table_for_metric(metric)
    where, args = "", []
    if platform:
        where = "WHERE x.platform = ?"; args = [platform]
    sql = f"""
      SELECT m.{dim} AS dim, COUNT(DISTINCT m.material_id) AS n,
             ROUND(AVG(x.{metric}),4) AS avg_metric, ROUND(AVG(m.judge_total),2) AS avg_judge
      FROM materials m JOIN {tbl} x ON m.material_id = x.material_id
      {where}
      GROUP BY m.{dim} ORDER BY avg_metric DESC
    """
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def judge_corr(conn: sqlite3.Connection, metric: str = DEFAULT_METRIC) -> Dict:
    """judge_total 与素材级指标（默认完播率）的皮尔逊相关——验证链第一段 judge→完播，决定自动过滤能否放权。"""
    tbl = _table_for_metric(metric)
    rows = conn.execute(f"""
      SELECT m.judge_total AS j, AVG(x.{metric}) AS k
      FROM materials m JOIN {tbl} x ON m.material_id = x.material_id
      WHERE m.judge_total IS NOT NULL AND x.{metric} IS NOT NULL
      GROUP BY m.material_id
    """).fetchall()
    xs = [r["j"] for r in rows]
    ys = [r["k"] for r in rows]
    return {"n": len(xs), "metric": metric, "pearson": _pearson(xs, ys)}


def book_search_rank(conn: sqlite3.Connection, platform: Optional[str] = None) -> List[Dict]:
    """北极星：书级「打开APP并搜索」排名，并列出该书素材的平均 judge / 平均完播作对照。"""
    where, args = "", []
    if platform:
        where = "WHERE platform = ?"; args = [platform]
    sql = f"""
      SELECT b.book_id AS book_id, SUM(b.search_count) AS search,
             SUM(b.into_book_count) AS into_book,
             (SELECT ROUND(AVG(judge_total),2) FROM materials m WHERE m.book_id=b.book_id) AS avg_judge,
             (SELECT ROUND(AVG(d.finish_rate),3) FROM materials m JOIN delivery d ON m.material_id=d.material_id
                WHERE m.book_id=b.book_id) AS avg_finish
      FROM book_search b {where}
      GROUP BY b.book_id ORDER BY search DESC
    """
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def material_search_share(conn: sqlite3.Connection, platform: Optional[str] = None) -> List[Dict]:
    """混合归因：把书级总搜索按各素材的完播率加权，分摊回素材级（估算每条视频贡献了多少搜索）。"""
    pf, args = "", []
    if platform:
        pf = " AND d.platform=?"; args = [platform]
    # 素材的平均完播 + 所属书 + judge
    mats = conn.execute(f"""
      SELECT m.material_id AS mid, m.book_id AS book, m.judge_total AS judge,
             AVG(d.finish_rate) AS fr
      FROM materials m JOIN delivery d ON m.material_id=d.material_id
      WHERE 1=1 {pf} GROUP BY m.material_id
    """, args).fetchall()
    bpf, bargs = "", []
    if platform:
        bpf = " WHERE platform=?"; bargs = [platform]
    book_total = {r["book_id"]: r["s"] for r in conn.execute(
        f"SELECT book_id, SUM(search_count) s FROM book_search{bpf} GROUP BY book_id", bargs)}
    # 按书归组，完播加权分摊
    from collections import defaultdict
    by_book = defaultdict(list)
    for r in mats:
        by_book[r["book"]].append(r)
    out = []
    for book, rows in by_book.items():
        total = book_total.get(book)
        wsum = sum((r["fr"] or 0) for r in rows) or 1.0
        for r in rows:
            share = (r["fr"] or 0) / wsum
            out.append({"material_id": r["mid"], "book_id": book,
                        "finish_rate": round(r["fr"] or 0, 3), "judge_total": r["judge"],
                        "est_search": round(total * share, 1) if total is not None else None})
    return sorted(out, key=lambda x: (x["est_search"] or -1), reverse=True)


def _pearson(xs, ys):
    n = len(xs)
    if n < 2:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs) ** 0.5
    vy = sum((y - my) ** 2 for y in ys) ** 0.5
    return round(cov / (vx * vy), 3) if vx and vy else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--import", dest="imp", nargs=2, metavar=("TABLE", "CSV"),
                    help="导入 delivery/conversion/book_search CSV")
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--winrate", metavar="DIM", help="按维度聚合素材级指标，如 event_type/channel")
    ap.add_argument("--judge-corr", action="store_true", help="judge分 vs 指标 相关性")
    ap.add_argument("--book-rank", action="store_true", help="北极星：书级搜索排名")
    ap.add_argument("--attribute", action="store_true", help="混合归因：书级搜索按完播分摊回素材")
    ap.add_argument("--metric", default=DEFAULT_METRIC, help=f"素材级指标，默认 {DEFAULT_METRIC}")
    ap.add_argument("--platform", default=None)
    args = ap.parse_args()

    conn = connect(args.db)
    if args.init:
        print(f"✅ 已建库建表：{args.db}")
    if args.imp:
        n = import_csv(conn, args.imp[0], args.imp[1])
        print(f"✅ 导入 {args.imp[0]}：{n} 行")
    if args.summary:
        print(json.dumps(summary(conn), ensure_ascii=False, indent=2))
    if args.winrate:
        rows = winrate(conn, args.winrate, args.metric, args.platform)
        print(f"按 {args.winrate} 聚合（指标 {args.metric}"
              f"{'，平台 '+args.platform if args.platform else ''}）：")
        for r in rows:
            print(f"  {str(r['dim']):16s} n={r['n']:<3} "
                  f"{args.metric}={r['avg_metric']}  judge均分={r['avg_judge']}")
    if args.judge_corr:
        print("judge分 vs 指标 相关性：",
              json.dumps(judge_corr(conn, args.metric), ensure_ascii=False))
    if args.book_rank:
        print("书级搜索排名（北极星）：")
        for r in book_search_rank(conn, args.platform):
            print(f"  {str(r['book_id']):20s} 搜索={r['search']} 进书={r['into_book']} "
                  f"judge均分={r['avg_judge']} 完播均={r['avg_finish']}")
    if args.attribute:
        print("混合归因（书级搜索按完播加权分摊到素材）：")
        for r in material_search_share(conn, args.platform):
            print(f"  {str(r['material_id']):24s} 书={r['book_id']} 完播={r['finish_rate']} "
                  f"judge={r['judge_total']} 估算搜索贡献={r['est_search']}")


if __name__ == "__main__":
    main()


if __name__ == "__main__":
    main()
