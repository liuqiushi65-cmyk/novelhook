# -*- coding: utf-8 -*-
"""模型路由层。

职责：把"步骤名"解析成"具体模型+参数"，统一经 OpenAI 兼容接口调用，
并记录每次调用的 model/provider/usage 供后续归因落库（事实表的 model_id 维）。

用法：
    router = ModelRouter()                       # 默认读 config/models.yaml
    out = router.complete("rewrite", sys, usr)   # 按步骤路由
    print(out.text, out.model, out.usage)
    # 覆盖：router.complete("locate", sys, usr, channel="女频-虐恋", book="8854859_驭房有术")
"""
import os
import json
import time
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List

import yaml
import requests

_DEFAULT_CONFIG = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "models.yaml"
)


@dataclass
class Completion:
    """单次补全结果 + 归因元数据。"""
    text: str
    step: str
    profile: str
    provider: str
    model: str
    usage: Dict[str, Any] = field(default_factory=dict)


class RouterError(RuntimeError):
    pass


class ModelRouter:
    def __init__(self, config_path: str = _DEFAULT_CONFIG):
        self.config_path = config_path
        with open(config_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        self.providers: Dict[str, Any] = cfg.get("providers", {})
        self.profiles: Dict[str, Any] = cfg.get("profiles", {})
        self.steps: Dict[str, str] = cfg.get("steps", {})
        self.overrides: Dict[str, Any] = cfg.get("overrides", {}) or {}
        self.call_log: List[Completion] = []   # 全程调用日志，供归因/对账

    # ---------- 路由解析 ----------
    def resolve(self, step: str, channel: Optional[str] = None,
                book: Optional[str] = None) -> str:
        """返回该步骤最终命中的 profile 名（应用 by_book > by_channel > 默认）。"""
        by_book = (self.overrides.get("by_book") or {}).get(book or "", {})
        if step in by_book:
            return by_book[step]
        by_channel = (self.overrides.get("by_channel") or {}).get(channel or "", {})
        if step in by_channel:
            return by_channel[step]
        if step not in self.steps:
            raise RouterError(f"步骤 '{step}' 未在 config 的 steps 中配置")
        return self.steps[step]

    def _profile(self, name: str) -> Dict[str, Any]:
        if name not in self.profiles:
            raise RouterError(f"profile '{name}' 未在 config 的 profiles 中定义")
        return self.profiles[name]

    def _provider(self, name: str) -> Dict[str, Any]:
        if name not in self.providers:
            raise RouterError(f"provider '{name}' 未在 config 的 providers 中定义")
        return self.providers[name]

    def describe(self) -> Dict[str, Dict[str, Any]]:
        """打印用：每个步骤解析到哪个 profile/provider/model。"""
        out = {}
        for step in self.steps:
            p = self._profile(self.steps[step])
            out[step] = {"profile": self.steps[step],
                         "provider": p["provider"], "model": p["model"]}
        return out

    # ---------- 调用 ----------
    def complete(self, step: str, system: str, user: str,
                 channel: Optional[str] = None, book: Optional[str] = None,
                 retries: int = 3, timeout: int = 120, **param_overrides) -> Completion:
        profile_name = self.resolve(step, channel, book)
        profile = dict(self._profile(profile_name))
        provider_name = profile["provider"]
        provider = self._provider(provider_name)

        api_key = os.environ.get(provider["api_key_env"], "")
        if not api_key:
            raise RouterError(
                f"步骤 '{step}' 用 provider '{provider_name}'，但环境变量 "
                f"{provider['api_key_env']} 未设置。请先 export {provider['api_key_env']}=你的key"
            )

        payload = {
            "model": profile["model"],
            "stream": False,
            "temperature": param_overrides.get("temperature", profile.get("temperature", 0.3)),
            "max_tokens": param_overrides.get("max_tokens", profile.get("max_tokens", 2000)),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        url = provider["base_url"].rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        last_err = None
        for i in range(retries):
            try:
                r = requests.post(url, headers=headers, json=payload, timeout=timeout)
                r.raise_for_status()
                data = r.json()
                d = data.get("data", data)            # apimart 兼容 {data:{choices}} 与 {choices}
                choice = d["choices"][0]
                msg = choice.get("message", {})
                text = (msg.get("content") or "").strip()
                if not text:                          # 推理模型(如 deepseek-v4-pro/r1)正文有时在思考字段
                    text = (msg.get("reasoning_content") or "").strip()
                fr = choice.get("finish_reason")
                if not text:                          # 仍空：多半是 max_tokens 被思考吃光(finish_reason=length)
                    raise RouterError(f"模型返回空 content（finish_reason={fr}）"
                                      + ("，疑似推理模型 max_tokens 不够，换非推理模型(如 deepseek-v3.2)或调大 max_tokens"
                                         if fr == "length" else ""))
                usage = d.get("usage", {}) or data.get("usage", {})
                comp = Completion(text=text, step=step, profile=profile_name,
                                  provider=provider_name, model=profile["model"], usage=usage)
                self.call_log.append(comp)
                return comp
            except Exception as e:                    # noqa: BLE001 —— 网络/解析都重试
                last_err = e
                print(f"   ⚠️ [{step}/{provider_name}:{profile['model']}] "
                      f"调用失败({i+1}/{retries}): {e}")
                time.sleep(3 * (i + 1))
        raise RouterError(f"步骤 '{step}' 多次调用失败：{last_err}")

    # ---------- 归因落库辅助 ----------
    def usage_summary(self) -> Dict[str, Dict[str, int]]:
        """按 provider:model 聚合 token 用量，便于对账成本。"""
        agg: Dict[str, Dict[str, int]] = {}
        for c in self.call_log:
            k = f"{c.provider}:{c.model}"
            a = agg.setdefault(k, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0})
            a["calls"] += 1
            a["prompt_tokens"] += int(c.usage.get("prompt_tokens", 0) or 0)
            a["completion_tokens"] += int(c.usage.get("completion_tokens", 0) or 0)
        return agg
