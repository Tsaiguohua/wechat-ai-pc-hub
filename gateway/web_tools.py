"""全球联网搜索与网页正文提取（Tavily 主引擎 + Bing 兜底 + 严格 SSRF 防护）。"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import os
import re
import socket
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx

_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _TAILSCALE_CGNAT:
        return True
    return False


async def _validate_public_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"仅支持 http/https 网址: {cleaned}")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("网址缺少主机名")

    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith((".local", ".internal", ".ts.net", ".localhost")):
        raise PermissionError(f"SSRF 安全拦截：禁止抓取本地或内网域名 ({host})")

    # 若直接是 IP 字面量
    try:
        ip_lit = ipaddress.ip_address(host)
        if _is_forbidden_ip(ip_lit):
            raise PermissionError(f"SSRF 安全拦截：禁止抓取内网/私有 IP ({host})")
        return cleaned
    except ValueError:
        pass

    # 解析域名所有 IP，全部必须为公网 IP
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"域名解析失败 ({host}): {exc}") from exc

    if not infos:
        raise ValueError(f"域名未返回任何地址 ({host})")

    for info in infos:
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if _is_forbidden_ip(ip_obj):
            raise PermissionError(f"SSRF 安全拦截：域名 {host} 解析到受保护内网地址 ({ip_str})")

    return cleaned


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    text = re.sub(r"<(br|p|div|li|h[1-6]|tr)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


async def _bing_fallback_search(query: str, max_results: int = 4) -> dict[str, Any]:
    url = f"https://cn.bing.com/search?q={quote_plus(query)}&ensearch=0"
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        r = await client.get(url, headers=headers)
    if r.status_code != 200:
        return {"status": "error", "provider": "bing_fallback", "detail": f"Bing HTTP {r.status_code}"}

    items: list[dict[str, str]] = []
    for block in re.findall(r'<li class="b_algo"[^>]*>(.*?)</li>', r.text, flags=re.S | re.I):
        m_link = re.search(r'<h2[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, flags=re.S | re.I)
        if not m_link:
            continue
        href = html.unescape(m_link.group(1))
        title = _strip_html(m_link.group(2))
        m_desc = re.search(r'<div class="b_caption"[^>]*>(.*?)</div>', block, flags=re.S | re.I)
        snippet = _strip_html(m_desc.group(1))[:280] if m_desc else ""
        items.append({"title": title, "url": href, "content": snippet})
        if len(items) >= max_results:
            break

    return {
        "status": "ok",
        "provider": "bing_fallback",
        "query": query,
        "count": len(items),
        "results": items,
    }


async def web_search(args: dict[str, Any]) -> dict[str, Any]:
    query = (args.get("query") or "").strip()
    if not query:
        return {"status": "error", "detail": "query 不能为空"}

    max_results = max(1, min(int(args.get("max_results", 4)), 8))
    topic = (args.get("topic") or "general").strip().lower()
    if topic not in {"general", "news", "finance"}:
        topic = "general"
    days = args.get("days")

    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
    if tavily_key:
        payload: dict[str, Any] = {
            "api_key": tavily_key,
            "query": query,
            "max_results": max_results,
            "topic": topic,
            "search_depth": "basic",
            "include_answer": True,
        }
        if topic == "news" and days is not None:
            payload["days"] = max(1, min(int(days), 30))

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post("https://api.tavily.com/search", json=payload)
            if r.status_code == 200:
                data = r.json()
                results = []
                for item in (data.get("results") or [])[:max_results]:
                    results.append(
                        {
                            "title": (item.get("title") or "").strip(),
                            "url": (item.get("url") or "").strip(),
                            "content": (item.get("content") or "").strip()[:280],
                            "published_date": item.get("published_date"),
                        }
                    )
                return {
                    "status": "ok",
                    "provider": "tavily",
                    "query": query,
                    "answer": (data.get("answer") or "").strip()[:400],
                    "count": len(results),
                    "results": results,
                }
            # 若配额用完或失败，回退必应
            bing_res = await _bing_fallback_search(query, max_results)
            bing_res["tavily_fallback_reason"] = f"HTTP {r.status_code}: {r.text[:160]}"
            return bing_res
        except Exception as exc:
            bing_res = await _bing_fallback_search(query, max_results)
            bing_res["tavily_fallback_reason"] = str(exc)
            return bing_res

    return await _bing_fallback_search(query, max_results)


async def fetch_webpage(args: dict[str, Any]) -> dict[str, Any]:
    raw_url = (args.get("url") or "").strip()
    max_chars = max(500, min(int(args.get("max_chars", 6000)), 15000))
    try:
        clean_url = await _validate_public_url(raw_url)
    except Exception as exc:
        return {"status": "blocked", "detail": str(exc)}

    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
    if tavily_key:
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                r = await client.post(
                    "https://api.tavily.com/extract",
                    json={"api_key": tavily_key, "urls": [clean_url]},
                )
            if r.status_code == 200:
                data = r.json()
                extracted = data.get("results") or []
                if extracted and (extracted[0].get("raw_content") or "").strip():
                    body = extracted[0]["raw_content"].strip()
                    truncated = len(body) > max_chars
                    return {
                        "status": "ok",
                        "provider": "tavily_extract",
                        "url": clean_url,
                        "truncated": truncated,
                        "content": body[:max_chars],
                    }
        except Exception:
            pass

    # 兜底直连拉取并再校验重定向后的最终 URL
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    }
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            r = await client.get(clean_url, headers=headers)
        await _validate_public_url(str(r.url))
        content_type = (r.headers.get("content-type") or "").lower()
        if "text" not in content_type and "json" not in content_type and "xml" not in content_type and "html" not in content_type:
            return {"status": "error", "detail": f"不支持的非文本内容类型: {content_type}"}
        raw_text = r.text[:400000]
        plain = _strip_html(raw_text) if "html" in content_type or "<html" in raw_text[:500].lower() else raw_text
        truncated = len(plain) > max_chars
        return {
            "status": "ok",
            "provider": "direct_fetch",
            "url": str(r.url),
            "truncated": truncated,
            "content": plain[:max_chars],
        }
    except Exception as exc:
        return {"status": "error", "detail": f"网页读取失败: {exc}"}
