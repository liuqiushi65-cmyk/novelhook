# -*- coding: utf-8 -*-
"""本地可管理界面（零依赖，标准库 http.server）。

模块：
  /          主页（卡片入口）
  /hot       爆款文案样本：原文 + 结构化 + 骨架 + judge分
  /copies    小说营销文案：书名/ID/原文链接/营销文案/judge分(默认隐藏可开)/人评操作；区分已评/待评
  POST /api/review  人评回写（pass/fail + 原因 + 进范本），算 judge一致率、可升 few-shot
  /book?file=x.txt  原文（只读）

跑：python -m pipeline.webui   然后浏览器开 http://localhost:8765
数据准备：先跑一次 python -m pipeline.webui_data
"""
import os
import cgi
import glob
import json
import html
import datetime
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import store, fewshot, agents, textseg, vocab, modelcfg
from .router import ModelRouter
from .review import _promote

# 后台任务状态（导入生成 / 批量评分）。一次只跑一个，避免并发打满模型。
JOB = {"running": False, "kind": None, "done": 0, "total": 0, "msg": "", "error": "", "cancel": False}
_JOB_LOCK = threading.Lock()


def _start_job(kind, target, *args):
    with _JOB_LOCK:
        if JOB["running"]:
            return False
        JOB.update(running=True, kind=kind, done=0, total=0, msg="", error="", cancel=False)
    threading.Thread(target=_run_job, args=(target, args), daemon=True).start()
    return True


def _run_job(target, args):
    try:
        target(*args)
    except Exception as e:                              # noqa: BLE001
        JOB["error"] = str(e)
    finally:
        JOB["running"] = False


MAX_WINDOWS = 40   # 单本最多扫 40 窗（约前200章），防整本大书把时长/成本拖爆；够覆盖前期高能段


def _import_worker(paths, channel, top_k):
    """逐本：locate→extract→rewrite（不judge，judge是单独的批量步）→ 落库为待评。"""
    conn = store.connect()
    router = ModelRouter()
    JOB["total"] = len(paths)
    for i, p in enumerate(paths):
        book_id = os.path.splitext(os.path.basename(p))[0]
        text = open(p, encoding="utf-8", errors="ignore").read()
        chapters = textseg.parse_chapters(text)
        if not chapters:
            JOB["msg"] = f"《{book_id}》未识别到章节，跳过"
            JOB["done"] = i + 1
            continue

        def prog(idx, tot, bk=book_id):
            JOB["msg"] = f"《{bk}》滑窗定位 {idx}/{tot} 窗"
        scan = {}
        events = agents.locate(router, book_id, channel, chapters,
                               progress=prog, should_stop=lambda: JOB.get("cancel"),
                               max_windows=MAX_WINDOWS, stats=scan)
        # 落「滑窗事件」文件，供 /events 页面展示
        meta = {"tool": "工具二_滑窗事件标注", "book_title": book_id, "channel_genre": channel,
                "scanned_range": f"前 {min(MAX_WINDOWS, len(textseg.make_windows(chapters)))} 窗（自动导入）",
                "window_params": "5章/窗，重叠1章", "collected_at": datetime.date.today().isoformat(),
                "scan": scan}
        with open(f"事件标注_{book_id}.json", "w", encoding="utf-8") as f:
            json.dump({"_meta": meta, "events": events}, f, ensure_ascii=False, indent=2)
        if JOB.get("cancel"):
            JOB["msg"] = "已停止"
            break
        made = 0
        for k, ev in enumerate(events[:top_k], 1):
            JOB["msg"] = f"《{book_id}》生成文案 {k}/{min(top_k, len(events))}…"
            try:                                          # 单条事件失败只跳过，不崩整本/整批
                pack = agents.extract(router, book_id, channel, ev)
                copy = agents.rewrite(router, channel, book_id, pack)
                res = {"final_copy": copy, "final_judge": None, "status": "待评",
                       "rounds_used": 0, "fewshot_used": []}
                store.record_generation(conn, router, book_id, channel, pack, res)
                made += 1
            except Exception as e:                        # noqa: BLE001
                print(f"   ⚠️ 《{book_id}》事件{k} 生成失败，跳过：{e}")
        if made == 0 and events:
            JOB["msg"] = f"《{book_id}》事件提取均失败，未生成文案"
        JOB["done"] = i + 1


def _judge_worker():
    """给所有 judge_total 为空的文案批量打分。"""
    conn = store.connect()
    router = ModelRouter()
    rows = conn.execute("SELECT material_id, book_id, channel, copy_text, material_pack FROM materials "
                        "WHERE judge_total IS NULL AND copy_text IS NOT NULL").fetchall()
    JOB["total"] = len(rows)
    for i, r in enumerate(rows):
        JOB["msg"] = f"评分《{r['book_id']}》…"
        pack = None
        if r["material_pack"]:                       # 带上素材包 → 一致性硬门槛生效
            try:
                pack = json.loads(r["material_pack"])
            except Exception:                        # noqa: BLE001
                pack = None
        examples = _judge_anchors(conn, r["channel"], pack)
        jr = agents.judge(router, r["copy_text"], material=pack, examples=examples,
                          channel=(r["channel"] or None), book=r["book_id"])
        store.update_judge(conn, r["material_id"], jr)
        JOB["done"] = i + 1


def _judge_anchors(conn, channel, material):
    """judge 的评分参照：高分=few-shot池好范例；低分=人评不通过的真实文案(非盲跑，带四维分+原因)。"""
    high = agents.high_anchors(channel, material)
    lows = conn.execute("""SELECT copy_text,human_total,human_hook,human_infogap,human_breakpoint,
                           human_colloquial,human_reason_tag FROM materials
                           WHERE human_verdict='fail' AND human_total IS NOT NULL
                           ORDER BY human_total LIMIT 2""").fetchall()
    low = [{"text": r["copy_text"], "total": r["human_total"],
            "dims": {"钩子": r["human_hook"], "信息差": r["human_infogap"],
                     "断点": r["human_breakpoint"], "口语": r["human_colloquial"]},
            "why": (r["human_reason_tag"] or "人评不过"), "label": "差"} for r in lows]
    return high + low


def _books_with_events():
    """有滑窗事件文件的书（可再生文案的书）。"""
    out = []
    for p in sorted(glob.glob("事件标注_*.json")):
        out.append(os.path.basename(p)[len("事件标注_"):-len(".json")])
    return out


def _regen_worker(book_id, channel, n):
    """用已存的滑窗事件再生文案（跳过 locate，不重扫书）。优先没用过的事件，用完则出变体。"""
    conn = store.connect()
    router = ModelRouter()
    path = f"事件标注_{book_id}.json"
    if not os.path.exists(path):
        JOB["error"] = f"找不到《{book_id}》的滑窗事件，请先导入这本书"
        return
    data = json.load(open(path, encoding="utf-8"))
    events = data.get("events", [])
    if not events:
        JOB["error"] = f"《{book_id}》没有可用的高能事件"
        return
    channel = channel or data.get("_meta", {}).get("channel_genre") or "男频-通用"
    used = {(r["fragment_window"], r["event_type"])
            for r in conn.execute("SELECT fragment_window,event_type FROM materials WHERE book_id=?", (book_id,))}
    fresh = [e for e in events if (e.get("window"), e.get("event_type")) not in used]
    pool = fresh + events                     # 没用过的优先；用完循环全部出变体
    JOB["total"] = n
    made = 0
    for k in range(n):
        if JOB.get("cancel"):
            break
        ev = pool[k % len(pool)]
        JOB["msg"] = f"《{book_id}》再生文案 {k + 1}/{n}…"
        try:
            pack = agents.extract(router, book_id, channel, ev)
            copy = agents.rewrite(router, channel, book_id, pack)
            res = {"final_copy": copy, "final_judge": None, "status": "待评",
                   "rounds_used": 0, "fewshot_used": []}
            store.record_generation(conn, router, book_id, channel, pack, res)
            made += 1
        except Exception as e:                # noqa: BLE001
            print(f"   ⚠️ 《{book_id}》再生失败，跳过：{e}")
        JOB["done"] = k + 1
    if made == 0:
        JOB["error"] = "再生失败，未产出文案（看终端日志）"


