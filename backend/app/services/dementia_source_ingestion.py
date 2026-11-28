"""Safe, provenance-preserving ingestion of publisher-owned dementia sources.

Fetched text is always stored as an unreviewed revision. This module never
creates knowledge items, approves content, or makes fetched material available
for Companion retrieval.
"""
from __future__ import annotations

import ipaddress
import socket
from html.parser import HTMLParser
from io import BytesIO
from typing import ClassVar
from urllib.parse import urlparse

import httpx

MAX_SOURCE_BYTES = 10 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 20.0


def _assert_public_dns(host: str) -> None:
    """Fail closed when a publisher hostname resolves to any non-public address."""
    try:
        answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("knowledge_source_host_dns_unavailable") from exc
    addresses = {answer[4][0].split("%", 1)[0] for answer in answers}
    if not addresses:
        raise ValueError("knowledge_source_host_dns_unavailable")
    for value in addresses:
        try:
            address = ipaddress.ip_address(value)
        except ValueError as exc:
            raise ValueError("knowledge_source_host_dns_invalid") from exc
        if not address.is_global:
            raise ValueError("knowledge_source_host_not_public")


class _ReadableHTML(HTMLParser):
    _IGNORED: ClassVar[set[str]] = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form"}
    _BLOCKS: ClassVar[set[str]] = {"p", "div", "article", "section", "h1", "h2", "h3", "h4", "li", "br", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignored_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in self._IGNORED:
            self._ignored_depth += 1
        elif not self._ignored_depth and tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._IGNORED and self._ignored_depth:
            self._ignored_depth -= 1
        elif not self._ignored_depth and tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth and data.strip():
            self.parts.append(data.strip())


def _normalized_host(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("knowledge_source_requires_canonical_https_url")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("knowledge_source_host_not_public")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("knowledge_source_host_not_public")
    return host


def _extract_response(content: bytes, content_type: str) -> tuple[str, str]:
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type in {"application/pdf", "application/x-pdf"}:
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(content), strict=True)
        text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
        method = "publisher_pdf_text"
    elif media_type in {"text/html", "application/xhtml+xml"}:
        parser = _ReadableHTML()
        parser.feed(content.decode("utf-8", errors="replace"))
        parser.close()
        text = "\n".join(parser.parts)
        method = "publisher_html_text"
    elif media_type.startswith("text/"):
        text = content.decode("utf-8", errors="strict")
        method = "publisher_downloaded_text"
    else:
        raise ValueError("unsupported_knowledge_source_content_type")
    normalized = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    if len(normalized) < 200:
        raise ValueError("knowledge_source_extraction_insufficient_text")
    return normalized, method


def fetch_publisher_source(canonical_url: str) -> dict[str, str]:
    """Fetch only the source's registered HTTPS host and extract its text.

    Redirects to a different host, oversized bodies and unsupported content are
    rejected. Returned content is suitable only for an unreviewed revision.
    """
    expected_host = _normalized_host(canonical_url)
    _assert_public_dns(expected_host)
    # Disable ambient proxy configuration and automatic redirects. Each redirect
    # is validated before the next request, and may not leave the registered host.
    with httpx.Client(
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": "SolenOS-Knowledge-Ingestion/1.0 (+https://solenosai.netlify.app)"},
    ) as client:
        current_url = canonical_url
        for _ in range(6):
            current_host = _normalized_host(current_url)
            if current_host != expected_host:
                raise ValueError("knowledge_source_redirected_outside_registered_publisher")
            _assert_public_dns(current_host)
            with client.stream("GET", current_url) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("knowledge_source_redirect_missing_location")
                    from urllib.parse import urljoin
                    current_url = urljoin(current_url, location)
                    continue
                response.raise_for_status()
                final_host = _normalized_host(str(response.url))
                if final_host != expected_host:
                    raise ValueError("knowledge_source_redirected_outside_registered_publisher")
                chunks = []
                total_bytes = 0
                for chunk in response.iter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > MAX_SOURCE_BYTES:
                        raise ValueError("knowledge_source_exceeds_size_limit")
                    chunks.append(chunk)
                content = b"".join(chunks)
                headers = dict(response.headers)
                break
        else:
            raise ValueError("knowledge_source_too_many_redirects")
        text, method = _extract_response(content, headers.get("content-type", ""))
        return {
            "content_text": text,
            "extraction_method": method,
            "source_version": (headers.get("etag") or headers.get("last-modified") or "")[:120],
        }
