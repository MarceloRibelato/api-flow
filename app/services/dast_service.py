import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

from app.services.url_utils import (
    is_blocked_domain,
    is_dast_excluded_third_party,
    is_internal_protected_url,
)

logger = logging.getLogger(__name__)

_RISK_ORDER = {
    "High": 0,
    "Medium": 1,
    "Low": 2,
    "Informational": 3,
}

_LOGOUT_PATH_TOKENS = ("logout", "signout", "sign-out", "log-out")

_CWE_OWASP_FALLBACK = {
    "79": "A03:2021 Injection (XSS)",
    "89": "A03:2021 Injection (SQLi)",
    "78": "A03:2021 Injection (OS Command)",
    "94": "A03:2021 Injection (Code Injection)",
    "22": "A01:2021 Broken Access Control (Path Traversal)",
    "284": "A01:2021 Broken Access Control",
    "639": "A01:2021 Broken Access Control (IDOR)",
    "200": "A02:2021 Cryptographic Failures / Sensitive Data Exposure",
    "319": "A02:2021 Cryptographic Failures (Cleartext Transmission)",
    "326": "A02:2021 Cryptographic Failures",
    "327": "A02:2021 Cryptographic Failures",
    "523": "A02:2021 Cryptographic Failures",
    "287": "A07:2021 Identification and Authentication Failures",
    "384": "A07:2021 Identification and Authentication Failures (Session Fixation)",
    "613": "A07:2021 Identification and Authentication Failures",
    "693": "A05:2021 Security Misconfiguration",
    "1021": "A05:2021 Security Misconfiguration (Clickjacking)",
    "614": "A05:2021 Security Misconfiguration (Cookie Secure Flag)",
    "1275": "A05:2021 Security Misconfiguration (SameSite Cookie)",
    "1004": "A05:2021 Security Misconfiguration (Cookie HttpOnly Flag)",
    "16": "A05:2021 Security Misconfiguration",
    "942": "A05:2021 Security Misconfiguration (CORS)",
    "352": "A01:2021 Broken Access Control (CSRF)",
    "918": "A10:2021 Server-Side Request Forgery (SSRF)",
    "502": "A08:2021 Software and Data Integrity Failures",
}


def _get_zap_settings() -> Dict[str, Any]:
    import os

    try:
        from app.config import settings

        return {
            "api_url": getattr(settings, "ZAP_API_URL", "http://zap:8080").rstrip("/"),
            "proxy_url": getattr(settings, "ZAP_PROXY_URL", "http://zap:8080").rstrip("/"),
            "api_key": getattr(settings, "ZAP_API_KEY", "flow_zap_api_key"),
            "passive_wait": int(getattr(settings, "ZAP_PASSIVE_WAIT_SECONDS", 30)),
            "active_timeout": int(getattr(settings, "ZAP_ACTIVE_SCAN_TIMEOUT_SECONDS", 180)),
            "redis_url": getattr(settings, "REDIS_URL", "redis://localhost:6379/0"),
        }
    except ImportError:
        return {
            "api_url": os.getenv("ZAP_API_URL", "http://zap:8080").rstrip("/"),
            "proxy_url": os.getenv("ZAP_PROXY_URL", "http://zap:8080").rstrip("/"),
            "api_key": os.getenv("ZAP_API_KEY", "flow_zap_api_key"),
            "passive_wait": int(os.getenv("ZAP_PASSIVE_WAIT_SECONDS", "30")),
            "active_timeout": int(os.getenv("ZAP_ACTIVE_SCAN_TIMEOUT_SECONDS", "180")),
            "redis_url": os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        }


def _get_redis_client():
    import redis

    cfg = _get_zap_settings()
    return redis.from_url(cfg["redis_url"], decode_responses=True)


def _normalize_origin(url: str) -> Optional[str]:
    if not url:
        return None
    raw = str(url).strip()
    if "://" not in raw:
        raw = f"http://{raw}"
    try:
        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return None
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        if (scheme == "http" and netloc.endswith(":80")) or (scheme == "https" and netloc.endswith(":443")):
            netloc = netloc.rsplit(":", 1)[0]
        origin = f"{scheme}://{netloc}"
        if is_internal_protected_url(origin) or is_blocked_domain(origin) or is_dast_excluded_third_party(origin):
            return None
        return origin
    except Exception:
        return None


def _normalize_risk(raw_risk: Any) -> str:
    val = str(raw_risk or "Informational").strip().lower()
    if val in ("high", "critical", "3"):
        return "High"
    if val in ("medium", "moderate", "2"):
        return "Medium"
    if val in ("low", "1"):
        return "Low"
    return "Informational"


def compute_effective_step_timeout(base_timeout_ms: int, step_type: str, proxy_enabled: bool) -> int:
    """Ensure ZAP-proxied browser/step timeouts accommodate MITM TLS + proxy overhead."""
    if not proxy_enabled:
        return base_timeout_ms
    if str(step_type or "").lower() == "browser":
        return max(base_timeout_ms, 30000)
    return max(base_timeout_ms, 15000)