PORT = 8765
HOT_JSON = "webui/data/hot_samples.json"

CSS = """
*{box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;margin:0;background:#faf9f7;color:#2b2b29;font-size:14px;line-height:1.6}
a{color:#1f6feb;text-decoration:none} a:hover{text-decoration:underline}
.wrap{max-width:1200px;margin:0 auto;padding:28px 24px}
.top{display:flex;align-items:baseline;gap:12px;margin-bottom:22px;padding-bottom:16px;border-bottom:1px solid #ebe9e3}
.top h1{font-size:19px;font-weight:600;margin:0;letter-spacing:.2px} .top h1 a{color:#2b2b29}
.crumb{font-size:13px;color:#9a988f}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:18px}
.card{background:#fff;border:1px solid #e8e6e0;border-radius:14px;padding:24px;cursor:pointer;transition:.15s}
.card:hover{border-color:#2b2b29;transform:translateY(-2px);box-shadow:0 6px 20px rgba(0,0,0,.05)}
.card h2{font-size:17px;font-weight:600;margin:0 0 8px} .card p{font-size:13px;color:#7a786f;margin:0;min-height:38px}
.card .n{font-size:30px;font-weight:600;margin-top:14px}
.panel{background:#fff;border:1px solid #e8e6e0;border-radius:14px;padding:16px 20px;margin-bottom:20px}
.row{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.row+.row{margin-top:14px;padding-top:14px;border-top:1px solid #f0eee8}
.fld{font-size:13px;color:#6a685f;display:inline-flex;align-items:center;gap:6px}
input[type=text],input[type=number],input:not([type]),select{font:inherit;border:1px solid #d8d6cf;background:#fff;border-radius:8px;padding:7px 10px;color:#2b2b29}
input:focus,select:focus{outline:none;border-color:#2b2b29}
button{font:inherit;cursor:pointer;border-radius:9px;padding:8px 16px;border:1px solid #d8d6cf;background:#fff;color:#2b2b29;transition:.12s}
button:hover{background:#f3f1ec} button:active{transform:scale(.98)}
button.primary{background:#2b2b29;color:#fff;border-color:#2b2b29} button.primary:hover{background:#454541}
button.p{border-color:#1f7a52;color:#1f7a52} button.p:hover{background:#e9f5ee}
button.f{border-color:#c0392b;color:#c0392b} button.f:hover{background:#fbecea}
.filebtn{display:inline-flex;align-items:center;gap:6px;border:1px solid #d8d6cf;background:#fff;border-radius:9px;padding:8px 14px;cursor:pointer;font-size:13px}
.filebtn:hover{background:#f3f1ec} .filehint{font-size:13px;color:#9a988f}
table{width:100%;border-collapse:collapse;background:#fff;font-size:13px;border:1px solid #e8e6e0;border-radius:12px;overflow:hidden;margin-bottom:6px}
th,td{padding:11px 13px;text-align:left;vertical-align:top;border-bottom:1px solid #f0eee8}
th{background:#f5f3ee;font-weight:600;color:#56544c;font-size:12px;letter-spacing:.3px}
tr:last-child td{border-bottom:none} tbody tr:hover{background:#faf9f7}
td{overflow-wrap:anywhere;word-break:break-word}
td.copy{line-height:1.7;color:#3d3b34}
textarea,input,select{max-width:100%}
details summary{cursor:pointer;color:#1f6feb;list-style:none} details[open] summary{margin-bottom:6px}
.tag{display:inline-block;padding:2px 8px;border-radius:6px;font-size:12px;background:#eef0fb;color:#3730a3;margin:2px 3px 0 0}
.sk{font-family:'SF Mono',Menlo,monospace;font-size:12px;color:#8a4b08;background:#fbf1de;padding:2px 6px;border-radius:5px;line-height:1.9}
.j{font-weight:600} .pass{color:#1f7a52;font-weight:600} .fail{color:#c0392b;font-weight:600}
.badge{display:inline-block;font-size:12px;padding:3px 11px;border-radius:20px;font-weight:500}
.b-todo{background:#fdf0d9;color:#92600e} .b-done{background:#e5f3ea;color:#1f7a52}
.bar{display:flex;gap:10px;align-items:center;margin:14px 0;flex-wrap:wrap}
select{padding:6px 8px}
.hide{display:none} .mut{color:#9a988f}
h2.sec{font-size:15px;font-weight:600;margin:22px 0 10px}
.tabs{display:flex;gap:2px;border-bottom:1px solid #ebe9e3;margin:6px 0 0}
.tab{padding:8px 16px;cursor:pointer;font-size:14px;color:#7a786f;background:none;border:none;border-bottom:2px solid transparent;border-radius:0}
.tab:hover{color:#2b2b29;background:none} .tab.active{color:#2b2b29;font-weight:600;border-bottom-color:#2b2b29}
.tabpane{display:none;padding-top:14px} .tabpane.active{display:block}
.scorerow{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.dimin{display:inline-flex;align-items:center;gap:3px}
input.d{width:46px;padding:5px 4px;text-align:center}
.tot{font-size:15px;font-weight:600;color:#1f7a52;min-width:34px}
.help{background:#fbf7ec;border:1px solid #eadfbf;border-radius:10px;padding:12px 16px;font-size:13px;color:#6a685f;line-height:1.8;margin:0 0 14px}
.help b{color:#8a6d1f;font-weight:600}
.nav{display:flex;gap:2px;flex-wrap:wrap}
.navlink{padding:6px 14px;font-size:14px;color:#7a786f;border-radius:8px;text-decoration:none}
.navlink:hover{background:#f1efe8;color:#2b2b29;text-decoration:none}
.navlink.active{color:#2b2b29;font-weight:600;background:#f1efe8}
"""

_NAV = [("copies", "营销文案"), ("events", "滑窗事件"), ("hot", "爆款样本"), ("vocab", "词表/类型")]


def _page(title, body, active=""):
    links = "".join(
        f'<a href="/{k}" class="navlink{" active" if active == k else ""}">{label}</a>'
        for k, label in _NAV)
    models_active = " active" if active == "models" else ""
    return f"""<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>{CSS}</style></head><body><div class=wrap>
<div class=top><h1><a href="/">小说营销 Agent</a></h1>
<nav class=nav>{links}</nav>
<a href="/models" class="navlink{models_active}" style="margin-left:auto">⚙ 模型配置</a></div>
{body}</div></body></html>"""

def _esc(x):
    return html.escape("" if x is None else str(x))


