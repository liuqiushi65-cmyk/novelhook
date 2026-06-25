# -*- coding: utf-8 -*-
"""结构化词表单一数据源（SSOT）的读写层。

config/vocab.json 是唯一权威来源。三方都通过本模块**实时**读取：
  - Agent 运行时（agents.locate 的事件枚举从这里取 → 编辑新增类型即刻生效）
  - 人评（失败标签下拉）
  - 管理台（浏览/编辑/新增）
改词表只改 vocab.json（或经管理台 API），无需改代码、无需重启 Agent。

爽点(tool1)↔事件(tool2)映射：shuang_points 里 tool2=true 的才进 locate 事件枚举。
candidates：Agent 跑出来的"其他+建议"会沉淀到这里，等编辑审核后转正。
"""
import os
import json
import glob
import datetime
import threading

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "vocab.json")
_LOCK = threading.Lock()

KINDS = ("hook_types", "shuang_points")          # 带 name/definition 的枚举（可编辑对象列表）
LIST_KINDS = ("channels", "judge_dims", "fail_tags")   # 纯字符串列表


def load() -> dict:
    with open(PATH, encoding="utf-8") as f:
        return json.load(f)


_DOC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "词表总表.md")


def save(v: dict) -> None:
    v["updated_at"] = datetime.date.today().isoformat()
    with _LOCK:
        with open(PATH, "w", encoding="utf-8") as f:
            json.dump(v, f, ensure_ascii=False, indent=2)
    render_doc(v)        # 单源：每次写 vocab.json 自动重生成人读版词表总表.md


def render_doc(v=None) -> str:
    """从 vocab.json 生成 词表总表.md（人读版，派生产物，勿手改）。"""
    v = v or load()
    L = [f"# 爆款拆解 · 词表总表（自动生成，勿手改）", "",
         f"> 本文件由 `config/vocab.json` 自动生成。**编辑请用管理台 /vocab 或直接改 vocab.json**，保存后本文件会重生成。",
         f"> 运行时口径以 vocab.json 为准。版本 {v['version']} · 更新 {v['updated_at']}", ""]
    L.append("## 一、钩子类型（hook_type，单选）\n")
    L.append("| 枚举值 | 定义 | 示例 |\n|---|---|---|")
    for e in v["hook_types"]:
        L.append(f"| {e['name']} | {e.get('definition','')} | {e.get('example','')} |")
    L.append("\n## 二、爽点 ↔ 事件（爽点=打标·可多选；事件=滑窗定位）\n")
    L.append("| 枚举值 | 定义 | 爽点(tool1) | 事件(tool2) |\n|---|---|:--:|:--:|")
    for e in v["shuang_points"]:
        L.append(f"| {e['name']} | {e.get('definition','')} | {'✅' if e.get('tool1',True) else ''} | {'✅' if e.get('tool2') else ''} |")
    unaligned = [e["name"] for e in v["shuang_points"] if e.get("tool1", True) and not e.get("tool2")]
    if unaligned:
        L.append(f"\n**⚠️ 只在爽点、未对齐到事件**：{' / '.join(unaligned)}（偏整篇情感线，不一定对应单个可定位事件）")
    L.append(f"\n## 三、其他词表\n")
    L.append(f"- 频道：{' / '.join(v['channels'])}")
    L.append(f"- judge 维度：{' / '.join(v['judge_dims'])}（+ 事实一致性，硬门槛）")
    L.append(f"- 人评失败标签：{' / '.join(v['fail_tags'])}")
    if v.get("boundaries"):
        L.append("\n## 四、易混边界\n")
        L += [f"- {b}" for b in v["boundaries"]]
    if v.get("version_history"):
        L.append("\n## 五、版本历史\n")
        L += [f"- {h}" for h in v["version_history"]]
    doc = "\n".join(L) + "\n"
    with open(_DOC, "w", encoding="utf-8") as f:
        f.write(doc)
    return doc


# ---------- 取枚举（供 Agent / 校验实时调用）----------
def hook_names(v=None):
    return [e["name"] for e in (v or load())["hook_types"]]


def shuang_names(v=None):
    return [e["name"] for e in (v or load())["shuang_points"] if e.get("tool1", True)]


def event_types(v=None):
    """工具二/locate 用：只取 tool2=true 的（可定位的单点事件）。"""
    return [e["name"] for e in (v or load())["shuang_points"] if e.get("tool2")]


def fail_tags(v=None):
    return list((v or load())["fail_tags"])


def judge_dims(v=None):
    return list((v or load())["judge_dims"])


def channels(v=None):
    return list((v or load())["channels"])


def locate_event_enum(v=None) -> str:
    """拼成 locate prompt 里的事件枚举串（含 其他）。"""
    return "/".join(event_types(v))


