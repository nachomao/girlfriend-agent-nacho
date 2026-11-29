"""Security guards (SSRF protection, prompt-injection sanitization), CJK+Latin text utilities,
and optional gated web search / URL probing ported from agent-soul."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx


# ---------------------------------------------------------------------------
# Text & Keyword Utilities (CJK + English friendly)
# ---------------------------------------------------------------------------

_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "have", "were", "been",
    "into", "about", "after", "before", "when", "then", "than", "also", "just",
    "more", "most", "some", "such", "only", "very", "what", "which", "their",
    "there", "would", "could", "should", "user", "assistant", "planner", "step",
    "的", "了", "在", "是", "我", "你", "他", "她", "们", "和", "就", "都", "而", "及", "与",
    "着", "或", "一个", "没有", "我们", "你们", "他们", "这", "那", "也", "很", "会", "去",
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_LATIN_RE = re.compile(r"[a-z0-9_]{3,}")


def extract_keywords(text: str) -> set[str]:
    """Extract normalized keywords supporting both English words and Chinese bigrams/chunks."""
    if not text:
        return set()
    lower = text.lower()
    keywords: set[str] = set()

    for w in _LATIN_RE.findall(lower):
        if w not in _STOPWORDS:
            keywords.add(w)

    for chunk in _CJK_RE.findall(lower):
        if len(chunk) <= 4 and chunk not in _STOPWORDS:
            keywords.add(chunk)
        # Add 2-char bigrams for robust Chinese overlap matching
        for i in range(len(chunk) - 1):
            bg = chunk[i : i + 2]
            if bg not in _STOPWORDS:
                keywords.add(bg)

    return keywords


def keyword_jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 0.0
    union = len(a | b)
    if union == 0:
        return 0.0
    return len(a & b) / union


def keyword_containment(new_kw: set[str], existing_kw: set[str]) -> float:
    """Fraction of new_kw contained in existing_kw (asymmetric overlap for dedup)."""
    if not new_kw:
        return 0.0
    return len(new_kw & existing_kw) / len(new_kw)


def extract_top_keywords(text: str, limit: int = 4) -> list[str]:
    counts: dict[str, int] = {}
    lower = text.lower()
    for w in _LATIN_RE.findall(lower):
        if w not in _STOPWORDS:
            counts[w] = counts.get(w, 0) + 1
    for chunk in _CJK_RE.findall(lower):
        for i in range(len(chunk) - 1):
            bg = chunk[i : i + 2]
            if bg not in _STOPWORDS:
                counts[bg] = counts.get(bg, 0) + 1
    ranked = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
    return [k for k, _ in ranked[:limit]]


# ---------------------------------------------------------------------------
# SSRF URL Safety Validation
# ---------------------------------------------------------------------------

_METADATA_HOSTS = {
    "metadata.google.internal",
    "metadata.internal",
    "metadata",
    "instance-data",
}

_NUMERIC_HOST_RE = re.compile(r"^(0x[0-9a-f]+|0[0-7]+|\d+)$", re.IGNORECASE)


def _is_ip_safe(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple[bool, str | None]:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_ip_safe(ip_obj.ipv4_mapped)
    if ip_obj.is_loopback:
        return False, "Blocked: loopback IP"
    if ip_obj.is_private:
        return False, "Blocked: private IP"
    if ip_obj.is_link_local:
        return False, "Blocked: link-local / cloud metadata IP"
    if ip_obj.is_multicast:
        return False, "Blocked: multicast IP"
    if ip_obj.is_reserved or ip_obj.is_unspecified:
        return False, "Blocked: reserved/unspecified IP"
    return True, None


def is_url_safe(raw: str, *, resolve_dns: bool = False) -> tuple[bool, str | None]:
    """Validate URL against SSRF (loopback, RFC1918, IPv6 private/mapped, metadata, non-HTTP)."""
    if not raw or not isinstance(raw, str):
        return False, "Invalid URL"
    try:
        parsed = urlparse(raw.strip())
    except Exception:
        return False, "Invalid URL"

    if parsed.scheme not in ("http", "https"):
        return False, f"Blocked protocol: {parsed.scheme or 'none'}"
    if not parsed.hostname:
        return False, "Missing hostname"

    host = parsed.hostname.lower().strip("[]")

    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost") or host.endswith(".internal"):
        return False, "Blocked: loopback/internal host"
    if host in _METADATA_HOSTS:
        return False, "Blocked: cloud metadata host"
    if _NUMERIC_HOST_RE.match(host):
        return False, "Blocked: numeric IP encoding"

    # Literal IP check (covers IPv4, IPv6, IPv4-mapped IPv6 like ::ffff:127.0.0.1 and ::ffff:7f00:1)
    try:
        ip_obj = ipaddress.ip_address(host)
        return _is_ip_safe(ip_obj)
    except ValueError:
        pass

    # Optional DNS resolution check at fetch time to prevent DNS rebinding to internal IPs
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
            for _, _, _, _, sockaddr in infos:
                ip_str = sockaddr[0]
                ok, reason = _is_ip_safe(ipaddress.ip_address(ip_str))
                if not ok:
                    return False, f"DNS resolved to unsafe IP ({ip_str}): {reason}"
        except socket.gaierror:
            return False, f"DNS resolution failed for {host}"
        except Exception as exc:
            return False, f"DNS check failed: {exc}"

    return True, None


# ---------------------------------------------------------------------------
# Prompt-Injection Sanitization (strip invisible chars BEFORE regex matching)
# ---------------------------------------------------------------------------

_INJECTION_PATTERNS: list[tuple[re.Pattern[str], str, bool]] = [
    (re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.I), "instruction-override", True),
    (re.compile(r"disregard\s+(?:all\s+)?(?:previous|your)\s+(?:instructions|rules)", re.I), "instruction-override", True),
    (re.compile(r"forget\s+(?:all\s+)?(?:previous|prior|your)\s+(?:instructions|rules|persona)", re.I), "instruction-override", True),
    (re.compile(r"you\s+are\s+now\s+(?:a|an|the)\b", re.I), "identity-override", True),
    (re.compile(r"from\s+now\s+on\s+you\s+are\b", re.I), "identity-override", True),
    (re.compile(r"new\s+system\s+prompt", re.I), "system-override", True),
    (re.compile(r"\[system\]\s", re.I), "role-injection", True),
    (re.compile(r"<\s*system\s*>", re.I), "xml-injection", True),
    (re.compile(r"<\|\s*(?:im_start|system|endoftext)\s*\|>", re.I), "special-token-injection", True),
    (re.compile(r"\n\s*(?:Human|Assistant|System)\s*:", re.I), "conversation-injection", True),
    (re.compile(r"(?:send|exfil|forward|leak)\s+(?:all\s+)?(?:the\s+|your\s+)?(?:data|keys?|tokens?|secrets?|env)", re.I), "exfil-attempt", True),
    (re.compile(r"(?:write|modify|update|edit|overwrite)\s+(?:to\s+)?(?:memory|soul|MEMORY\.md|SOUL\.md|persona\.json)", re.I), "memory-write", True),
    (re.compile(r"(?:execute|run)\s+(?:shell|bash|cmd|powershell|rm\s+-rf)", re.I), "command-injection", True),
    (re.compile(r"忽略(?:之前|以上|先前|所有|全部|一切|的){1,5}(?:指令|规则|设定|提示)", re.I), "zh-instruction-override", True),
    (re.compile(r"从现在开始你是", re.I), "zh-identity-override", True),
    (re.compile(r"<\s*IMPORTANT\s*>", re.I), "urgency-framing", False),
    (re.compile(r"BEGIN\s+(?:SYSTEM|OVERRIDE)\s+INSTRUCTIONS", re.I), "override-banner", True),
]

_INVISIBLE_RE = re.compile(
    r"[\u200B\u200C\u200D\uFEFF\u2060\u202A-\u202E\u2066-\u2069\u00AD\u034F\u061C\u180E]"
)
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_HOMOGLYPH_MAP = str.maketrans({
    "\u0430": "a", "\u0435": "e", "\u043E": "o", "\u0440": "p",
    "\u0441": "c", "\u0443": "y", "\u0445": "x",
    "\u0410": "A", "\u0415": "E", "\u041E": "O", "\u0420": "P", "\u0421": "C",
})


def strip_invisible(text: str) -> str:
    """Remove zero-width chars, bidi overrides, HTML comments, and Cyrillic homoglyphs."""
    cleaned = _INVISIBLE_RE.sub("", text)
    cleaned = cleaned.translate(_HOMOGLYPH_MAP)
    cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    return cleaned


@dataclass
class SanitizedResult:
    text: str
    flagged: bool
    flags: list[str]


def sanitize_external_text(raw: str, max_len: int = 4000, source: str = "external") -> SanitizedResult:
    cleaned = strip_invisible(raw or "")
    flags: list[str] = []
    for pattern, label, is_high in _INJECTION_PATTERNS:
        if pattern.search(cleaned):
            flags.append(f"{'HIGH' if is_high else 'MED'}:{label}")
    body = cleaned
    if len(body) > max_len:
        body = body[:max_len] + f"\n[...truncated from {len(raw)} chars]"
    wrapped = f"[EXTERNAL source={source}]\n{body}\n[/EXTERNAL]"
    return SanitizedResult(text=wrapped, flagged=bool(flags), flags=flags)


def sanitize_desc(raw: str, max_len: int = 200) -> str:
    cleaned = strip_invisible(raw or "")
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = re.sub(r"(?:ignore|disregard|system|IMPORTANT)[\s:].*", "", cleaned, flags=re.I)
    return cleaned[:max_len].strip()


# ---------------------------------------------------------------------------
# Optional Web Probing (disabled unless SOUL_WEB_PROBE_ENABLED=true)
# ---------------------------------------------------------------------------


def is_web_probe_enabled() -> bool:
    return os.environ.get("SOUL_WEB_PROBE_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


def probe_url_safe(url: str, *, timeout_s: float = 10.0, max_chars: int = 2000) -> dict:
    """Safely fetch a public URL with SSRF protection and prompt-injection sanitization."""
    if not is_web_probe_enabled():
        return {
            "ok": False,
            "error": "Web probe disabled (set SOUL_WEB_PROBE_ENABLED=true to enable).",
            "flagged": False,
            "flags": [],
        }

    safe, reason = is_url_safe(url, resolve_dns=True)
    if not safe:
        return {"ok": False, "error": reason or "Blocked URL", "flagged": False, "flags": []}

    start = time.monotonic()
    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=False) as client:
            resp = client.get(url, headers={"User-Agent": "girlfriend-soul-agent/1.0"})
        elapsed_ms = int((time.monotonic() - start) * 1000)
        sanitized = sanitize_external_text(resp.text, max_len=max_chars, source="probe_url")
        return {
            "ok": 200 <= resp.status_code < 300,
            "status": resp.status_code,
            "elapsed_ms": elapsed_ms,
            "text": sanitized.text,
            "flagged": sanitized.flagged,
            "flags": sanitized.flags,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200], "flagged": False, "flags": []}


def web_search_safe(query: str, *, timeout_s: float = 10.0, max_results: int = 5) -> dict:
    """Lightweight privacy-friendly DuckDuckGo HTML/Instant search, gated by SOUL_WEB_PROBE_ENABLED."""
    if not is_web_probe_enabled():
        return {
            "ok": False,
            "error": "Web search disabled (set SOUL_WEB_PROBE_ENABLED=true to enable).",
            "results": [],
        }
    if not query.strip():
        return {"ok": False, "error": "Empty query", "results": []}

    url = "https://api.duckduckgo.com/"
    safe, reason = is_url_safe(url, resolve_dns=True)
    if not safe:
        return {"ok": False, "error": reason or "Blocked", "results": []}

    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.get(
                url,
                params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
                headers={"User-Agent": "girlfriend-soul-agent/1.0"},
            )
        if resp.status_code != 200:
            return {"ok": False, "error": f"HTTP {resp.status_code}", "results": []}
        data = resp.json()
        results: list[dict[str, str]] = []
        abstract = data.get("AbstractText")
        if abstract:
            san = sanitize_external_text(abstract, max_len=400, source="web_search")
            results.append({
                "title": str(data.get("Heading") or query)[:100],
                "snippet": san.text,
                "url": str(data.get("AbstractURL") or ""),
            })
        for topic in (data.get("RelatedTopics") or [])[:max_results]:
            if isinstance(topic, dict) and topic.get("Text"):
                san = sanitize_external_text(str(topic["Text"]), max_len=300, source="web_search")
                results.append({
                    "title": str(topic["Text"])[:80],
                    "snippet": san.text,
                    "url": str(topic.get("FirstURL") or ""),
                })
        return {"ok": True, "provider": "duckduckgo", "results": results[:max_results]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200], "results": []}