def page_main():
    try:
        nh = len(json.load(open(HOT_JSON, encoding="utf-8")))
    except FileNotFoundError:
        nh = 0
    conn = store.connect()
    nc = conn.execute("SELECT COUNT(*) c FROM materials").fetchone()["c"]
    todo = conn.execute("SELECT COUNT(*) c FROM materials WHERE human_verdict IS NULL OR human_verdict=''").fetchone()["c"]
    ev_books = _load_events()
    ne, nb = sum(len(b["events"]) for b in ev_books), len(ev_books)
    vv = vocab.load()
    n_vocab = len(vv["hook_types"]) + len(vv["shuang_points"])
    n_cand = len(vv.get("candidates", []))
    cand_tip = f"　·　{n_cand} 个待审" if n_cand else ""
    body = f"""<div class=cards>
  <div class=card onclick="location.href='/vocab'">
    <h2>词表 / 类型</h2><p>钩子·爽点·事件等封闭枚举，可编辑可新增；Agent 运行时实时读取{cand_tip}</p>
    <div class=n>{n_vocab}</div></div>
  <div class=card onclick="location.href='/events'">
    <h2>小说滑窗事件</h2><p>滑窗扫描每本书定位的高能事件：类型 · 强度 · 信息差 · 断点 · 高光原句</p>
    <div class=n>{ne} <span class=mut style="font-size:14px">（{nb} 本书）</span></div></div>
  <div class=card onclick="location.href='/hot'">
    <h2>爆款文案样本</h2><p>市面爆款的原文、结构化拆解、句式骨架、judge 打分</p><div class=n>{nh}</div></div>
  <div class=card onclick="location.href='/copies'">
    <h2>小说营销文案</h2><p>已生成文案：原文链接 · judge 分(可开) · 人评操作；区分已评/待评</p>
    <div class=n>{nc} <span class=mut style="font-size:14px">（待评 {todo}）</span></div></div>
</div>"""
    return _page("管理台", body)


def _load_events():
    """读 事件标注_*.json（工具二滑窗输出），按书聚合，事件按强度降序。"""
    import glob
    books = []
    for path in sorted(glob.glob("事件标注_*.json")):
        try:
            d = json.load(open(path, encoding="utf-8"))
        except Exception:                               # noqa: BLE001
            continue
        meta = d.get("_meta", {}) if isinstance(d, dict) else {}
        evs = []
        if isinstance(d, dict) and d.get("events"):          # 扁平格式（pipeline 导入产出）
            evs = [dict(e) for e in d["events"]]
        for w in (d.get("windows", []) if isinstance(d, dict) else []):   # 分窗格式（早期手工产出）
            for e in w.get("events", []):
                e = dict(e); e.setdefault("window", w.get("window"))
                evs.append(e)
        evs.sort(key=lambda e: e.get("intensity", 0) or 0, reverse=True)
        books.append({"file": os.path.basename(path),
                      "title": meta.get("book_title") or os.path.basename(path),
                      "channel": meta.get("channel_genre", ""),
                      "range": meta.get("scanned_range", ""),
                      "win": meta.get("window_params", ""), "events": evs,
                      "scan": meta.get("scan", {})})
    return books


def page_events():
    books = _load_events()
    sections = []
    for b in books:
        rows = []
        for e in b["events"]:
            it = e.get("intensity", 0) or 0
            color = "#a32d2d" if it >= 5 else ("#854f0b" if it >= 4 else "#5f5e5a")
            quotes = "<br>".join("「" + _esc(q) + "」" for q in (e.get("highlight_quotes") or []))
            chars = "、".join(e.get("characters") or [])
            summ = _esc(e.get("one_line_summary"))
            sub = (f"<div class=mut style=font-size:11px;margin-top:3px>前情：{_esc(e.get('required_context'))}"
                   f" ｜ 角色：{_esc(chars)} ｜ {_esc(e.get('location'))}</div>")
            rows.append(f"""<tr>
              <td>{_esc(e.get('window'))}</td>
              <td><span style="color:{color};font-weight:500">{it}</span></td>
              <td>{_esc(e.get('event_type'))}</td>
              <td class=copy>{summ}{sub}</td>
              <td class=copy>{_esc(e.get('info_gap_potential'))}</td>
              <td class=copy>{_esc(e.get('breakpoint_suggestion'))}</td>
              <td class=copy><details><summary>{len(e.get('highlight_quotes') or [])} 句</summary>{quotes}</details></td>
            </tr>""")
        sc = b.get("scan") or {}
        warn = ""
        if not b["events"] and sc.get("failed", 0) and sc.get("failed") >= sc.get("windows", 0):
            warn = (f"<div class=help style='border-color:#e2b4ad;background:#fbeeec'>"
                    f"⚠ 这本书 {sc.get('windows')} 个窗口<b>全部解析失败</b>，所以 0 个事件——"
                    f"基本是<b>模型没正常返回</b>（不是书的问题）。去「模型配置」把<b>滑窗事件定位</b>换个稳的模型（如 claude-sonnet）再重新导入。"
                    f"<br><span class=mut>失败示例：{_esc(sc.get('sample_error',''))[:160]}</span></div>")
        elif not b["events"] and sc.get("windows"):
            warn = "<div class=help>本次扫描没找到达标的高能事件（可能这几章较平，或可调低强度门槛）。</div>"
        sections.append(
            f"<h2 style=font-size:16px;font-weight:500;margin-top:22px>{_esc(b['title'])} "
            f"<span class=mut style=font-size:13px>· {_esc(b['channel'])} · {_esc(b['range'])} · {_esc(b['win'])} · "
            f"{len(b['events'])}个事件</span></h2>" + warn
            + ("" if not b["events"] else
               "<table><tr><th>窗口</th><th>强度</th><th>事件类型</th><th>一句话事件 / 前情·角色·位置</th>"
               "<th>信息差潜力</th><th>断点建议</th><th>高光原句</th></tr>" + "".join(rows) + "</table>"))
    total = sum(len(b["events"]) for b in books)
    body = f"<div class=bar><span class=crumb>{len(books)} 本书 · 共 {total} 个高能事件（强度降序）</span></div>" + "".join(sections)
    return _page("小说滑窗事件", body, "events")


def page_models():
    cfg = modelcfg.load()
    provs = modelcfg.provider_status(cfg)
    prov_names = list(modelcfg.providers(cfg).keys())
    rows = ""
    for r in modelcfg.step_models(cfg):
        provopts = "".join(f"<option value='{_esc(p)}'{' selected' if p==r['provider'] else ''}>{_esc(p)}</option>" for p in prov_names)
        key = "<span class=pass>key已配</span>" if r["key_set"] else "<span class=fail>缺key</span>"
        rows += f"""<tr data-step="{_esc(r['step'])}">
          <td><b>{_esc(r['label'])}</b><br><span class=mut style=font-size:11px>{_esc(r['step'])} · {_esc(r['profile'])}</span></td>
          <td><select class=mprov>{provopts}</select></td>
          <td><input class=mmodel value="{_esc(r['model'])}" style=width:170px></td>
          <td><input class=mtemp type=number step=0.1 min=0 max=2 value="{r['temperature']}" style=width:62px></td>
          <td>{key}</td>
          <td><button class=primary onclick="saveModel(this)">保存</button></td></tr>"""
    pstat = "".join(
        f"<span class=tag>{_esc(n)} {'✅' if s['key_set'] else '❌'} <span class=mut>{_esc(s['api_key_env'])}</span></span>"
        for n, s in provs.items())
    body = f"""
    <p class=mut style=margin-top:0>每个环节用哪个模型在这里集中配，保存即写回 <code>config/models.yaml</code>，Agent 下次运行生效。每步独立、互不影响。judge 建议选与生成模型不同的家族（防自偏）。</p>
    <table><tr><th width=220>环节</th><th>厂商</th><th>模型</th><th>温度</th><th>API key</th><th>操作</th></tr>{rows}</table>
    <h2 class=sec>厂商接入 & key 状态</h2>
    <p>{pstat}</p>
    <p class=mut>缺 key 的厂商：在终端 <code>export 对应环境变量=你的key</code> 后重启服务即可用。base_url 等在 config/models.yaml 的 providers 段维护。</p>
    <script>
    function saveModel(btn){{ var tr=btn.closest('tr');
      fetch('/api/models',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{
        step:tr.dataset.step, provider:tr.querySelector('.mprov').value,
        model:tr.querySelector('.mmodel').value, temperature:tr.querySelector('.mtemp').value }})}})
      .then(r=>r.json()).then(d=>{{ if(d.error)alert(d.error); else location.reload(); }}); }}
    </script>"""
    return _page("模型配置", body, "models")


