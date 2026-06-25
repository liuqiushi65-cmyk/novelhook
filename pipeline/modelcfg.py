# -*- coding: utf-8 -*-
"""模型路由配置的读写层（config/models.yaml 的访问入口）。

管理台 /models 通过这里集中查看/修改每个环节用的模型；ModelRouter 运行时读同一文件。
每步用独立 profile（m_*），所以改一步不影响其它步。
"""
import os
import yaml
import threading

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "models.yaml")
_LOCK = threading.Lock()

# 步骤友好名（管理台展示）
STEP_LABELS = {
    "decompose": "爆款样本分析（工具一拆解）",
    "locate": "滑窗事件定位（工具二）",
    "extract": "素材包提取",
    "rewrite": "主 Agent · 文案生成",
    "critique": "主 Agent · 自诊断改写",
    "judge": "Judge 评分",
}
_HEADER = ("# 模型路由配置。管理台 /models 可视化编辑本文件；每步独立 profile(m_*)，互不影响。\n"
           "# providers=厂商接入 / profiles=每步模型槽 / steps=步骤→profile / overrides=按频道·书覆盖。\n\n")


def load() -> dict:
    with open(PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def save(cfg: dict) -> None:
    with _LOCK:
        with open(PATH, "w", encoding="utf-8") as f:
            f.write(_HEADER)
            yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False, default_flow_style=False)


def providers(cfg=None) -> dict:
    return (cfg or load()).get("providers", {})


def provider_status(cfg=None) -> dict:
    """每个 provider 的 api key 环境变量是否已设置（决定该模型能否真跑）。"""
    cfg = cfg or load()
    out = {}
    for name, p in cfg.get("providers", {}).items():
        env = p.get("api_key_env", "")
        out[name] = {"api_key_env": env, "key_set": bool(os.environ.get(env))}
    return out


def step_models(cfg=None) -> list:
    """每个步骤当前解析到的 provider/model/温度 + key 是否就绪（管理台主视图）。"""
    cfg = cfg or load()
    profs, provs = cfg.get("profiles", {}), cfg.get("providers", {})
    rows = []
    for step, prof_name in cfg.get("steps", {}).items():
        pf = profs.get(prof_name, {})
        prov = pf.get("provider", "")
        env = provs.get(prov, {}).get("api_key_env", "")
        rows.append({
            "step": step, "label": STEP_LABELS.get(step, step), "profile": prof_name,
            "provider": prov, "model": pf.get("model", ""),
            "temperature": pf.get("temperature", 0.3), "max_tokens": pf.get("max_tokens", 2000),
            "key_env": env, "key_set": bool(os.environ.get(env)),
        })
    return rows


def set_step(step: str, provider=None, model=None, temperature=None, max_tokens=None) -> dict:
    """改某步用的模型（写到该步对应的 m_* profile 上）。"""
    cfg = load()
    if step not in cfg.get("steps", {}):
        return {"error": f"未知步骤 {step}"}
    prof_name = cfg["steps"][step]
    pf = cfg["profiles"].setdefault(prof_name, {})
    if provider is not None:
        if provider not in cfg.get("providers", {}):
            return {"error": f"未知 provider {provider}"}
        pf["provider"] = provider
    if model is not None:
        pf["model"] = model.strip()
    if temperature is not None and temperature != "":
        pf["temperature"] = float(temperature)
    if max_tokens is not None and max_tokens != "":
        pf["max_tokens"] = int(max_tokens)
    save(cfg)
    return {"ok": True, "profile": prof_name, "config": pf}