class DastService:
    """Wrapper around OWASP ZAP daemon REST API and per-schedule DAST scan persistence."""

    @staticmethod
    def store_dast_options(schedule_id: int, enabled: bool, mode: str = "passive") -> None:
        normalized_mode = "active" if str(mode).lower() == "active" else "passive"
        try:
            rc = _get_redis_client()
            rc.set(
                f"dast_exec_opts:{schedule_id}",
                json.dumps({"enabled": bool(enabled), "mode": normalized_mode}),
                ex=3600,
            )
        except Exception as err:
            logger.warning(f"🛡️ [DAST] Failed to store options in Redis for schedule {schedule_id}: {err}")

    @staticmethod
    def get_dast_options(schedule_id: Optional[int], db=None, schedule=None) -> Dict[str, Any]:
        if schedule is not None and bool(getattr(schedule, "dast_enabled", False)):
            return {
                "enabled": True,
                "mode": "active" if str(getattr(schedule, "dast_mode", "") or "").lower() == "active" else "passive",
            }
        if not schedule_id:
            return {"enabled": False, "mode": "passive"}
        try:
            rc = _get_redis_client()
            raw = rc.get(f"dast_exec_opts:{schedule_id}")
            if raw:
                data = json.loads(raw)
                return {
                    "enabled": bool(data.get("enabled", False)),
                    "mode": "active" if data.get("mode") == "active" else "passive",
                }
        except Exception as err:
            logger.debug(f"🛡️ [DAST] Could not read Redis options for schedule {schedule_id}: {err}")
        if db is not None:
            try:
                from app.models.schedule_models import ScheduleModel
                row = db.query(ScheduleModel).filter(ScheduleModel.id == schedule_id).first()
                if row is not None and bool(getattr(row, "dast_enabled", False)):
                    return {
                        "enabled": True,
                        "mode": "active" if str(getattr(row, "dast_mode", "") or "").lower() == "active" else "passive",
                    }
            except Exception as db_err:
                logger.debug(f"🛡️ [DAST] Could not read DB schedule options for schedule {schedule_id}: {db_err}")
        return {"enabled": False, "mode": "passive"}

    @staticmethod
    def serialize_scan_summary(scan) -> Optional[Dict[str, Any]]:
        if scan is None:
            return None
        return {
            "id": getattr(scan, "id", None),
            "mode": getattr(scan, "mode", "passive"),
            "status": getattr(scan, "status", "completed"),
            "high_count": int(getattr(scan, "high_count", 0) or 0),
            "medium_count": int(getattr(scan, "medium_count", 0) or 0),
            "low_count": int(getattr(scan, "low_count", 0) or 0),
            "info_count": int(getattr(scan, "info_count", 0) or 0),
            "total_alerts": int(getattr(scan, "total_alerts", 0) or 0),
            "scan_metrics": getattr(scan, "scan_metrics", None) or {},
        }

    @staticmethod
    def compute_ci_execution_status(
        schedule_status: Optional[str],
        last_run_status: Optional[str],
        total_steps: int,
        failed_steps: int,
        dast_live_status: Optional[Dict[str, Any]] = None,
    ) -> str:
        sched_st = str(schedule_status or "").lower()
        last_st = str(last_run_status or "").lower()
        if sched_st == "cancelled" or last_st == "cancelled":
            return "cancelled"
        if dast_live_status and isinstance(dast_live_status, dict) and dast_live_status.get("phase"):
            return "running"
        if sched_st in ("running", "pending", "queued"):
            return "running"
        raw_status = last_st or sched_st or "running"
        if raw_status in ("running", "pending", "queued"):
            return "running"
        if raw_status in ("failed", "error", "failure") or (total_steps > 0 and failed_steps > 0):
            return "failed"
        if raw_status in ("success", "passed", "completed") or (total_steps > 0 and failed_steps == 0 and raw_status != "active"):
            return "passed"
        return "running"

    @staticmethod
    def record_target_origin(schedule_id: Optional[int], url: str) -> Optional[str]:
        if not schedule_id or not url:
            return None
        origin = _normalize_origin(url)
        if not origin:
            return None
        try:
            rc = _get_redis_client()
            key = f"dast_targets:{schedule_id}"
            rc.sadd(key, origin)
            rc.expire(key, 3600)
        except Exception as err:
            logger.debug(f"🛡️ [DAST] Could not record target origin {origin}: {err}")
        return origin

    @staticmethod
    def get_target_origins(schedule_id: Optional[int]) -> List[str]:
        if not schedule_id:
            return []
        try:
            rc = _get_redis_client()
            members = rc.smembers(f"dast_targets:{schedule_id}") or set()
            return sorted([m for m in members if _normalize_origin(m)])
        except Exception as err:
            logger.debug(f"🛡️ [DAST] Could not list target origins for schedule {schedule_id}: {err}")
            return []

    @staticmethod
    def _is_schedule_cancelled(schedule_id: Optional[int]) -> bool:
        if not schedule_id:
            return False
        try:
            rc = _get_redis_client()
            return bool(rc.get(f"exec_cancel:{schedule_id}"))
        except Exception:
            return False

    @staticmethod
    def prepare_session(schedule_id: Optional[int]) -> bool:
        """Isolate per-run ZAP alerts when no other DAST scan is concurrently active."""
        if not schedule_id:
            return False
        try:
            rc = _get_redis_client()
            active_key = "dast_active_scans"
            rc.sadd(active_key, str(schedule_id))
            rc.expire(active_key, 3600)
            active_count = int(rc.scard(active_key) or 0)
            if active_count <= 1:
                cfg = _get_zap_settings()
                try:
                    resp = requests.get(
                        f"{cfg['api_url']}/JSON/core/action/newSession/",
                        params={
                            "name": f"flow_sched_{schedule_id}_{int(time.time())}",
                            "overwrite": "true",
                            "apikey": cfg["api_key"],
                        },
                        timeout=10.0,
                    )
                    resp.raise_for_status()
                except Exception as new_sess_err:
                    logger.warning(f"🛡️ [DAST] ZAP newSession failed for schedule {schedule_id}, falling back to deleteAllAlerts: {new_sess_err}")
                    resp = requests.get(
                        f"{cfg['api_url']}/JSON/core/action/deleteAllAlerts/",
                        params={"apikey": cfg["api_key"]},
                        timeout=5.0,
                    )
                    resp.raise_for_status()
                rc.set(f"dast_session_cleared:{schedule_id}", "1", ex=3600)
                logger.info(f"🛡️ [DAST] Started clean isolated ZAP session for schedule {schedule_id}")
                return True
            logger.info(f"🛡️ [DAST] Skipping ZAP deleteAllAlerts: {active_count} concurrent DAST scans active")
            return False
        except Exception as err:
            logger.warning(f"🛡️ [DAST] Session isolation warning for schedule {schedule_id}: {err}")
            return False

    @staticmethod
    def set_live_status(
        schedule_id: Optional[int],
        phase: str,
        mode: str = "passive",
        progress: int = 0,
        target: Optional[str] = None,
        urls_found: Optional[int] = None,
    ) -> None:
        if not schedule_id:
            return
        try:
            rc = _get_redis_client()
            payload = {
                "phase": str(phase),
                "mode": "active" if str(mode).lower() == "active" else "passive",
                "progress": max(0, min(100, int(progress or 0))),
                "target": target,
                "urls_found": urls_found,
                "updated_at": datetime.utcnow().isoformat(),
            }
            rc.set(f"dast_progress:{schedule_id}", json.dumps(payload), ex=3600)
        except Exception as err:
            logger.debug(f"🛡️ [DAST] Live status write warning for schedule {schedule_id}: {err}")

    @staticmethod
    def get_live_status(schedule_id: Optional[int]) -> Optional[Dict[str, Any]]:
        if not schedule_id:
            return None
        try:
            rc = _get_redis_client()
            raw = rc.get(f"dast_progress:{schedule_id}")
            if not raw:
                return None
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def clear_live_status(schedule_id: Optional[int]) -> None:
        if not schedule_id:
            return
        try:
            rc = _get_redis_client()
            rc.delete(f"dast_progress:{schedule_id}")
        except Exception:
            pass

    @staticmethod
    def release_session(schedule_id: Optional[int]) -> None:
        if not schedule_id:
            return
        try:
            rc = _get_redis_client()
            rc.srem("dast_active_scans", str(schedule_id))
            rc.delete(
                f"dast_auth:{schedule_id}",
                f"dast_session_cleared:{schedule_id}",
                f"dast_progress:{schedule_id}",
                f"dast_targets:{schedule_id}",
            )
        except Exception as err:
            logger.debug(f"🛡️ [DAST] Session release warning for schedule {schedule_id}: {err}")

    @staticmethod
    def was_session_cleared(schedule_id: Optional[int]) -> bool:
        if not schedule_id:
            return False
        try:
            rc = _get_redis_client()
            return bool(rc.get(f"dast_session_cleared:{schedule_id}"))
        except Exception:
            return False

    @staticmethod
    def is_logout_url(url: str) -> bool:
        if not url:
            return False
        try:
            path_lower = (urlparse(str(url)).path or "").lower()
            return any(tok in path_lower for tok in _LOGOUT_PATH_TOKENS)
        except Exception:
            return False

    @staticmethod
    def record_auth_headers(schedule_id: Optional[int], url_or_origin: str, headers: Optional[Dict[str, Any]]) -> bool:
        """Persist non-empty Cookie/Authorization headers per origin in Redis (never logged)."""
        if not schedule_id or not url_or_origin or not isinstance(headers, dict):
            return False
        if DastService.is_logout_url(url_or_origin):
            return False
        origin = _normalize_origin(url_or_origin)
        if not origin:
            return False

        extracted: Dict[str, str] = {}
        for k, v in headers.items():
            if not k or v is None:
                continue
            kl = str(k).strip().lower()
            val = str(v).strip()
            if not val:
                continue
            if kl == "authorization":
                extracted["Authorization"] = val
            elif kl == "cookie":
                extracted["Cookie"] = val

        if not extracted:
            return False

        try:
            rc = _get_redis_client()
            key = f"dast_auth:{schedule_id}"
            existing_raw = rc.hget(key, origin)
            merged: Dict[str, str] = {}
            if existing_raw:
                try:
                    parsed_existing = json.loads(existing_raw)
                    if isinstance(parsed_existing, dict):
                        merged.update({str(ek): str(ev) for ek, ev in parsed_existing.items() if ev})
                except Exception:
                    pass
            merged.update(extracted)
            rc.hset(key, origin, json.dumps(merged))
            rc.expire(key, 3600)
            return True
        except Exception as err:
            logger.debug(f"🛡️ [DAST] Could not record auth headers for schedule {schedule_id}: {err}")
            return False

    @staticmethod
    def get_auth_headers(schedule_id: Optional[int]) -> Dict[str, Dict[str, str]]:
        if not schedule_id:
            return {}
        try:
            rc = _get_redis_client()
            raw_map = rc.hgetall(f"dast_auth:{schedule_id}") or {}
            out: Dict[str, Dict[str, str]] = {}
            for origin, payload in raw_map.items():
                norm_origin = _normalize_origin(origin)
                if not norm_origin or not payload:
                    continue
                try:
                    hdrs = json.loads(payload)
                    if isinstance(hdrs, dict):
                        clean_hdrs = {
                            str(k): str(v)
                            for k, v in hdrs.items()
                            if k in ("Authorization", "Cookie") and v
                        }
                        if clean_hdrs:
                            out[norm_origin] = clean_hdrs
                except Exception:
                    continue
            return out
        except Exception as err:
            logger.debug(f"🛡️ [DAST] Could not load auth headers for schedule {schedule_id}: {err}")
            return {}

    @staticmethod
    def _add_replacer_rule(
        description: str,
        header_name: str,
        header_value: str,
        url_regex: Optional[str] = None,
    ) -> bool:
        if not description or not header_name or not header_value:
            return False
        cfg = _get_zap_settings()
        params: Dict[str, Any] = {
            "description": description,
            "enabled": "true",
            "matchType": "REQ_HEADER",
            "matchRegex": "false",
            "matchString": header_name,
            "replacement": header_value,
            "initiators": "1,2,3,4,5,6,7,8,9,10",
            "apikey": cfg["api_key"],
        }
        if url_regex:
            params["url"] = url_regex
        try:
            resp = requests.get(
                f"{cfg['api_url']}/JSON/replacer/action/addRule/",
                params=params,
                timeout=5.0,
            )
            resp.raise_for_status()
            return True
        except Exception as err:
            logger.warning(f"🛡️ [DAST] Failed adding ZAP Replacer rule ({description} / {header_name}): {err}")
            return False

    @staticmethod
    def _remove_replacer_rule(description: str) -> None:
        if not description:
            return
        cfg = _get_zap_settings()
        try:
            requests.get(
                f"{cfg['api_url']}/JSON/replacer/action/removeRule/",
                params={"description": description, "apikey": cfg["api_key"]},
                timeout=5.0,
            )
        except Exception as err:
            logger.warning(f"🛡️ [DAST] Failed removing ZAP Replacer rule ({description}): {err}")

    @staticmethod
    def check_health(timeout: float = 3.0) -> Dict[str, Any]:
        cfg = _get_zap_settings()
        try:
            resp = requests.get(
                f"{cfg['api_url']}/JSON/core/view/version/",
                params={"apikey": cfg["api_key"]},
                timeout=timeout,
            )
            resp.raise_for_status()
            payload = resp.json() if resp.content else {}
            return {
                "available": True,
                "version": payload.get("version"),
                "url": cfg["api_url"],
            }
        except Exception as err:
            return {
                "available": False,
                "version": None,
                "url": cfg["api_url"],
                "error": str(err),
            }

    @staticmethod
    def access_url(target_url: str, timeout: float = 15.0) -> None:
        """Instructs ZAP to fetch a seed URL so passive/active scanners have a site tree node."""
        if is_internal_protected_url(target_url) or is_blocked_domain(target_url) or is_dast_excluded_third_party(target_url):
            raise ValueError(f"Blocked or internal target URL rejected for DAST scan: {target_url}")
        cfg = _get_zap_settings()
        resp = requests.get(
            f"{cfg['api_url']}/JSON/core/action/accessUrl/",
            params={"url": target_url, "followRedirects": "true", "apikey": cfg["api_key"]},
            timeout=timeout,
        )
        resp.raise_for_status()

    @staticmethod
    def wait_passive_scan(max_wait_seconds: int = None) -> int:
        cfg = _get_zap_settings()
        wait_limit = max_wait_seconds if max_wait_seconds is not None else cfg["passive_wait"]
        deadline = time.time() + max(1, wait_limit)
        remaining = 0
        consecutive_zero = 0

        while True:
            try:
                resp = requests.get(
                    f"{cfg['api_url']}/JSON/pscan/view/recordsToScan/",
                    params={"apikey": cfg["api_key"]},
                    timeout=5.0,
                )
                resp.raise_for_status()
                data = resp.json() if resp.content else {}
                remaining = int(data.get("recordsToScan", 0) or 0)
                if remaining <= 0:
                    consecutive_zero += 1
                    if consecutive_zero >= 2:
                        return 0
                else:
                    consecutive_zero = 0
            except Exception as err:
                logger.warning(f"🛡️ [DAST] Passive scan status check failed: {err}")
                return remaining

            if time.time() >= deadline:
                logger.warning(f"🛡️ [DAST] Passive scan wait reached {wait_limit}s limit ({remaining} records left).")
                return remaining
            time.sleep(0.5 if remaining <= 0 else 1.0)

    @staticmethod
    def run_active_scan(target_url: str, max_wait_seconds: int = None, schedule_id: int = None) -> Dict[str, Any]:
        if is_internal_protected_url(target_url) or is_blocked_domain(target_url) or is_dast_excluded_third_party(target_url):
            raise ValueError(f"Blocked or internal target URL rejected for active DAST scan: {target_url}")

        cfg = _get_zap_settings()
        timeout_limit = max_wait_seconds if max_wait_seconds is not None else cfg["active_timeout"]
        DastService.set_live_status(
            schedule_id,
            phase="active_attack",
            mode="active",
            progress=0,
            target=target_url,
        )

        # Seed the URL into ZAP site tree before active scanning
        try:
            DastService.access_url(target_url, timeout=15.0)
        except Exception as seed_err:
            logger.debug(f"🛡️ [DAST] Seed URL access warning for {target_url}: {seed_err}")

        start_resp = requests.get(
            f"{cfg['api_url']}/JSON/ascan/action/scan/",
            params={
                "url": target_url,
                "recurse": "true",
                "inScopeOnly": "false",
                "apikey": cfg["api_key"],
            },
            timeout=10.0,
        )
        start_resp.raise_for_status()
        scan_id = (start_resp.json() or {}).get("scan")
        if scan_id is None:
            return {"scan_id": None, "status": "completed", "progress": 100}

        deadline = time.time() + max(5, timeout_limit)
        progress = 0
        while True:
            if DastService._is_schedule_cancelled(schedule_id):
                try:
                    requests.get(
                        f"{cfg['api_url']}/JSON/ascan/action/stop/",
                        params={"scanId": scan_id, "apikey": cfg["api_key"]},
                        timeout=5.0,
                    )
                except Exception:
                    pass
                return {"scan_id": str(scan_id), "status": "cancelled", "progress": progress}

            try:
                status_resp = requests.get(
                    f"{cfg['api_url']}/JSON/ascan/view/status/",
                    params={"scanId": scan_id, "apikey": cfg["api_key"]},
                    timeout=5.0,
                )
                status_resp.raise_for_status()
                progress = int((status_resp.json() or {}).get("status", 0) or 0)
                DastService.set_live_status(
                    schedule_id,
                    phase="active_attack",
                    mode="active",
                    progress=progress,
                    target=target_url,
                )
                if progress >= 100:
                    return {"scan_id": str(scan_id), "status": "completed", "progress": 100}
            except Exception as poll_err:
                logger.warning(f"🛡️ [DAST] Active scan status poll error (scanId={scan_id}): {poll_err}")

            if time.time() >= deadline:
                logger.warning(f"🛡️ [DAST] Active scan timeout ({timeout_limit}s) reached for {target_url}; stopping scan {scan_id}.")
                try:
                    requests.get(
                        f"{cfg['api_url']}/JSON/ascan/action/stop/",
                        params={"scanId": scan_id, "apikey": cfg["api_key"]},
                        timeout=5.0,
                    )
                except Exception:
                    pass
                return {"scan_id": str(scan_id), "status": "timeout", "progress": progress}

            time.sleep(2.0)

    @staticmethod
    def run_spider(target_url: str, max_wait_seconds: int = 20, schedule_id: int = None) -> Dict[str, Any]:
        if is_internal_protected_url(target_url) or is_blocked_domain(target_url) or is_dast_excluded_third_party(target_url):
            raise ValueError(f"Blocked or internal target URL rejected for DAST spider: {target_url}")

        cfg = _get_zap_settings()
        timeout_limit = max(5, int(max_wait_seconds or 20))
        DastService.set_live_status(
            schedule_id,
            phase="spider",
            mode="active",
            progress=0,
            target=target_url,
        )

        start_resp = requests.get(
            f"{cfg['api_url']}/JSON/spider/action/scan/",
            params={
                "url": target_url,
                "maxChildren": "30",
                "recurse": "true",
                "subtreeOnly": "true",
                "apikey": cfg["api_key"],
            },
            timeout=10.0,
        )
        start_resp.raise_for_status()
        scan_id = (start_resp.json() or {}).get("scan")
        if scan_id is None:
            return {"scan_id": None, "status": "completed", "progress": 100, "urls_found": 0}

        deadline = time.time() + timeout_limit
        progress = 0
        final_status = "completed"
        while True:
            if DastService._is_schedule_cancelled(schedule_id):
                try:
                    requests.get(
                        f"{cfg['api_url']}/JSON/spider/action/stop/",
                        params={"scanId": scan_id, "apikey": cfg["api_key"]},
                        timeout=5.0,
                    )
                except Exception:
                    pass
                final_status = "cancelled"
                break

            try:
                status_resp = requests.get(
                    f"{cfg['api_url']}/JSON/spider/view/status/",
                    params={"scanId": scan_id, "apikey": cfg["api_key"]},
                    timeout=5.0,
                )
                status_resp.raise_for_status()
                progress = int((status_resp.json() or {}).get("status", 0) or 0)
                DastService.set_live_status(
                    schedule_id,
                    phase="spider",
                    mode="active",
                    progress=progress,
                    target=target_url,
                )
                if progress >= 100:
                    final_status = "completed"
                    break
            except Exception as poll_err:
                logger.warning(f"🛡️ [DAST] Spider status poll error (scanId={scan_id}): {poll_err}")

            if time.time() >= deadline:
                logger.warning(f"🛡️ [DAST] Spider timeout ({timeout_limit}s) reached for {target_url}; stopping scan {scan_id}.")
                try:
                    requests.get(
                        f"{cfg['api_url']}/JSON/spider/action/stop/",
                        params={"scanId": scan_id, "apikey": cfg["api_key"]},
                        timeout=5.0,
                    )
                except Exception:
                    pass
                final_status = "timeout"
                break

            time.sleep(1.0)

        urls_found = 0
        try:
            res_resp = requests.get(
                f"{cfg['api_url']}/JSON/spider/view/results/",
                params={"scanId": scan_id, "apikey": cfg["api_key"]},
                timeout=5.0,
            )
            res_resp.raise_for_status()
            urls_list = (res_resp.json() or {}).get("results", [])
            if isinstance(urls_list, list):
                urls_found = len(urls_list)
        except Exception as res_err:
            logger.debug(f"🛡️ [DAST] Spider results fetch warning (scanId={scan_id}): {res_err}")

        return {
            "scan_id": str(scan_id),
            "status": final_status,
            "progress": progress,
            "urls_found": urls_found,
        }

    @staticmethod
    def map_owasp_category(tags: Any, cweid: Any = None) -> str:
        if isinstance(tags, dict):
            owasp_keys = sorted(k for k in tags.keys() if str(k).upper().startswith("OWASP_"))
            # Prefer OWASP_2021 over older taxonomies
            owasp_2021 = [k for k in owasp_keys if "2021" in str(k)]
            chosen = owasp_2021[0] if owasp_2021 else (owasp_keys[0] if owasp_keys else None)
            if chosen:
                return str(chosen).replace("_", " ").strip()

        cwe_str = str(cweid or "").strip()
        if cwe_str in _CWE_OWASP_FALLBACK:
            return _CWE_OWASP_FALLBACK[cwe_str]
        return "OWASP Top 10"

    @staticmethod
    def fetch_alerts(target_urls: List[str]) -> List[Dict[str, Any]]:
        cfg = _get_zap_settings()
        safe_origins: List[str] = []
        seen_origins = set()
        for url in (target_urls or []):
            origin = _normalize_origin(url)
            if origin and origin not in seen_origins:
                seen_origins.add(origin)
                safe_origins.append(origin)

        raw_alerts: List[Dict[str, Any]] = []
        query_targets = safe_origins if safe_origins else [""]

        for baseurl in query_targets:
            params: Dict[str, Any] = {"start": 0, "count": 500, "apikey": cfg["api_key"]}
            if baseurl:
                params["baseurl"] = baseurl
            try:
                resp = requests.get(
                    f"{cfg['api_url']}/JSON/alert/view/alerts/",
                    params=params,
                    timeout=15.0,
                )
                resp.raise_for_status()
                batch = (resp.json() or {}).get("alerts", [])
                if isinstance(batch, list):
                    raw_alerts.extend(batch)
            except Exception as err:
                logger.warning(f"🛡️ [DAST] Failed fetching ZAP alerts for baseurl={baseurl}: {err}")

        deduped: List[Dict[str, Any]] = []
        seen_keys = set()

        for item in raw_alerts:
            if not isinstance(item, dict):
                continue
            alert_url = str(item.get("url") or "").strip()
            if alert_url and (is_internal_protected_url(alert_url) or is_blocked_domain(alert_url) or is_dast_excluded_third_party(alert_url)):
                continue

            alert_name = str(item.get("alert") or item.get("name") or "Security Finding").strip()
            risk = _normalize_risk(item.get("risk"))
            param = str(item.get("param") or "").strip()
            dedup_key = (alert_name, risk, alert_url, param)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            cweid = str(item.get("cweid") or "").strip()
            owasp_cat = DastService.map_owasp_category(item.get("tags"), cweid)

            deduped.append({
                "alert": alert_name,
                "risk": risk,
                "confidence": str(item.get("confidence") or "").strip(),
                "cweid": cweid,
                "wascid": str(item.get("wascid") or "").strip(),
                "owasp": owasp_cat,
                "url": alert_url,
                "method": str(item.get("method") or "").strip(),
                "param": param,
                "evidence": str(item.get("evidence") or "")[:1000],
                "description": str(item.get("description") or "").strip(),
                "solution": str(item.get("solution") or "").strip(),
                "reference": str(item.get("reference") or "").strip(),
            })

        deduped.sort(key=lambda x: (_RISK_ORDER.get(x["risk"], 99), x["alert"], x["url"]))
        return deduped

    @staticmethod
    def _alert_dedup_key(alert: Dict[str, Any]) -> tuple:
        return (
            str(alert.get("alert") or "").strip(),
            _normalize_risk(alert.get("risk")),
            str(alert.get("url") or "").strip(),
            str(alert.get("param") or "").strip(),
        )

    @staticmethod
    def tag_alert_sources(
        final_alerts: List[Dict[str, Any]],
        passive_snapshot: List[Dict[str, Any]],
        is_active_mode: bool,
    ) -> List[Dict[str, Any]]:
        passive_keys = {
            DastService._alert_dedup_key(a)
            for a in (passive_snapshot or [])
            if isinstance(a, dict)
        }
        tagged: List[Dict[str, Any]] = []
        for item in (final_alerts or []):
            if not isinstance(item, dict):
                continue
            copy_item = dict(item)
            if not is_active_mode:
                copy_item["source"] = "passive"
            else:
                key = DastService._alert_dedup_key(copy_item)
                copy_item["source"] = "passive" if key in passive_keys else "active"
            tagged.append(copy_item)
        return tagged

    @staticmethod
    def summarize_alerts(alerts: List[Dict[str, Any]]) -> Dict[str, int]:
        counts = {"High": 0, "Medium": 0, "Low": 0, "Informational": 0}
        for alert in (alerts or []):
            risk = _normalize_risk(alert.get("risk") if isinstance(alert, dict) else None)
            counts[risk] = counts.get(risk, 0) + 1
        total = sum(counts.values())
        return {
            "high_count": counts["High"],
            "medium_count": counts["Medium"],
            "low_count": counts["Low"],
            "info_count": counts["Informational"],
            "total_alerts": total,
        }

    @staticmethod
    def _derive_product_feature(schedule) -> Dict[str, Optional[int]]:
        stype = str(getattr(schedule, "type", "") or "").lower()
        target_id = getattr(schedule, "target_id", None)
        if stype == "suite":
            return {"product_id": target_id, "feature_id": None}
        if stype == "feature":
            return {"product_id": None, "feature_id": target_id}
        return {"product_id": None, "feature_id": None}

    @staticmethod
    def finalize_scan(
        db,
        schedule,
        mode: str = "passive",
        target_urls: Optional[List[str]] = None,
        user_id: int = 1,
        session_cleared: Optional[bool] = None,
    ):
        from app.models.dast_models import DastScanModel
        from app.services.audit_service import AuditService

        schedule_id = getattr(schedule, "id", None)
        resolved_session_cleared = (
            bool(session_cleared)
            if session_cleared is not None
            else DastService.was_session_cleared(schedule_id)
        )

        normalized_mode = "active" if str(mode).lower() == "active" else "passive"
        clean_targets: List[str] = []
        seen_t = set()
        for url in (target_urls or []):
            origin = _normalize_origin(url)
            if origin and origin not in seen_t:
                seen_t.add(origin)
                clean_targets.append(origin)

        derived = DastService._derive_product_feature(schedule)
        scan_row = DastScanModel(
            schedule_id=schedule_id,
            company_id=getattr(schedule, "company_id", None),
            product_id=derived["product_id"],
            feature_id=derived["feature_id"],
            environment_id=getattr(schedule, "environment_id", None),
            user_id=user_id,
            mode=normalized_mode,
            status="running",
            target_urls=clean_targets,
            started_at=datetime.utcnow(),
        )
        db.add(scan_row)
        db.commit()
        db.refresh(scan_row)

        scan_started = time.time()
        try:
            health = DastService.check_health()
            if not health.get("available"):
                scan_row.status = "unavailable"
                scan_row.error_message = health.get("error") or "OWASP ZAP daemon unreachable"
                scan_row.scan_metrics = {
                    "session_cleared": resolved_session_cleared,
                    "auth_injected": False,
                    "spider_urls_found": 0,
                    "active_progress": 0 if normalized_mode == "active" else None,
                    "active_status": "unavailable" if normalized_mode == "active" else "not_applicable",
                    "passive_alerts_count": 0,
                    "active_alerts_count": 0,
                    "duration_seconds": round(time.time() - scan_started, 2),
                    "targets": [],
                }
                scan_row.completed_at = datetime.utcnow()
                db.commit()
                db.refresh(scan_row)
                logger.warning(f"🛡️ [DAST] OWASP ZAP unavailable for schedule {schedule_id}: {scan_row.error_message}")
                return scan_row

            DastService.set_live_status(
                schedule_id,
                phase="passive_wait",
                mode=normalized_mode,
                progress=0,
                target=clean_targets[0] if clean_targets else None,
            )
            DastService.wait_passive_scan()
            passive_snapshot = DastService.fetch_alerts(clean_targets)

            auth_injected = False
            spider_urls_found = 0
            active_progress = 0
            active_status = "skipped"
            target_metrics: List[Dict[str, Any]] = []

            if normalized_mode == "active" and clean_targets:
                cfg = _get_zap_settings()
                total_budget = cfg["active_timeout"]
                per_target_budget = max(30, total_budget // max(1, len(clean_targets)))
                auth_map = DastService.get_auth_headers(schedule_id)
                added_rule_names: List[str] = []

                try:
                    rule_idx = 0
                    for auth_origin, hdrs in auth_map.items():
                        if auth_origin not in clean_targets:
                            continue
                        url_regex = re.escape(auth_origin) + ".*"
                        for header_name in ("Authorization", "Cookie"):
                            header_val = hdrs.get(header_name)
                            if not header_val:
                                continue
                            rule_idx += 1
                            desc = f"flow_auth_{schedule_id or 0}_{rule_idx}_{header_name.lower()}"
                            if DastService._add_replacer_rule(desc, header_name, header_val, url_regex=url_regex):
                                added_rule_names.append(desc)
                    auth_injected = bool(added_rule_names)

                    for origin in clean_targets:
                        if DastService._is_schedule_cancelled(schedule_id):
                            active_status = "cancelled"
                            break

                        spider_res = {"urls_found": 0, "progress": 0, "status": "skipped"}
                        try:
                            spider_res = DastService.run_spider(
                                origin,
                                max_wait_seconds=20,
                                schedule_id=schedule_id,
                            )
                        except Exception as spider_err:
                            logger.warning(f"🛡️ [DAST] Spider warning for {origin}: {spider_err}")

                        spider_count = int(spider_res.get("urls_found", 0) or 0)
                        spider_urls_found += spider_count

                        active_res = DastService.run_active_scan(
                            origin,
                            max_wait_seconds=per_target_budget,
                            schedule_id=schedule_id,
                        )
                        target_metrics.append({
                            "origin": origin,
                            "spider_urls_found": spider_count,
                            "active_progress": int(active_res.get("progress", 0) or 0),
                            "active_status": str(active_res.get("status") or "completed"),
                        })

                    DastService.wait_passive_scan(max_wait_seconds=15)
                finally:
                    for desc in added_rule_names:
                        DastService._remove_replacer_rule(desc)

                if target_metrics:
                    active_progress = int(
                        sum(t["active_progress"] for t in target_metrics) / len(target_metrics)
                    )
                    statuses = {t["active_status"] for t in target_metrics}
                    if "cancelled" in statuses:
                        active_status = "cancelled"
                    elif "timeout" in statuses:
                        active_status = "timeout"
                    else:
                        active_status = "completed"
                elif DastService._is_schedule_cancelled(schedule_id):
                    active_status = "cancelled"
                else:
                    active_status = "completed"
                    active_progress = 100

                DastService.set_live_status(
                    schedule_id,
                    phase="collecting",
                    mode=normalized_mode,
                    progress=100,
                    target=clean_targets[0] if clean_targets else None,
                )
                final_alerts = DastService.fetch_alerts(clean_targets)
                alerts = DastService.tag_alert_sources(final_alerts, passive_snapshot, is_active_mode=True)
            else:
                DastService.set_live_status(
                    schedule_id,
                    phase="collecting",
                    mode=normalized_mode,
                    progress=100,
                    target=clean_targets[0] if clean_targets else None,
                )
                alerts = DastService.tag_alert_sources(passive_snapshot, passive_snapshot, is_active_mode=False)

            summary = DastService.summarize_alerts(alerts)
            passive_alerts_count = sum(1 for a in alerts if a.get("source") != "active")
            active_alerts_count = sum(1 for a in alerts if a.get("source") == "active")

            scan_metrics = {
                "session_cleared": resolved_session_cleared,
                "auth_injected": auth_injected,
                "spider_urls_found": spider_urls_found,
                "active_progress": active_progress if normalized_mode == "active" else None,
                "active_status": active_status if normalized_mode == "active" else "not_applicable",
                "passive_alerts_count": passive_alerts_count,
                "active_alerts_count": active_alerts_count,
                "duration_seconds": round(time.time() - scan_started, 2),
                "targets": target_metrics,
            }

            scan_row.high_count = summary["high_count"]
            scan_row.medium_count = summary["medium_count"]
            scan_row.low_count = summary["low_count"]
            scan_row.info_count = summary["info_count"]
            scan_row.total_alerts = summary["total_alerts"]
            scan_row.alerts = alerts
            scan_row.scan_metrics = scan_metrics
            scan_row.status = "completed"
            scan_row.completed_at = datetime.utcnow()
            db.commit()
            db.refresh(scan_row)

            if getattr(schedule, "company_id", None):
                AuditService.log_action(
                    db=db,
                    company_id=schedule.company_id,
                    user=None,
                    action="DAST_SCAN_COMPLETED",
                    resource_type="dast_scan",
                    resource_id=str(scan_row.id),
                    resource_name=f"DAST ({normalized_mode}) - Schedule #{schedule_id or ''}",
                    details={
                        "schedule_id": schedule_id,
                        "mode": normalized_mode,
                        "targets": clean_targets,
                        "scan_metrics": scan_metrics,
                        **summary,
                    },
                )
            logger.info(
                f"🛡️ [DAST] Completed {normalized_mode} scan #{scan_row.id} for schedule {schedule_id}: "
                f"{summary['total_alerts']} alerts (Passive:{passive_alerts_count} Active:{active_alerts_count}, "
                f"H:{summary['high_count']} M:{summary['medium_count']} L:{summary['low_count']} I:{summary['info_count']})"
            )
            return scan_row
        except Exception as err:
            logger.error(f"🛡️ [DAST] Scan #{scan_row.id} failed: {err}")
            scan_row.status = "failed"
            scan_row.error_message = str(err)
            scan_row.scan_metrics = {
                "session_cleared": resolved_session_cleared,
                "auth_injected": False,
                "spider_urls_found": 0,
                "active_progress": 0 if normalized_mode == "active" else None,
                "active_status": "failed" if normalized_mode == "active" else "not_applicable",
                "passive_alerts_count": 0,
                "active_alerts_count": 0,
                "duration_seconds": round(time.time() - scan_started, 2),
                "targets": [],
            }
            scan_row.completed_at = datetime.utcnow()
            db.commit()
            db.refresh(scan_row)
            return scan_row
        finally:
            DastService.clear_live_status(schedule_id)
            DastService.release_session(schedule_id)
