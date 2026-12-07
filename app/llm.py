"""OpenAI 兼容的大模型 / 向量接口客户端（支持同步与 SSE 流式调用及精确 Token 用量统计）。"""
import json
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

from .config import settings


class LLMError(RuntimeError):
    pass


async def chat_with_usage(
    messages: List[Dict[str, str]], temperature: float = 0.2, max_tokens: int = 800
) -> Tuple[str, Dict[str, int]]:
    if not settings.llm_enabled or httpx is None:
        raise LLMError("LLM 未配置或未安装 httpx")
    url = f"{settings.llm_base_url}/chat/completions"
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"}
    try:
        async with httpx.AsyncClient(timeout=settings.llm_timeout) as client:
            r = await client.post(url, json=payload, headers=headers)
            r.raise_for_status()
            body: Dict[str, Any] = r.json()
            text = body["choices"][0]["message"]["content"].strip()
            u = body.get("usage") or {}
            usage = {
                "prompt_tokens": int(u.get("prompt_tokens") or 0),
                "completion_tokens": int(u.get("completion_tokens") or 0),
                "cache_hit_tokens": int(u.get("prompt_cache_hit_tokens") or 0),
            }
            return text, usage
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
        raise LLMError(str(e)) from e


async def stream_chat_with_usage(
    messages: List[Dict[str, str]], temperature: float = 0.2, max_tokens: int = 800
) -> AsyncIterator[Tuple[str, Optional[Dict[str, int]]]]:
    """SSE 流式生成文本片段，并在流结束时返回 usage 字典供月度预算熔断器记账。"""
    if not settings.llm_enabled or httpx is None:
        raise LLMError("LLM 未配置或未安装 httpx")
    url = f"{settings.llm_base_url}/chat/completions"
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"}
    usage: Optional[Dict[str, int]] = None
    out_chars = 0
    try:
        async with httpx.AsyncClient(timeout=settings.llm_timeout) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as resp:
                resp.raise_for_status()
                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        pkt = json.loads(data_str)
                    except ValueError:
                        continue
                    u = pkt.get("usage")
                    if u:
                        usage = {
                            "prompt_tokens": int(u.get("prompt_tokens") or 0),
                            "completion_tokens": int(u.get("completion_tokens") or 0),
                            "cache_hit_tokens": int(u.get("prompt_cache_hit_tokens") or 0),
                        }
                    choices = pkt.get("choices") or []
                    if choices:
                        delta = (choices[0].get("delta") or {}).get("content") or ""
                        if delta:
                            out_chars += len(delta)
                            yield delta, None
    except httpx.HTTPError as e:
        raise LLMError(str(e)) from e

    if usage is None:
        est_prompt = sum(len(m.get("content", "")) for m in messages) // 2
        usage = {"prompt_tokens": est_prompt, "completion_tokens": max(out_chars // 2, 1), "cache_hit_tokens": 0}
    yield "", usage


async def chat(messages: List[Dict[str, str]], temperature: float = 0.2, max_tokens: int = 800) -> str:
    text, _ = await chat_with_usage(messages, temperature=temperature, max_tokens=max_tokens)
    return text


async def embed(texts: List[str], batch: int = 16) -> List[List[float]]:
    if not settings.embed_enabled or httpx is None:
        raise LLMError("Embedding 未配置或未安装 httpx")
    url = f"{settings.embed_base_url}/embeddings"
    headers = {"Authorization": f"Bearer {settings.embed_api_key}"}
    out: List[List[float]] = []
    async with httpx.AsyncClient(timeout=settings.llm_timeout) as client:
        for i in range(0, len(texts), batch):
            r = await client.post(url, json={"model": settings.embed_model, "input": texts[i:i + batch]}, headers=headers)
            r.raise_for_status()
            data = sorted(r.json()["data"], key=lambda d: d["index"])
            out.extend(d["embedding"] for d in data)
    return out