# ---------- 编辑（管理台 API 调用）----------
def add_entry(kind: str, entry: dict) -> dict:
    """新增一个 hook_types / shuang_points 条目（按 name 去重）。"""
    v = load()
    if kind not in KINDS:
        return {"error": f"kind 必须是 {KINDS}"}
    name = (entry.get("name") or "").strip()
    if not name:
        return {"error": "name 不能为空"}
    if any(e["name"] == name for e in v[kind]):
        return {"error": f"“{name}”已存在"}
    rec = {"name": name, "definition": (entry.get("definition") or "").strip()}
    if kind == "hook_types":
        rec["example"] = (entry.get("example") or "").strip()
    else:
        rec["tool1"] = bool(entry.get("tool1", True))
        rec["tool2"] = bool(entry.get("tool2", False))
    # 插在“其他”之前
    idx = next((i for i, e in enumerate(v[kind]) if e["name"] == "其他"), len(v[kind]))
    v[kind].insert(idx, rec)
    save(v)
    return {"ok": True, "entry": rec}


def update_entry(kind: str, name: str, patch: dict) -> dict:
    v = load()
    for e in v.get(kind, []):
        if e["name"] == name:
            for k in ("definition", "example"):
                if k in patch:
                    e[k] = patch[k]
            for k in ("tool1", "tool2"):
                if k in patch:
                    e[k] = bool(patch[k])
            save(v)
            return {"ok": True, "entry": e}
    return {"error": f"未找到 {name}"}


def delete_entry(kind: str, name: str) -> dict:
    v = load()
    if name == "其他":
        return {"error": "“其他”不可删除"}
    before = len(v.get(kind, []))
    v[kind] = [e for e in v.get(kind, []) if e["name"] != name]
    if len(v[kind]) == before:
        return {"error": f"未找到 {name}"}
    save(v)
    return {"ok": True}


def add_list_value(kind: str, value: str) -> dict:
    v = load()
    value = (value or "").strip()
    if kind not in LIST_KINDS:
        return {"error": f"kind 必须是 {LIST_KINDS}"}
    if not value or value in v[kind]:
        return {"error": "为空或已存在"}
    v[kind].append(value)
    save(v)
    return {"ok": True}


# ---------- Agent 候选回流（“其他+建议” → 待审核）----------
def add_candidate(kind: str, name: str, suggestion: str, source: str = "") -> None:
    """Agent 跑出 event_type=其他 且给了命名建议时，沉淀为候选，等编辑审核转正。"""
    if not name:
        return
    v = load()
    cands = v.setdefault("candidates", [])
    for c in cands:
        if c["kind"] == kind and c["name"] == name:
            c["count"] = c.get("count", 1) + 1
            save(v)
            return
    cands.append({"kind": kind, "name": name, "suggestion": suggestion,
                  "source": source, "count": 1, "at": datetime.date.today().isoformat()})
    save(v)


def promote_candidate(name: str) -> dict:
    """把候选转正为正式 shuang_points 条目（默认 tool1=tool2=true）。"""
    v = load()
    cand = next((c for c in v.get("candidates", []) if c["name"] == name), None)
    if not cand:
        return {"error": "未找到候选"}
    res = add_entry(cand.get("kind", "shuang_points"),
                    {"name": name, "definition": cand.get("suggestion", ""), "tool1": True, "tool2": True})
    if res.get("ok"):
        v = load()
        v["candidates"] = [c for c in v["candidates"] if c["name"] != name]
        save(v)
    return res


def dismiss_candidate(name: str) -> dict:
    v = load()
    v["candidates"] = [c for c in v.get("candidates", []) if c["name"] != name]
    save(v)
    return {"ok": True}


# ---------- 与爆款样本相互关联：用量统计 ----------
def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", action="store_true", help="从 vocab.json 重新生成 词表总表.md")
    if ap.parse_args().doc:
        render_doc()
        print(f"✅ 已重生成 {_DOC}")


def usage_counts() -> dict:
    """统计 61 爆款拆解里各 hook_type / 爽点 各出现多少次（管理台展示用）。"""
    hooks, shuang = {}, {}
    for fn in glob.glob("爆款拆解_*.json"):
        try:
            items = json.load(open(fn, encoding="utf-8")).get("items", [])
        except Exception:                               # noqa: BLE001
            continue
        for it in items:
            h = it.get("hook_type")
            if h:
                hooks[h] = hooks.get(h, 0) + 1
            for s in (it.get("shuang_points") or []):
                shuang[s] = shuang.get(s, 0) + 1
    return {"hook": hooks, "shuang": shuang}


if __name__ == "__main__":
    main()