def page_vocab():
    v = vocab.load()
    u = vocab.usage_counts()
    cands = v.get("candidates", [])

    cand_html = ""
    if cands:
        rows = "".join(
            f"<tr><td>{_esc(c['name'])}</td><td class=copy>{_esc(c.get('suggestion'))}</td>"
            f"<td class=mut>{_esc(c.get('source'))}</td><td>{c.get('count',1)}</td>"
            f"<td><button class=p onclick=\"vp('promote',{{name:'{_esc(c['name'])}'}})\">转正</button> "
            f"<button class=f onclick=\"vp('dismiss_candidate',{{name:'{_esc(c['name'])}'}})\">忽略</button></td></tr>"
            for c in cands)
        cand_html = (f"<h2 class=sec>待审新类型 <span class=mut style=font-weight:400>（Agent 遇到现有类型套不上、自动提的新类型建议，{len(cands)} 个，等你定）</span></h2>"
                     "<table><tr><th>建议名</th><th>说明</th><th>来源</th><th>出现</th><th>操作</th></tr>"
                     + rows + "</table>")

    # 钩子类型表
    hk = "".join(
        f"""<tr data-name="{_esc(e['name'])}"><td><b>{_esc(e['name'])}</b></td>
          <td><input class=ed data-k=definition value="{_esc(e.get('definition'))}" style=width:100%></td>
          <td><input class=ed data-k=example value="{_esc(e.get('example'))}" style=width:100%></td>
          <td>{u['hook'].get(e['name'],0)}</td>
          <td>{_rowbtns('hook_types', e['name'])}</td></tr>""" for e in v["hook_types"])
    # 爽点↔事件表
    sp = ""
    for e in v["shuang_points"]:
        unaligned = e.get("tool1", True) and not e.get("tool2")
        warn = " <span class=mut title='只用于分析爆款，不用于在小说里定位'>⚠仅分析爆款</span>" if unaligned else ""
        sp += f"""<tr data-name="{_esc(e['name'])}"><td><b>{_esc(e['name'])}</b>{warn}</td>
          <td><input class=ed data-k=definition value="{_esc(e.get('definition'))}" style=width:100%></td>
          <td style=text-align:center><input type=checkbox class=ed data-k=tool1 {'checked' if e.get('tool1',True) else ''}></td>
          <td style=text-align:center><input type=checkbox class=ed data-k=tool2 {'checked' if e.get('tool2') else ''}></td>
          <td>{u['shuang'].get(e['name'],0)}</td>
          <td>{_rowbtns('shuang_points', e['name'])}</td></tr>"""

    chips = lambda kind: "".join(
        f"<span class=tag>{_esc(x)} <a href=# onclick=\"vp('del_list',{{kind:'{kind}',value:'{_esc(x)}'}});return false\" style=color:#c0392b>×</a></span>"
        for x in v[kind])

    body = f"""
    <div class=help>这是 Agent 用的<b>类型词表</b>。你在这里增删改类型和定义，Agent 下次干活就照新词表来，不用改代码、不用找工程。
      <br>「<b>61爆款里出现</b>」= 这个类型在收集的 61 条市面爆款文案里被用到了几次，数字越大说明这个套路越常见、越吃香。
      <br><span class=mut>版本 {v['version']} · 更新 {v['updated_at']}</span></div>
    {cand_html}
    <h2 class=sec>钩子类型 <span class=mut style=font-weight:400>（{len(v['hook_types'])} 个 · 视频开头怎么抓人）</span></h2>
    <table><tr><th width=130>类型</th><th>定义</th><th width=240>示例</th><th width=90 title="61条市面爆款里出现几次">爆款里出现</th><th width=130>操作</th></tr>{hk}</table>
    <div class=row style=margin:10px 0>
      <input id=hk_name placeholder=新钩子名 style=width:120px>
      <input id=hk_def placeholder=定义 style=flex:1;min-width:200px>
      <button class=primary onclick="addHook()">+ 新增钩子类型</button>
    </div>

    <h2 class=sec>爽点 / 高能事件 <span class=mut style=font-weight:400>（{len(v['shuang_points'])} 个 · 故事爽在哪 / 哪段能剪推文）</span></h2>
    <div class=help>同一个类型词，在两件事上都会用到，所以有两个勾：
      <br>· 勾「<b>分析爆款</b>」= 拆解市面爆款文案时，用它当"爽点"标签（这条文案爽在哪）。
      <br>· 勾「<b>定位小说</b>」= 扫描我们自己的小说章节时，按它去找同类"高能事件"（哪一段适合剪成推文）。
      <br>一般两个都勾（两边通用）。像"重生复仇/追妻火葬场"这种偏<b>整篇情感线</b>、不好在单章里指出具体一幕的，就只勾"分析爆款"、不勾"定位小说"（会标 ⚠未对齐）。</div>
    <table><tr><th width=130>类型</th><th>定义</th><th width=84 title="拆解爆款文案时用作爽点标签">分析爆款</th><th width=84 title="扫描小说章节时用来定位高能事件">定位小说</th><th width=90 title="61条市面爆款里出现几次">爆款里出现</th><th width=130>操作</th></tr>{sp}</table>
    <div class=row style=margin:10px 0>
      <input id=sp_name placeholder=新类型名 style=width:120px>
      <input id=sp_def placeholder=定义 style=flex:1;min-width:200px>
      <label class=mut><input type=checkbox id=sp_t1 checked> 分析爆款</label>
      <label class=mut><input type=checkbox id=sp_t2 checked> 定位小说</label>
      <button class=primary onclick="addShuang()">+ 新增类型</button>
    </div>

    <h2 class=sec>频道 <span class=mut style=font-weight:400>（男频 / 女频）</span></h2><div>{chips('channels')}
      <input id=ch_v placeholder=新频道 style=width:100px> <button onclick="vp('add_list',{{kind:'channels',value:document.getElementById('ch_v').value}})">+</button></div>
    <h2 class=sec>"哪里不行"原因标签 <span class=mut style=font-weight:400>（人审文案打低分时，选一个原因；用来教 Agent 评得更准）</span></h2><div>{chips('fail_tags')}
      <input id=ft_v placeholder=新标签 style=width:160px> <button onclick="vp('add_list',{{kind:'fail_tags',value:document.getElementById('ft_v').value}})">+</button></div>
    <h2 class=sec>打分维度 <span class=mut style=font-weight:400>（给文案打分的 4 个维度，与系统绑定，不可改）</span></h2>
    <div>{''.join(f'<span class=tag>{_esc(x)}</span>' for x in v['judge_dims'])} <span class=mut>+ 事实一致性（硬门槛：编造剧情直接毙）</span></div>

    <script>
    function vp(action,obj){{ obj=obj||{{}}; obj.action=action;
      fetch('/api/vocab',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(obj)}})
      .then(r=>r.json()).then(d=>{{ if(d.error)alert(d.error); else location.reload(); }}); }}
    function rowVals(tr){{ var p={{}}; tr.querySelectorAll('.ed').forEach(function(i){{
      p[i.dataset.k]= i.type=='checkbox'? i.checked : i.value; }}); return p; }}
    function saveRow(btn,kind){{ var tr=btn.closest('tr'); vp('update',{{kind:kind,name:tr.dataset.name,patch:rowVals(tr)}}); }}
    function delRow(btn,kind){{ var tr=btn.closest('tr'); if(confirm('删除 '+tr.dataset.name+' ?')) vp('delete',{{kind:kind,name:tr.dataset.name}}); }}
    function addHook(){{ vp('add',{{kind:'hook_types',name:hk_name.value,definition:hk_def.value}}); }}
    function addShuang(){{ vp('add',{{kind:'shuang_points',name:sp_name.value,definition:sp_def.value,tool1:sp_t1.checked,tool2:sp_t2.checked}}); }}
    </script>"""
    return _page("词表 / 类型", body, "vocab")


