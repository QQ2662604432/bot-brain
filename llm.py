#!/usr/bin/env python3
"""llm.py — OpenAI 兼容的聊天客户端。只在慢环（规划/重规划）用。

配置来源，优先级从高到低：
  1. 环境变量 BOT_BRAIN_BASE_URL / BOT_BRAIN_API_KEY / BOT_BRAIN_MODEL
  2. ~/.hermes/config.yaml 的 model 段（base_url / api_key / default）
  3. ~/.hermes/.env 里按端点命名的 HERMES_CUSTOM_<host>_<port>_*_API_KEY

凭据只进内存，不打印、不落盘、不进日志。mask() 只给前后 4 位。
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

CONFIG_PATH = os.path.expanduser("~/.hermes/config.yaml")
ENV_PATH = os.path.expanduser("~/.hermes/.env")


class LLMError(RuntimeError):
    pass


def mask(secret: str) -> str:
    if not secret:
        return "<none>"
    return secret[:4] + "***" + secret[-2:] if len(secret) > 8 else "***"


def _read_model_section(path: str = CONFIG_PATH) -> Dict[str, str]:
    """不依赖 PyYAML：只抽 model: 段里的标量。"""
    out: Dict[str, str] = {}
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return out
    in_model = False
    for raw in lines:
        if re.match(r"^model:\s*$", raw):
            in_model = True
            continue
        if in_model:
            if re.match(r"^\S", raw):  # 下一个顶层 key
                break
            m = re.match(r"^\s+(base_url|api_key|default|model):\s*(.+?)\s*$", raw)
            if m:
                val = m.group(2).strip().strip('"').strip("'")
                if not val.startswith("#"):
                    out[m.group(1)] = val
    return out


def _dotenv(path: str = ENV_PATH) -> Dict[str, str]:
    d: Dict[str, str] = {}
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return d


def _key_for_endpoint(dotenv: Dict[str, str], base_url: str) -> Optional[str]:
    m = re.match(r"https?://([^/:]+)(?::(\d+))?", base_url)
    if not m:
        return None
    host = m.group(1).replace(".", "_").replace("-", "_")
    port = m.group(2) or ("443" if base_url.startswith("https") else "80")
    exact = [k for k in dotenv if k.startswith("HERMES_CUSTOM_%s_%s_" % (host, port)) and k.endswith("_API_KEY")]
    if exact:
        return dotenv[exact[0]]
    same_host = [k for k in dotenv if k.startswith("HERMES_CUSTOM_%s_" % host) and k.endswith("_API_KEY")]
    if same_host:
        return dotenv[same_host[0]]
    return None


class LLM:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 120):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    # -- construction -------------------------------------------------------
    @classmethod
    def auto(cls, model: Optional[str] = None) -> "LLM":
        cfg = _read_model_section()
        env = _dotenv()
        base = os.environ.get("BOT_BRAIN_BASE_URL") or cfg.get("base_url") or ""
        key = os.environ.get("BOT_BRAIN_API_KEY") or cfg.get("api_key") or ""
        mdl = model or os.environ.get("BOT_BRAIN_MODEL") or "auto/deepseek-flash"
        if not key:
            key = (_key_for_endpoint(env, base)
                   or env.get("OPENROUTER_API_KEY") or env.get("OPENAI_API_KEY")
                   or os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENAI_API_KEY") or "")
        if not base:
            raise LLMError("没有 base_url（config.yaml model 段或 BOT_BRAIN_BASE_URL）")
        return cls(base, key, mdl)

    # -- call ---------------------------------------------------------------
    def chat(self, messages: List[Dict[str, str]], max_tokens: int = 1400,
             temperature: float = 0.2, retries: int = 2) -> str:
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        data = json.dumps(body).encode()
        last: Optional[Exception] = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(
                self.base_url + "/chat/completions", data=data,
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + self.api_key} if self.api_key
                else {"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    payload = json.loads(r.read().decode())
                self.calls += 1
                usage = payload.get("usage") or {}
                self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.completion_tokens += int(usage.get("completion_tokens") or 0)
                choice = (payload.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                content = msg.get("content")
                if content:
                    return content
                # 推理模型把 token 全花在 reasoning 上时会 content=null
                raise LLMError("空回复 finish=%s reasoning=%d chars" % (
                    choice.get("finish_reason"), len(msg.get("reasoning_content") or "")))
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, LLMError) as e:
                last = e
                if attempt < retries:
                    import time
                    time.sleep(1.5 * (attempt + 1))
        raise LLMError("LLM 调用失败: %s" % last)

    def chat_json(self, system: str, user: str, max_tokens: int = 1400) -> Dict[str, Any]:
        text = self.chat([
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ], max_tokens=max_tokens)
        return extract_json(text)


def extract_json(text: str) -> Dict[str, Any]:
    """从可能带 ``` 围栏 / 前言的回复里抠出第一个 JSON 对象。"""
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    try:
        v = json.loads(t)
        if isinstance(v, dict):
            return v
    except Exception:
        pass
    start = t.find("{")
    while start >= 0:
        depth = 0
        for i in range(start, len(t)):
            if t[i] == "{":
                depth += 1
            elif t[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        v = json.loads(t[start:i + 1])
                        if isinstance(v, dict):
                            return v
                    except Exception:
                        break
        start = t.find("{", start + 1)
    raise LLMError("回复里没有 JSON 对象: %r" % text[:200])


if __name__ == "__main__":
    llm = LLM.auto()
    print("model=%s base=%s key=%s" % (llm.model, llm.base_url, mask(llm.api_key)))
    print(llm.chat([{"role": "user", "content": "只回一个词：ok"}], max_tokens=200))
