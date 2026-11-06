"""Боевой control-бэкенд — HTTP к OpenAI-совместимому qwen (halogen на gmktec).

Интерфейс .complete(prompt, model) — как у ScriptedBackend, поэтому порты Control/Coder
не меняются (план «граница MVP↔прод»). enable_thinking=False для control-plane (быстрее).
"""
from __future__ import annotations

import json
import urllib.request


def _tc_str(tcs) -> str:
    return "\n[tool_calls] " + json.dumps(tcs, ensure_ascii=False)[:2000] if tcs else ""


class QwenBackend:
    def __init__(self, base_url: str, api_key: str = "x", timeout: int = 1800,
                 think: bool = False, verbose: bool = False):
        self.base = base_url.rstrip("/")
        self.native_tools = True            # qwen умеет нативный function-calling (см. agentloop)
        self.api_key = api_key
        self.timeout = timeout
        self.think = think
        self.verbose = verbose              # --verbose: копим IN/OUT в trace → Runner льёт в audit
        self.calls: list[str] = []          # для паритета со ScriptedBackend (спаи в тестах)
        self.trace: list[dict] = []         # [{model, in, out}] за прогон (при verbose)
        self.usage_total = {"prompt": 0, "cached": 0, "completion": 0, "calls": 0}

    def reset_usage(self):
        self.usage_total = {"prompt": 0, "cached": 0, "completion": 0, "calls": 0}

    def _record(self, model: str, prompt, out: str):
        if self.verbose:
            self.trace.append({"model": model, "in": prompt, "out": out})

    def _post(self, payload: dict) -> dict:
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            self.base + "/chat/completions", data=body, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            d = json.loads(r.read())
        u = d.get("usage") or {}
        det = u.get("prompt_tokens_details") or {}
        self.usage_total["prompt"] += u.get("prompt_tokens", 0) or 0
        self.usage_total["cached"] += det.get("cached_tokens", 0) or u.get("cached_tokens", 0) or 0
        self.usage_total["completion"] += u.get("completion_tokens", 0) or 0
        self.usage_total["calls"] += 1
        return d

    def complete(self, prompt: str, model: str = "qwen", max_tokens: int | None = None) -> str:
        self.calls.append(prompt)
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "chat_template_kwargs": {"enable_thinking": self.think},
        }
        if max_tokens:
            payload["max_tokens"] = max_tokens
        d = self._post(payload)
        out = (((d.get("choices") or [{}])[0]).get("message") or {}).get("content", "") or ""
        self._record(model, prompt, out)
        return out

    def chat(self, messages: list, model: str = "qwen", tools: list | None = None,
             tool_choice: str = "auto", max_tokens: int | None = None) -> dict:
        """Нативный chat с tool-calling. Возвращает assistant-message ({content, tool_calls})."""
        payload = {"model": model, "messages": messages,
                   "chat_template_kwargs": {"enable_thinking": self.think}}
        if max_tokens:
            payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        d = self._post(payload)
        msg = ((d.get("choices") or [{}])[0]).get("message") or {}
        self._record(model, messages, (msg.get("content") or "") + _tc_str(msg.get("tool_calls")))
        return msg