def _rowbtns(kind, name):
    return (f"<button onclick=\"saveRow(this,'{kind}')\">保存</button> "
            f"<button class=f onclick=\"delRow(this,'{kind}')\">删</button>")


def handle_vocab(p):
    a = p.get("action")
    if a == "add":
        return vocab.add_entry(p["kind"], p)
    if a == "update":
        return vocab.update_entry(p["kind"], p["name"], p.get("patch", {}))
    if a == "delete":
        return vocab.delete_entry(p["kind"], p["name"])
    if a == "add_list":
        return vocab.add_list_value(p["kind"], p.get("value", ""))
    if a == "del_list":
        v = vocab.load()
        v[p["kind"]] = [x for x in v[p["kind"]] if x != p["value"]]
        vocab.save(v); return {"ok": True}
    if a == "promote":
        return vocab.promote_candidate(p["name"])
    if a == "dismiss_candidate":
        return vocab.dismiss_candidate(p["name"])
    return {"error": "未知 action"}


def page_hot():
    data = json.load(open(HOT_JSON, encoding="utf-8"))
    rows = []
    for d in data:
        j = d.get("judge")
        jcell = (f"<span class=j>{j['total']}</span><br><span class=mut>钩{j['dims'][0]} 信{j['dims'][1]} 断{j['dims'][2]} 口{j['dims'][3]}</span>"
                 if j else "<span class=mut>—</span>")
        sp = "".join(f"<span class=tag>{_esc(s)}</span>" for s in (d.get("shuang_points") or []))
        txt = _esc(d["text"])
        rows.append(f"""<tr>
          <td>{d['id']}</td><td>{_esc(d.get('channel_genre'))}<br>{_esc(d.get('hook_type'))}<br>{sp}</td>
          <td class=copy><details><summary>{txt[:60]}…</summary>{txt}</details></td>
          <td><span class=sk>{_esc(d.get('hook_skeleton'))}</span></td>
          <td class=copy>{_esc(d.get('info_gap'))}</td>
          <td class=copy>{_esc(d.get('breakpoint'))}</td>
          <td>{jcell}</td></tr>""")
    body = (f"<div class=bar><span class=crumb>共 {len(data)} 条</span></div>"
            "<table><tr><th>#</th><th>频道/钩子/爽点</th><th>原文</th><th>骨架</th>"
            "<th>信息差(瞒)</th><th>断点</th><th>judge</th></tr>" + "".join(rows) + "</table>")
    return _page("爆款文案样本", body, "hot")


def _regen_book_options(conn):
    return "".join(f"<option value='{_esc(b)}'>{_esc(b)}</option>" for b in _books_with_events())


# 打分四维：键 → (中文名, 大白话解释)
DIM_HELP = [
    ("hook", "钩子强度", "开头第一句能不能一下勾住人"),
    ("infogap", "信息差", "有没有“想知道但没告诉你”的悬念缺口"),
    ("breakpoint", "断点位置", "结尾是不是断在最吊胃口的地方"),
    ("colloquial", "口语化", "是不是像真人口播的大白话"),
]


def _fmt_pack(raw):
    """把素材包 JSON 渲染成可点开的对照块（人评/查捏造用）。"""
    if not raw:
        return "<div class=mut style='font-size:11px;margin-top:4px'>（无素材包，一致性无法核对）</div>"
    try:
        p = json.loads(raw)
    except Exception:                                # noqa: BLE001
        return ""
    lines = []
    for k in ("核心冲突", "钩子事件", "信息差", "必要前情", "断点"):
        if p.get(k):
            lines.append(f"<b>{k}</b>：{_esc(p[k])}")
    hl = p.get("高光原句") or []
    if hl:
        lines.append("<b>高光原句</b>：" + " / ".join("「" + _esc(q) + "」" for q in hl))
    if not lines:
        return ""
    return ("<details style='margin-top:5px'><summary class=mut style='font-size:12px'>"
            "对照素材包（看文案有没有编）</summary>"
            "<div class=mut style='font-size:12px;line-height:1.8;margin-top:4px'>"
            + "<br>".join(lines) + "</div></details>")


_COMMON_CHANNELS = ["男频-通用", "女频-通用", "男频-赘婿", "男频-战神", "男频-都市修仙",
                    "男频-历史穿越", "男频-玄幻", "女频-重生", "女频-虐恋", "女频-甜宠",
                    "女频-宫斗", "女频-年代文", "女频-玄幻女强"]


def _channel_options(conn):
    """下拉选项：常见频道-题材 + 库里已用过的频道，去重。"""
    seen = list(_COMMON_CHANNELS)
    for r in conn.execute("SELECT DISTINCT channel FROM materials WHERE channel IS NOT NULL AND channel!=''"):
        if r["channel"] not in seen:
            seen.append(r["channel"])
    default = "男频-通用"
    return "".join(f"<option value='{_esc(c)}'{' selected' if c == default else ''}>{_esc(c)}</option>"
                   for c in seen)


