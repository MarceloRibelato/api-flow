from fastapi import APIRouter, Depends, HTTPException, Response, Request
from app.schemas.proxy_schemas import ProxyRequest
from app.auth import get_current_user
from app.models.user_models import UserDB
from app.services.url_utils import INTERNAL_PROTECTED_HOSTS
import logging
import httpx
import re
import ipaddress
import socket
import urllib.parse

router = APIRouter(prefix="/proxy", tags=["Proxy"])
logger = logging.getLogger(__name__)

BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "metadata.google.internal",
    "metadata",
    "instance-data",
    "mcp-playwright",
    "flow-mcp-playwright",
}

_QA_LOCAL_HOST_ALIASES = {
    "localhost",
    "127.0.0.1",
    "flow-frontend",
    "host.docker.internal",
}


def _validate_ip_address(ip, hostname: str):
    if ip.is_link_local:
        raise HTTPException(
            status_code=403,
            detail=f"Access to link-local address '{hostname}' is blocked (SSRF Protection)."
        )
    if ip.is_multicast:
        raise HTTPException(
            status_code=403,
            detail=f"Access to multicast address '{hostname}' is blocked (SSRF Protection)."
        )
    if ip.is_unspecified:
        raise HTTPException(
            status_code=403,
            detail=f"Access to unspecified address '{hostname}' is blocked (SSRF Protection)."
        )
    if str(ip) == "169.254.169.254":
        raise HTTPException(
            status_code=403,
            detail="Access to cloud metadata IP (169.254.169.254) is blocked (SSRF Protection)."
        )


def validate_safe_proxy_url(url: str):
    """
    SSRF Mitigation:
    - Enforces HTTP/HTTPS protocol only
    - Blocks internal Flow infrastructure hosts and cloud metadata domains
    - Blocks Link-Local, Multicast, Unspecified, and integer-encoded metadata IPs
    - Resolves DNS hostnames (except local QA aliases) and checks resolved IPs
    """
    if not url or not isinstance(url, str):
        raise HTTPException(status_code=400, detail="Invalid target URL.")

    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise HTTPException(
            status_code=400,
            detail=f"Protocol '{scheme}' is not allowed. Only HTTP and HTTPS are permitted."
        )

    hostname = parsed.hostname
    if not hostname:
        raise HTTPException(status_code=400, detail="Target URL must include a valid host.")

    hostname_lower = hostname.lower().strip()

    if (
        hostname_lower in BLOCKED_METADATA_HOSTS
        or hostname_lower in INTERNAL_PROTECTED_HOSTS
        or "metadata.google" in hostname_lower
        or "169.254.169.254" in hostname_lower
    ):
        raise HTTPException(
            status_code=403,
            detail="Access to internal infrastructure or cloud metadata endpoints is blocked (SSRF Protection)."
        )

    # Check IP literal or decimal/integer encoded IP
    try:
        if hostname_lower.isdigit():
            ip = ipaddress.ip_address(int(hostname_lower))
        else:
            ip = ipaddress.ip_address(hostname_lower)
        _validate_ip_address(ip, hostname)
        return
    except ValueError:
        # Hostname is a domain name, not an IP literal
        pass

    if hostname_lower not in _QA_LOCAL_HOST_ALIASES:
        try:
            addr_infos = socket.getaddrinfo(hostname_lower, None)
            for info in addr_infos:
                resolved_raw = info[4][0].split("%", 1)[0]
                try:
                    resolved_ip = ipaddress.ip_address(resolved_raw)
                except ValueError:
                    continue
                _validate_ip_address(resolved_ip, hostname)
        except OSError:
            # DNS resolution may fail in offline/isolated test environments
            pass


def _rewrite_local_docker_url(raw_url: str) -> str:
    if "localhost:8000" in raw_url or "127.0.0.1:8000" in raw_url:
        return raw_url.replace("localhost:8000", "backend:8000").replace("127.0.0.1:8000", "backend:8000")
    if "/api/" in raw_url and any(h in raw_url for h in ["localhost", "127.0.0.1", "flow-frontend"]):
        api_match = re.search(r'/api/(.*)', raw_url)
        if api_match:
            return f"http://backend:8000/{api_match.group(1)}"
    if "localhost" in raw_url or "127.0.0.1" in raw_url:
        return re.sub(
            r'https?://(localhost|127\.0\.0\.1)(:\d+)?',
            lambda m: f"http://host.docker.internal{m.group(2) if m.group(2) else ''}",
            raw_url,
        )
    if "flow-frontend" in raw_url:
        return raw_url.replace("flow-frontend", "backend:8000")
    return raw_url


@router.post("/")
async def proxy_request(
    req: ProxyRequest,
    request: Request,
    current_user: UserDB = Depends(get_current_user),
):
    # SSRF Protection: Validate target URL before proceeding
    validate_safe_proxy_url(req.url)

    try:
        # Prepare headers
        headers = dict(req.headers or {})
        for key in ('host', 'Host', 'origin', 'Origin', 'referer', 'Referer'):
            headers.pop(key, None)

        target_url = _rewrite_local_docker_url(req.url)
        client = request.app.state.http_client

        json_body = req.body if isinstance(req.body, (dict, list)) else None
        data_body = req.body if req.body and not isinstance(req.body, (dict, list)) else None

        current_method = req.method
        current_params = req.params if req.params and len(req.params) > 0 else None
        logger.info(f"PROXY: {current_method} {req.url} -> {target_url}")

        resp = None
        for _hop in range(6):
            kwargs = {
                "method": current_method,
                "url": target_url,
                "headers": headers,
                "timeout": 30.0,
                "follow_redirects": False,
            }
            if json_body is not None:
                kwargs["json"] = json_body
            elif data_body is not None:
                kwargs["content"] = data_body
            if current_params:
                kwargs["params"] = current_params

            resp = await client.request(**kwargs)
            location = resp.headers.get("location")
            if resp.status_code not in (301, 302, 303, 307, 308) or not location:
                break

            next_url = urllib.parse.urljoin(target_url, location)
            validate_safe_proxy_url(next_url)
            target_url = _rewrite_local_docker_url(next_url)
            current_params = None
            if resp.status_code == 303 or (resp.status_code in (301, 302) and current_method.upper() == "POST"):
                current_method = "GET"
                json_body = None
                data_body = None

        # Filter response headers
        excluded_headers = ['content-encoding', 'content-length', 'transfer-encoding', 'connection']
        resp_headers = {
            k: v for k, v in resp.headers.items()
            if k.lower() not in excluded_headers
        }

        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type", "application/json")
        )

    except HTTPException:
        raise
    except httpx.RequestError as e:
        logger.error(f"Proxy Error: {e}")
        raise HTTPException(status_code=502, detail=f"Proxy Error: {str(e)}")
    except Exception as e:
        logger.error(f"Internal Proxy Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
