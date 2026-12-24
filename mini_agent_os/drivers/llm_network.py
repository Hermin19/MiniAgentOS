"""Classify transport failures without retaining raw exceptions or credentials."""
import asyncio
import errno
import socket
import ssl
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import httpx
import openai

from mini_agent_os.config import LLMConfig
from mini_agent_os.kernel.ports import NetworkDiagnostic


def _host_port(url: str) -> str:
    parsed = urlsplit(url if "://" in url else "http://" + url)
    host = parsed.hostname
    if not host:
        return "(unknown)"
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{parsed.port}" if parsed.port else host


def network_route(config: LLMConfig) -> tuple[str, str | None]:
    endpoint = urlsplit(config.base_url)
    proxy = config.proxy_url.get_secret_value() if config.proxy_url else None
    if not proxy and config.trust_env and endpoint.hostname and not proxy_bypass(endpoint.hostname):
        proxies = getproxies()
        proxy = proxies.get(endpoint.scheme) or proxies.get("all")
    if proxy:
        parsed = urlsplit(proxy if "://" in proxy else "http://" + proxy)
        proxy = f"{parsed.scheme}://{'***@' if parsed.username is not None else ''}{_host_port(proxy)}"
    return f"{endpoint.scheme}://{_host_port(config.base_url)}", proxy


def causes(error: BaseException) -> list[BaseException]:
    queue = [error]
    seen = set()
    result = []
    while queue:
        item = queue.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        result.append(item)
        queue.extend(e for e in (item.__context__, item.__cause__) if e is not None)
    return result


def diagnose(error: Exception, endpoint: str, proxy: str | None) -> tuple[NetworkDiagnostic, bool]:
    chain = causes(error)
    status = next((e.status_code for e in chain if isinstance(e, openai.APIStatusError)), None)
    codes = {getattr(e, "errno", None) for e in chain} | {getattr(e, "winerror", None) for e in chain}
    if status in (401, 403):
        category, message, retry = "AUTH_ERROR", f"Provider rejected credentials or access (HTTP {status}).", False
    elif status == 429:
        category, message, retry = "RATE_LIMIT", "Provider rate limit reached (HTTP 429).", True
    elif status is not None:
        category, message, retry = "UPSTREAM_HTTP_ERROR", f"Provider returned HTTP {status}.", 500 <= status < 600
    elif any(isinstance(e, ssl.SSLCertVerificationError) for e in chain):
        category, message, retry = "TLS_CERT_ERROR", "TLS certificate verification failed.", False
    elif any(isinstance(e, socket.gaierror) for e in chain):
        category, message, retry = "DNS_ERROR", "Host name resolution failed.", socket.EAI_AGAIN in codes
    elif any(isinstance(e, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException, openai.APITimeoutError))
             for e in chain):
        category, message, retry = "TIMEOUT", "Provider connection or response timed out.", True
    elif any(isinstance(e, httpx.ProxyError) for e in chain) or (
        proxy and any(isinstance(e, (httpx.ConnectError, ssl.SSLError)) for e in chain)
    ):
        category, message, retry = "PROXY_ERROR", "The proxy connection or TLS tunnel failed.", True
    elif errno.ECONNREFUSED in codes or 10061 in codes or any(isinstance(e, ConnectionRefusedError) for e in chain):
        category, message, retry = "CONNECTION_REFUSED", "The remote host refused the connection.", True
    else:
        category, message, retry = "UNKNOWN_NETWORK_ERROR", "The provider connection failed.", True
    # Use controlled messages even for upstream HTTP errors. Their bodies and
    # underlying exception strings can contain arbitrary request data.
    return NetworkDiagnostic(category=category, sanitized_message=message, endpoint=endpoint, proxy_used=proxy), retry