def page_copies():
    conn = store.connect()
    cols = ("material_id,book_id,event_type,judge_total,judge_hook,judge_infogap,judge_breakpoint,"
            "judge_colloquial,verdict,copy_text,human_verdict,human_reason_tag,judge_agree,"
            "human_hook,human_infogap,human_breakpoint,human_colloquial,human_total,material_pack,"
            "human_note,model_rewrite,edited_from,published_platform,published_date")
    rows_db = conn.execute(f"SELECT {cols} FROM materials ORDER BY (human_verdict IS NOT NULL), book_id").fetchall()
    opts = "".join(f"<option value='{_esc(t)}'>{_esc(t)}</option>" for t in vocab.fail_tags())

    def render(r):
        mid = r["material_id"]
        done = bool(r["human_verdict"])
        badge = "<span class='badge b-done'>已评</span>" if done else "<span class='badge b-todo'>待评</span>"
        link = _book_link(r["book_id"])
        linkhtml = f"<a href='/book?file={urllib.parse.quote(link)}' target=_blank>{_esc(link)}</a>" if link else "<span class=mut>—</span>"
        jt = r["judge_total"]
        jcell = (f"{jt} <span class=mut>钩{r['judge_hook']} 信{r['judge_infogap']} 断{r['judge_breakpoint']} 口{r['judge_colloquial']}</span> "
                 f"<span class='{('pass' if (r['verdict']=='pass') else 'fail')}'>{_esc(r['verdict'])}</span>"
                 if jt is not None else "<span class=mut>未打分</span>")
        full = _esc(r["copy_text"]).replace("\n", "<br>")
        summ = _esc((r["copy_text"] or "").replace("\n", " ")[:70])
        origin = "<span class=tag style='background:#eafaef;color:#1f7a52'>人工改写</span>" if r["model_rewrite"] == "人工改写" else ""
        if done:
            vcls = "pass" if r["human_verdict"] == "pass" else "fail"
            ag = _agree(r["human_verdict"], r["verdict"])      # 实时算，后补 judge 分也准
            agtxt = "judge未打分" if ag == "na" else _esc(ag)
            notetxt = f"<br><span class=mut>理由：{_esc(r['human_note'])}</span>" if r["human_note"] else ""
            act = (f"<b>总分 {r['human_total']}</b> <span class='{vcls}'>{_esc(r['human_verdict'])}</span><br>"
                   f"<span class=mut>钩子{r['human_hook']} · 信息差{r['human_infogap']} · 断点{r['human_breakpoint']} · 口语{r['human_colloquial']}</span> "
                   f"<span class=mut>{_esc(r['human_reason_tag']) or ''}</span>{notetxt}<br>"
                   f"<span class=mut>vs judge：{agtxt}</span>")
        else:
            di = "".join(
                f"<span class=dimin title='{h}'><span class=mut>{label}</span>"
                f"<input type=number class=d data-k={k} min=1 max=10></span>"
                for k, label, h in DIM_HELP)
            act = f"""<div data-mid="{_esc(mid)}">
              <div class=scorerow>{di}<span class=mut>总分</span><b class=tot>—</b></div>
              <div class=scorerow style=margin-top:6px>
                <select class=tagsel><option value=''>原因标签(选填)</option>{opts}</select>
                <label class=mut><input type=checkbox class=fs> 进范本</label></div>
              <input class=note placeholder="理由/具体问题（选填，自由填）" style="width:100%;margin-top:6px">
              <button class=primary style=margin-top:6px onclick="submitScore(this)">提交评分</button></div>"""
        edit = (f"<details data-edit=\"{_esc(mid)}\" style='margin-top:5px'>"
                f"<summary class=mut style='font-size:12px'>✎ 人工改写这条</summary>"
                f"<textarea style='width:100%;min-height:300px;margin-top:4px;font:inherit;font-size:14px;"
                f"border:1px solid #d8d6cf;border-radius:8px;padding:10px;line-height:1.8;resize:vertical'>{_esc(r['copy_text'])}</textarea>"
                f"<button class=primary style='margin-top:4px' onclick=\"editCopy(this)\">保存为人工改写版（新增一条·待评）</button>"
                f"</details>")
        pub = (f"<br><span class=tag style='background:#eef0fb;color:#3730a3'>已投 {_esc(r['published_platform'])} {_esc(r['published_date'])}</span>"
               if r["published_platform"] else "")
        return f"""<tr>
          <td><label style='display:flex;gap:6px'><input type=checkbox class=pub data-mid="{_esc(mid)}">
              <span>{_esc(r['book_id'])}<br>{_esc(r['event_type'])}<br>{badge} {origin}{pub}</span></label></td>
          <td class=mut style=font-size:11px>{_esc(mid)}</td>
          <td>{linkhtml}</td>
          <td class=copy><details><summary>{summ}…</summary>{full}</details>{_fmt_pack(r['material_pack'])}{edit}</td>
          <td class="jcol hide">{jcell}</td>
          <td>{act}</td></tr>"""

    todo = [r for r in rows_db if not r["human_verdict"]]
    done = [r for r in rows_db if r["human_verdict"]]
    tbl_head = ("<table style='table-layout:fixed;width:100%'>"
                "<tr><th style='width:13%'>书/片段/状态</th><th style='width:10%'>素材ID</th>"
                "<th style='width:10%'>原文链接</th><th style='width:38%'>营销文案</th>"
                "<th class='jcol hide' style='width:12%'>judge分</th>"
                "<th style='width:17%'>人评操作</th></tr>")
    n_unscored = sum(1 for r in rows_db if r["judge_total"] is None)
    body = f"""
    <div class=panel>
      <div class=row>
        <button type=button onclick="judgeAll()">批量评分未打分<span class=mut style="margin-left:4px">（{n_unscored} 条）</span></button>
        <button type=button onclick="document.querySelectorAll('.jcol').forEach(e=>e.classList.toggle('hide'))">显示 / 隐藏 judge 分</button>
        <span class=crumb>待评 {len(todo)} · 已评 {len(done)}　·　盲判：judge 分默认隐藏</span>
      </div>
      <div class=tabs>
        <button class="tab active" onclick="showTab(this,'t-import')">导入小说</button>
        <button class=tab onclick="showTab(this,'t-regen')">再生文案</button>
        <button class=tab onclick="showTab(this,'t-pub')">投放登记</button>
      </div>
      <form id=upf class="tabpane active" data-pane=t-import>
        <div class=row>
          <span class=fld>频道<select name=channel style="width:150px">{_channel_options(conn)}</select></span>
          <span class=fld>每本取<input type=number name=topk value=1 min=1 max=5 style="width:56px">条</span>
          <label class=filebtn><i style="font-style:normal">＋</i> 选 txt 文件<input type=file name=files multiple accept=".txt" hidden></label>
          <label class=filebtn><i style="font-style:normal">＋</i> 选文件夹<input type=file name=folder webkitdirectory hidden></label>
          <span class=filehint id=fhint>未选择文件</span>
          <button type=submit class=primary>上传并生成文案</button>
        </div>
      </form>
      <div class=tabpane data-pane=t-regen>
        <div class=row>
          <span class=fld>书<select id=regenbook style="width:210px"><option value=''>选已导入的书…</option>{_regen_book_options(conn)}</select></span>
          <span class=fld>频道<select id=regenchan style="width:150px">{_channel_options(conn)}</select></span>
          <span class=fld>生成<input type=number id=regenn value=1 min=1 max=5 style="width:56px">条</span>
          <button type=button onclick="regen()">再生文案</button>
          <span class=mut>用已有滑窗事件，不重扫书、更快</span>
        </div>
      </div>
      <div class=tabpane data-pane=t-pub>
        <div class=row>
          <span class=fld>平台<select id=pubplat style="width:100px"><option>抖音</option><option>快手</option><option>小红书</option><option>视频号</option></select></span>
          <span class=fld>日期<input type=date id=pubdate value="{datetime.date.today().isoformat()}"></span>
          <button type=button onclick="markPublished()">把勾选的标记为已投放</button>
          <a class=filebtn href="/api/export?kind=delivery">↓ delivery 模板</a>
          <a class=filebtn href="/api/export?kind=book_search">↓ book_search 模板</a>
        </div>
        <div class=mut style="margin-top:8px">勾选左侧文案 → 标记已投放 → 导模板填平台数 → 回灌</div>
      </div>
      <div id=jobbanner class=row style="display:none"></div>
    </div>
    <h2 class=sec>待评 <span class=mut style="font-weight:400">({len(todo)})</span></h2>
    {tbl_head}{''.join(render(r) for r in todo)}</table>
    <h2 class=sec>已评 <span class=mut style="font-weight:400">({len(done)})</span></h2>
    {tbl_head}{''.join(render(r) for r in done)}</table>
    <script>
    document.addEventListener('input',function(e){{
      if(e.target.classList.contains('d')){{
        var box=e.target.closest('[data-mid]'); var s=0,n=0;
        box.querySelectorAll('.d').forEach(function(i){{var v=parseFloat(i.value); if(!isNaN(v)){{s+=v;n++;}}}});
        box.querySelector('.tot').textContent = (n===4)? (s/4).toFixed(2) : '—';
      }}
    }});
    function submitScore(btn){{
      var box=btn.closest('[data-mid]'); var mid=box.dataset.mid; var dims={{}}; var ok=true;
      box.querySelectorAll('.d').forEach(function(i){{var v=parseInt(i.value); if(isNaN(v)||v<1||v>10)ok=false; dims[i.dataset.k]=v;}});
      if(!ok){{ alert('请给钩子/信息差/断点/口语化都打 1-10 的分'); return; }}
      var tag=box.querySelector('.tagsel').value; var fs=box.querySelector('.fs').checked;
      var note=box.querySelector('.note')? box.querySelector('.note').value : '';
      var total=(dims.hook+dims.infogap+dims.breakpoint+dims.colloquial)/4;
      box.querySelector('button.primary').disabled=true;
      box.querySelector('button.primary').textContent = total<7? '提交并自诊断改写中…' : '提交中…';
      var payload=Object.assign({{material_id:mid,fail_reason_tag:tag,to_fewshot:fs,note:note}},dims);
      fetch('/api/review',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(payload)}})
      .then(r=>r.json()).then(d=>{{
        if(d.error){{ alert(d.error); return; }}
        var msg='已记录：总分 <b>'+d.human_total+'</b> '+d.human_verdict+'（vs judge '+d.judge_agree+'）'+(d.promoted?' · 已进范本':'');
        if(d.revised) msg+='<br><span style=color:#1f7a52>↻ 已按你的意见自动改写一版，加入待评，<a href=# onclick="location.reload();return false">刷新查看</a></span>';
        box.innerHTML='<span class=mut>'+msg+'</span>';
      }});
    }}
    function showTab(btn,id){{
      document.querySelectorAll('.tab').forEach(function(t){{t.classList.remove('active');}});
      document.querySelectorAll('.tabpane').forEach(function(p){{p.classList.remove('active');}});
      btn.classList.add('active');
      document.querySelector('[data-pane='+id+']').classList.add('active'); }}
    function markPublished(){{ var mids=[];
      document.querySelectorAll('.pub:checked').forEach(function(c){{ mids.push(c.dataset.mid); }});
      if(!mids.length){{ alert('请先勾选要登记投放的文案'); return; }}
      fetch('/api/publish',{{method:'POST',headers:{{'Content-Type':'application/json'}},
        body:JSON.stringify({{mids:mids, platform:pubplat.value, date:pubdate.value}})}})
      .then(r=>r.json()).then(d=>{{ if(d.error)alert(d.error); else location.reload(); }}); }}
    function editCopy(btn){{ var box=btn.closest('[data-edit]'); var mid=box.dataset.edit;
      var t=box.querySelector('textarea').value;
      if(!t.trim()){{ alert('文案内容为空'); return; }}
      btn.disabled=true; btn.textContent='保存中…';
      fetch('/api/edit_copy',{{method:'POST',headers:{{'Content-Type':'application/json'}},
        body:JSON.stringify({{material_id:mid,new_text:t}})}})
      .then(r=>r.json()).then(d=>{{ if(d.error){{ alert(d.error); btn.disabled=false; }} else location.reload(); }}); }}
    var upf=document.getElementById('upf');
    function cntTxt(){{ var n=0;
      for(var f of upf.files.files) n++;
      for(var f of upf.folder.files) if(f.name.toLowerCase().endsWith('.txt')) n++;
      return n; }}
    function updHint(){{ var n=cntTxt();
      document.getElementById('fhint').textContent = n? ('已选 '+n+' 个 txt') : '未选择文件'; }}
    upf.files.onchange=updHint; upf.folder.onchange=updHint;
    upf.onsubmit=function(e){{e.preventDefault();
      if(cntTxt()===0){{ alert('请先选 txt 文件或文件夹'); return; }}
      var fd=new FormData();
      for(var f of upf.files.files) fd.append('files',f);
      for(var f of upf.folder.files) if(f.name.toLowerCase().endsWith('.txt')) fd.append('files',f);
      fd.append('channel',upf.channel.value); fd.append('topk',upf.topk.value);
      fetch('/api/upload',{{method:'POST',body:fd}}).then(r=>r.json()).then(d=>{{
        if(d.error) alert(d.error); else poll();
      }});
    }};
    function judgeAll(){{ fetch('/api/judge_all',{{method:'POST'}}).then(r=>r.json()).then(d=>{{
      if(d.error) alert(d.error); else poll(); }}); }}
    function regen(){{ var b=document.getElementById('regenbook').value;
      if(!b){{ alert('请先选一本已导入的书'); return; }}
      fetch('/api/regen',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{
        book_id:b, channel:document.getElementById('regenchan').value, n:document.getElementById('regenn').value}})}})
      .then(r=>r.json()).then(d=>{{ if(d.error) alert(d.error); else poll(); }}); }}
    function cancelJob(){{ fetch('/api/cancel',{{method:'POST'}});
      document.getElementById('jobbanner').innerHTML='正在停止…（跑完当前窗口后停下）'; }}
    function ack(go){{ fetch('/api/ack',{{method:'POST'}}).then(function(){{
      if(go=='events') location.href='/events'; else location.reload(); }}); }}
    function poll(){{ fetch('/api/status').then(r=>r.json()).then(d=>{{
      var b=document.getElementById('jobbanner'); b.style.display='flex';
      var KIND={{import:'正在导入生成',regen:'正在再生文案',judge:'正在批量评分'}};
      if(d.running){{ b.style.color='#92600e';
        b.innerHTML=(KIND[d.kind]||'处理中')+'　'+d.done+' / '+d.total+'　'+(d.msg||'')
          +'　<button type=button onclick=cancelJob() style="padding:3px 12px">停止</button>';
        setTimeout(poll,2000); }}
      else if(d.error){{ b.style.color='#c0392b'; b.innerHTML='出错：'+d.error
          +'　<button type=button onclick="ack()" style="padding:3px 12px">知道了</button>'; }}
      else if(d.kind){{ b.style.color='#1f7a52';
        var gen=(d.kind=='import'||d.kind=='regen');
        var head=gen?('✅ '+(d.kind=='import'?'导入':'再生')+(d.msg=='已停止'?'已停止':'完成')+' '+d.done+'/'+d.total+'，已生成待评文案。')
                    :('✅ '+(d.msg=='已停止'?'已停止':'评分完成 '+d.done+'/'+d.total)+'。');
        b.innerHTML=head+' <button type=button onclick="ack()" style="padding:3px 12px">查看营销文案</button>'
          +(d.kind=='import'?' <button type=button onclick="ack(\\'events\\')" style="padding:3px 12px">查看滑窗事件</button>':''); }}
    }}); }}
    poll();
    </script>"""
    return _page("小说营销文案", body, "copies")


