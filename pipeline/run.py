# -*- coding: utf-8 -*-
"""CLI 入口：单本/批量跑 locate → extract → rewrite。

用法（在项目根目录）：
    python -m pipeline.run                       # 跑当前目录所有 *.txt
    python -m pipeline.run 8854859_驭房有术.txt   # 只跑指定书
    python -m pipeline.run --dry-run             # 不调模型，只打印路由解析（验证配置）
    python -m pipeline.run --channel 男频-赘婿 8854859_驭房有术.txt

环境变量：按 config/models.yaml 里各步骤命中的 provider 设置对应 key（默认只需 APIMART_API_KEY）。
产出：每本书 → 事件标注_{book}.json、素材包_{book}.json、营销文案_{book}.md
"""
import os
import sys
import glob
import json
import argparse

from .router import ModelRouter
from . import agents, textseg, store, fewshot


def run_book(router: ModelRouter, path: str, channel: str, top_k: int = 1,
             max_rounds: int = 2, no_refine: bool = False, conn=None,
             pool=None, fewshot_k: int = 2) -> None:
    book_id = os.path.splitext(os.path.basename(path))[0]
    print(f"\n=== {book_id} ===")
    with open(path, encoding="utf-8", errors="ignore") as f:
        text = f.read()
    chapters = textseg.parse_chapters(text)
    if not chapters:
        print("  ⚠️ 未解析到章节，跳过"); return
    print(f"  章节数 {len(chapters)}，滑窗 {len(textseg.make_windows(chapters))} 个")

    # ① Locate
    print("  ① Locate 滑窗标注中…")
    events = agents.locate(router, book_id, channel, chapters)
    json.dump({"book": book_id, "channel": channel, "events": events},
              open(f"事件标注_{book_id}.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"     → 事件标注_{book_id}.json（{len(events)} 个候选事件）")
    if not events:
        print("     无高能事件，停止"); return

    # ② Extract（对 Top-K 候选生成素材包）
    print(f"  ② Extract 生成素材包（Top{top_k}）…")
    packs = [agents.extract(router, book_id, channel, ev) for ev in events[:top_k]]
    json.dump({"book": book_id, "channel": channel, "packs": packs},
              open(f"素材包_{book_id}.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"     → 素材包_{book_id}.json（{len(packs)} 个素材包）")

    # ③ Rewrite ⇄ Judge 自改进循环（每个素材包出一条文案）
    print(f"  ③ Rewrite⇄Judge 自改进循环（最多 {max_rounds} 轮）…")
    records = []
    with open(f"营销文案_{book_id}.md", "w", encoding="utf-8") as f:
        f.write(f"# 营销文案 · {book_id}（{channel}）\n\n")
        for i, pack in enumerate(packs, 1):
            if no_refine:
                copy = agents.rewrite(router, channel, book_id, pack, pool=pool, k=fewshot_k)
                res = {"final_copy": copy, "final_judge": None,
                       "status": "no_judge", "rounds_used": 0, "trace": []}
            else:
                res = agents.generate_and_refine(router, channel, book_id, pack,
                                                 max_rounds=max_rounds, pool=pool, k=fewshot_k)
            src = pack.get("_source_event", {})
            j = res["final_judge"]
            sc = (f"总分 {j['total']}（{j['scores']}）verdict={j['verdict']} "
                  f"最弱={j['weakest_dim']}" if j else "未打分")
            # 落库生成维度（铁律①：生成参数随素材落库），拿回 material_id
            mid = store.record_generation(conn, router, book_id, channel, pack, res) \
                if conn is not None else store.material_id(book_id, res["final_copy"])
            f.write(f"## 文案{i}｜素材ID `{mid}`｜事件：窗{src.get('window')} "
                    f"{src.get('event_type')}（intensity {src.get('intensity')}）\n")
            f.write(f"> 状态 **{res['status']}**｜改写 {res['rounds_used']} 轮｜{sc}\n\n")
            f.write(res["final_copy"] + "\n\n")
            records.append({"copy_index": i, "material_id": mid, "source_event": src, **res})
            print(f"     文案{i} [{mid}]: {res['status']}（{res['rounds_used']}轮）"
                  f"{(' total='+str(j['total'])) if j else ''}")

    # 文案记录落库（含完整改写轨迹，供人评闸门 + 后续事实表归因）
    json.dump({"book": book_id, "channel": channel, "records": records},
              open(f"文案记录_{book_id}.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    n_pass = sum(1 for r in records if r["status"] == "pass")
    print(f"     → 营销文案_{book_id}.md ｜ 文案记录_{book_id}.json"
          f"（{n_pass}/{len(records)} 过线，进人工抽检池）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="*", help="小说 .txt（缺省=当前目录所有 *.txt）")
    ap.add_argument("--channel", default="男频-通用", help="频道-题材，如 男频-赘婿 / 女频-重生")
    ap.add_argument("--top-k", type=int, default=1, help="每本书取强度最高的前 K 个事件出文案")
    ap.add_argument("--max-rounds", type=int, default=2, help="自改进循环最多改写轮数")
    ap.add_argument("--no-refine", action="store_true", help="关掉 judge 自改进循环，只出一版文案")
    ap.add_argument("--dry-run", action="store_true", help="只打印路由解析，不调模型")
    ap.add_argument("--config", default=None, help="模型配置路径（默认 config/models.yaml）")
    ap.add_argument("--db", default=store.DEFAULT_DB, help="归因事实表路径")
    ap.add_argument("--no-db", action="store_true", help="不落库（只出文件）")
    ap.add_argument("--fewshot-pool", default=fewshot.DEFAULT_POOL, help="few-shot 范例池路径")
    ap.add_argument("--fewshot-k", type=int, default=2, help="注入的 few-shot 范例条数")
    ap.add_argument("--no-fewshot", action="store_true", help="不注入 few-shot")
    args = ap.parse_args()

    router = ModelRouter(args.config) if args.config else ModelRouter()

    if args.dry_run:
        print("模型路由解析（步骤 → profile/provider/model）：")
        for step, info in router.describe().items():
            print(f"  {step:9s} → {info['profile']:20s} {info['provider']}:{info['model']}")
        return

    files = args.files or sorted(glob.glob("*.txt"))
    if not files:
        sys.exit("当前目录没有 .txt 小说文件")
    conn = None if args.no_db else store.connect(args.db)
    pool = None
    if not args.no_fewshot:
        try:
            pool = fewshot.load_pool(args.fewshot_pool)
            print(f"few-shot 池：{len(pool)} 条范例（{args.fewshot_pool}）")
        except FileNotFoundError:
            print(f"  ⚠️ 未找到 few-shot 池 {args.fewshot_pool}，本次不注入")
    for p in files:
        try:
            run_book(router, p, args.channel, args.top_k,
                     max_rounds=args.max_rounds, no_refine=args.no_refine, conn=conn,
                     pool=pool, fewshot_k=args.fewshot_k)
        except Exception as e:                       # noqa: BLE001
            print(f"  ❌ {p} 处理失败：{e}")
    if conn is not None:
        print(f"\n归因事实表已更新：{args.db}（共 "
              f"{store.summary(conn)['materials']} 条素材）")

    print("\n用量汇总（按 provider:model）：")
    for k, v in router.usage_summary().items():
        print(f"  {k}: {v['calls']} 次调用，"
              f"prompt {v['prompt_tokens']} / completion {v['completion_tokens']} tokens")


if __name__ == "__main__":
    main()
