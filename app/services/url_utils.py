"""
URL Utilities — URL sanitization, Docker rewriting, and domain blocking.
Extracted from flow_executor_service.py for modularity and testability.
"""
import re
import logging
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Domains to block (ads, tracking, analytics)
BLOCKED_DOMAINS = [
    "smaato.net", "temu.com", "weborama.fr", "rfihub.com",
    "doubleclick.net", "google-analytics.com", "criteo.com",
    "pubmatic.com", "adnxs.com", "rubiconproject.com", "openx.net"
]

# Internal Flow infrastructure hosts and cloud metadata endpoints (Anti-SSRF protection)
INTERNAL_PROTECTED_HOSTS = {
    "db",
    "flow-db",
    "redis",
    "flow-redis",
    "pgbouncer",
    "flow-pgbouncer",
    "license-manager",
    "flow-license-manager",
    "zap",
    "flow-zap",
    "169.254.169.254",
    "metadata.google.internal",
}

# Third-party CDN / font / analytics / widget hosts that must never be spider/active-scanned by DAST
DAST_EXCLUDED_THIRD_PARTY_DOMAINS = (
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "googleapis.com",
    "gstatic.com",
    "googleusercontent.com",
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "recaptcha.net",
    "cdnjs.cloudflare.com",
    "unpkg.com",
    "jsdelivr.net",
    "fontawesome.com",
    "bootstrapcdn.com",
    "cloudflareinsights.com",
    "hotjar.com",
    "clarity.ms",
    "sentry.io",
    "sentry-cdn.com",
    "intercom.io",
    "intercomcdn.com",
    "segment.io",
    "segment.com",
    "mixpanel.com",
    "amplitude.com",
    "fullstory.com",
    "datadoghq.com",
    "newrelic.com",
    "nr-data.net",
    "heap.io",
    "pendo.io",
    "tawk.to",
    "crisp.chat",
    "zendesk.com",
    "facebook.net",
    "facebook.com",
    "linkedin.com",
    "picsum.photos",
)


def sanitize_url_for_docker(url: str) -> str:
    """
    Rewrites localhost URLs to use internal gateway or specific overrides when running inside Docker.
    """
    if not url:
        return url
    from app.config import settings

    # Rule A: User-specified global replacement for localhost
    if settings.TARGET_URL_REPLACEMENT and ("localhost" in url or "127.0.0.1" in url):
        new_url = re.sub(r'(https?://)(localhost|127\.0\.0\.1)', rf'\1{settings.TARGET_URL_REPLACEMENT}', url)
        logger.info(f"      🔧 Rewrote URL (Global Override): {url} -> {new_url}")
        return new_url

    # Rule B: Standard Internal rewrite for Gateway/Nginx
    if "localhost" in url or "127.0.0.1" in url:
        # Keep backend-targeted requests internal
        if ":8000" in url:
            return url.replace("localhost", "127.0.0.1")

        # Otherwise, assume it's the frontend
        gateway = settings.INTERNAL_GATEWAY_URL.rstrip('/')
        new_url = re.sub(r'https?://(localhost|127\.0\.0\.1)(:\d+)?', gateway, url)
        if new_url != url:
            logger.info(f"      🔧 Rewrote URL for Docker: {url} -> {new_url}")
            return new_url

    return url


def is_internal_protected_url(url: str) -> bool:
    """Checks if a URL targets internal Flow infrastructure containers or cloud metadata endpoints (SSRF protection)."""
    if not url:
        return False
    try:
        candidate = url if "://" in url else f"http://{url}"
        parsed = urlparse(candidate)
        hostname = (parsed.hostname or "").strip().lower()
        return hostname in INTERNAL_PROTECTED_HOSTS
    except Exception:
        return False


def is_blocked_domain(url: str) -> bool:
    """Checks if a URL belongs to a blocked domain (ads, tracking, or internal protected SSRF targets)."""
    if not url:
        return False
    if is_internal_protected_url(url):
        return True
    return any(domain in url for domain in BLOCKED_DOMAINS)


def is_dast_excluded_third_party(url: str) -> bool:
    """Checks whether URL hostname matches a third-party CDN, font, analytics, or widget domain."""
    if not url:
        return False
    try:
        candidate = url if "://" in str(url) else f"http://{url}"
        hostname = (urlparse(candidate).hostname or "").strip().lower()
        if not hostname:
            return False
        return any(
            hostname == dom or hostname.endswith(f".{dom}")
            for dom in DAST_EXCLUDED_THIRD_PARTY_DOMAINS
        )
    except Exception:
        return False


def ensure_absolute_url(url: str, base_url: str = None) -> str:
    """
    Ensures the URL is absolute. If it starts with '/', prepends the API base URL.
    """
    if url and url.startswith('/'):
        if not base_url:
            from app.config import settings
            base_url = settings.API_BASE_URL
        base_url = base_url.rstrip('/')
        path = url.lstrip('/')
        return f"{base_url}/{path}"
    return url


def ensure_protocol(url: str) -> str:
    """Ensures URL has a protocol prefix."""
    if url and not url.startswith(('http://', 'https://')):
        return f"http://{url}"
    return url


def rewrite_loopback_for_proxy(url: str, proxy_url: str = None) -> str:
    """
    When routing traffic through a remote/container HTTP proxy (e.g. http://zap:8080),
    replace loopback hosts pointing to the backend (:8000) with 'backend:8000'
    so the proxy container reaches the backend service instead of its own loopback.
    """
    if not url or not proxy_url:
        return url
    try:
        proxy_parsed = urlparse(proxy_url if "://" in str(proxy_url) else f"http://{proxy_url}")
        proxy_host = (proxy_parsed.hostname or "").strip().lower()
        if not proxy_host or proxy_host in {"localhost", "127.0.0.1", "::1"}:
            return url

        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        if host in {"localhost", "127.0.0.1"} and parsed.port == 8000:
            new_url = parsed._replace(netloc="backend:8000").geturl()
            if new_url != url:
                logger.info(f"      🔧 Rewrote loopback backend URL for proxy: {url} -> {new_url}")
            return new_url
    except Exception:
        pass
    return url