def _book_link(book_id):
    import glob
    for f in glob.glob("*.txt"):
        stem = os.path.splitext(f)[0]
        if book_id and (book_id in stem or stem.split("_")[-1] == book_id):
            return f
    return None


def _agree(human_verdict, judge_verdict):
    """人评 vs judge 的一致性。两边都在才有意义；judge 还没分则 na。"""
    if not human_verdict:
        return None
    if not judge_verdict:
        return "na"
    if human_verdict == judge_verdict:
        return "agree"
    if judge_verdict == "fail" and human_verdict == "pass":
        return "误杀"
    if judge_verdict == "pass" and human_verdict == "fail":
        return "漏放"
    return "other"


def handle_review(payload):
    conn = store.connect()
    store.ensure_review_columns(conn)
    mid = payload["material_id"]
    # 四维打分（1-10），总分=均值（与 judge 同口径），verdict 由总分自动判定
    dims = {}
    for k in ("hook", "infogap", "breakpoint", "colloquial"):
        v = payload.get(k)
        if v in (None, ""):
            return {"error": "请给钩子/信息差/断点/口语化四个维度都打 1-10 的分"}
        dims[k] = int(v)
    total = round(sum(dims.values()) / 4, 2)
    mv = "pass" if total >= agents.PASS_THRESHOLD else "fail"
    tag = (payload.get("fail_reason_tag") or "") or None
    note = (str(payload.get("note") or "")).strip() or None
    to_fs = bool(payload.get("to_fewshot"))
    jr = conn.execute("SELECT verdict FROM materials WHERE material_id=?", (mid,)).fetchone()
    agree = _agree(mv, jr["verdict"] if jr else None)
    conn.execute("""UPDATE materials SET human_hook=?, human_infogap=?, human_breakpoint=?,
                    human_colloquial=?, human_total=?, human_verdict=?, human_reason_tag=?, human_note=?,
                    reviewer=?, review_date=?, human_to_fewshot=?, judge_agree=? WHERE material_id=?""",
                 (dims["hook"], dims["infogap"], dims["breakpoint"], dims["colloquial"], total,
                  mv, tag, note, "webui", datetime.date.today().isoformat(),
                  "Y" if to_fs else "N", agree, mid))
    conn.commit()
    promoted = False
    if to_fs and mv == "pass":
        promoted = _promote(conn, mid, fewshot.DEFAULT_POOL)

    # 人评不通过 → 拿"人的诊断"自动 critique 改一版，存为新待评（人在环里，不自动循环）
    revised = None
    if mv == "fail":
        try:
            m = conn.execute("SELECT copy_text,channel,book_id,material_pack FROM materials WHERE material_id=?",
                             (mid,)).fetchone()
            material = json.loads(m["material_pack"]) if m["material_pack"] else None
            cn = {"hook": "钩子强度", "infogap": "信息差", "breakpoint": "断点位置", "colloquial": "口语化"}
            weak = cn[min(dims, key=dims.get)]                       # 人打分最低那一维
            human_result = {
                "weakest_dim": weak,
                "scores": {cn[k]: dims[k] for k in dims},
                "reason": tag or "",
                "fix_hint": note or f"重点提升「{weak}」",            # 自由理由优先当改进建议
            }
            new_copy = agents.improve(ModelRouter(), m["copy_text"], human_result, material,
                                      channel=m["channel"], book=m["book_id"])
            revised = store.record_human_edit(conn, mid, new_copy,
                                              reviewer="critique", model_label="自诊断改写")
        except Exception as e:                                       # noqa: BLE001
            print(f"   ⚠️ 自诊断改写失败（不影响人评已记录）：{e}")
    return {"ok": True, "human_total": total, "human_verdict": mv,
            "judge_agree": agree, "promoted": promoted, "revised": revised}


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path == "/":
                self._send(page_main())
            elif u.path == "/hot":
                self._send(page_hot())
            elif u.path == "/copies":
                self._send(page_copies())
            elif u.path == "/events":
                self._send(page_events())
            elif u.path == "/vocab":
                self._send(page_vocab())
            elif u.path == "/models":
                self._send(page_models())
            elif u.path == "/api/status":
                self._send(json.dumps(JOB), "application/json")
            elif u.path == "/api/export":
                kind = urllib.parse.parse_qs(u.query).get("kind", ["delivery"])[0]
                if kind not in ("delivery", "conversion", "book_search"):
                    self._send("bad kind", code=400)
                else:
                    csv_text = "﻿" + store.export_template(store.connect(), kind)  # BOM 防 Excel 乱码
                    b = csv_text.encode("utf-8")
                    fn_utf8 = urllib.parse.quote(f"{kind}_待回填.csv")  # 中文名走 RFC5987（HTTP头只能ASCII）
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition",
                                     f"attachment; filename={kind}_fill.csv; filename*=UTF-8''{fn_utf8}")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers(); self.wfile.write(b)
            elif u.path == "/book":
                f = urllib.parse.parse_qs(u.query).get("file", [""])[0]
                if f in [x for x in __import__("glob").glob("*.txt")]:
                    self._send(open(f, encoding="utf-8", errors="ignore").read(),
                               "text/plain; charset=utf-8")
                else:
                    self._send("not found", code=404)
            else:
                self._send("not found", code=404)
        except Exception as e:                              # noqa: BLE001
            self._send(f"<pre>error: {html.escape(str(e))}</pre>", code=500)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/review":
                n = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(n) or b"{}")
                self._send(json.dumps(handle_review(payload)), "application/json")
            elif path == "/api/upload":
                self._send(json.dumps(self._handle_upload()), "application/json")
            elif path == "/api/judge_all":
                ok = _start_job("judge", _judge_worker)
                self._send(json.dumps({"ok": ok} if ok else {"error": "已有任务在跑，请稍候"}),
                           "application/json")
            elif path == "/api/publish":
                n = int(self.headers.get("Content-Length", 0))
                p = json.loads(self.rfile.read(n) or b"{}")
                mids = p.get("mids") or []
                if not mids or not p.get("platform") or not p.get("date"):
                    self._send(json.dumps({"error": "缺少选中文案/平台/日期"}), "application/json")
                else:
                    cnt = store.mark_published(store.connect(), mids, p["platform"], p["date"])
                    self._send(json.dumps({"ok": True, "n": cnt}), "application/json")
            elif path == "/api/edit_copy":
                n = int(self.headers.get("Content-Length", 0))
                p = json.loads(self.rfile.read(n) or b"{}")
                new_text = (p.get("new_text") or "").strip()
                if not p.get("material_id") or not new_text:
                    self._send(json.dumps({"error": "缺少原文案或新内容"}), "application/json")
                else:
                    nid = store.record_human_edit(store.connect(), p["material_id"], new_text)
                    self._send(json.dumps({"ok": True, "new_id": nid} if nid
                                          else {"error": "原文案不存在"}), "application/json")
            elif path == "/api/regen":
                n = int(self.headers.get("Content-Length", 0))
                p = json.loads(self.rfile.read(n) or b"{}")
                if not p.get("book_id"):
                    self._send(json.dumps({"error": "请先选一本书"}), "application/json")
                else:
                    ok = _start_job("regen", _regen_worker, p["book_id"],
                                    p.get("channel") or None, int(p.get("n") or 1))
                    self._send(json.dumps({"ok": ok} if ok else {"error": "已有任务在跑，请稍候"}),
                               "application/json")
            elif path == "/api/cancel":
                JOB["cancel"] = True
                self._send(json.dumps({"ok": True}), "application/json")
            elif path == "/api/ack":          # 确认完成状态，清掉横幅
                JOB.update(kind=None, done=0, total=0, msg="", error="", cancel=False)
                self._send(json.dumps({"ok": True}), "application/json")
            elif path == "/api/vocab":
                n = int(self.headers.get("Content-Length", 0))
                self._send(json.dumps(handle_vocab(json.loads(self.rfile.read(n) or b"{}"))),
                           "application/json")
            elif path == "/api/models":
                n = int(self.headers.get("Content-Length", 0))
                p = json.loads(self.rfile.read(n) or b"{}")
                self._send(json.dumps(modelcfg.set_step(
                    p.get("step"), p.get("provider"), p.get("model"), p.get("temperature"))),
                    "application/json")
            else:
                self._send("not found", code=404)
        except Exception as e:                              # noqa: BLE001
            self._send(json.dumps({"error": str(e)}), "application/json", code=500)

    def _handle_upload(self):
        form = cgi.FieldStorage(fp=self.rfile, headers=self.headers,
                                environ={"REQUEST_METHOD": "POST",
                                         "CONTENT_TYPE": self.headers["Content-Type"],
                                         "CONTENT_LENGTH": self.headers["Content-Length"]})
        field = form["files"] if "files" in form else []
        items = field if isinstance(field, list) else [field]
        channel = form.getvalue("channel") or "男频-通用"
        top_k = int(form.getvalue("topk") or 1)
        saved = []
        for it in items:
            name = os.path.basename(getattr(it, "filename", "") or "")
            if not name.lower().endswith(".txt"):
                continue
            data = it.file.read()
            with open(name, "wb") as f:
                f.write(data)
            saved.append(name)
        if not saved:
            return {"error": "没有有效的 .txt 文件"}
        ok = _start_job("import", _import_worker, saved, channel, top_k)
        return {"ok": ok, "saved": saved} if ok else {"error": "已有任务在跑，请稍候"}

    def log_message(self, *a):                              # 静音访问日志
        pass


def main():
    print(f"管理台启动：http://localhost:{PORT}  （Ctrl-C 退出）")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
