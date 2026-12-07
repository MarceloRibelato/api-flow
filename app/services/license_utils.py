import logging
from pathlib import Path
from typing import Any, Dict, Optional

from jose import jwt

logger = logging.getLogger(__name__)

PUBLIC_KEY_PATH = Path(__file__).resolve().parent.parent / "public_key.pem"


def decode_offline_license(license_key: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    Verifies and decodes an RS256 offline license JWT using api-flow/app/public_key.pem.
    Returns payload dict if valid, or None if absent/invalid/unconfigured.
    """
    if not license_key or not isinstance(license_key, str):
        return None
    if not PUBLIC_KEY_PATH.is_file():
        logger.warning(f"Offline license public key not found at {PUBLIC_KEY_PATH}")
        return None
    try:
        pub_key = PUBLIC_KEY_PATH.read_bytes()
        return jwt.decode(license_key, pub_key, algorithms=["RS256"])
    except Exception as exc:
        logger.warning(f"Failed to decode offline license JWT: {exc}")
        return None


def get_plan_limits(license_key: Optional[str]) -> Dict[str, Any]:
    """
    Returns effective quota/plan limits decoded from an offline license key,
    falling back safely to Basic defaults.
    """
    limits: Dict[str, Any] = {
        "plan": "basic",
        "max_projects": 2,
        "max_mocks": 2,
        "expires_at": None,
    }
    payload = decode_offline_license(license_key)
    if not payload:
        return limits

    plan = payload.get("plan", "basic")
    limits["plan"] = plan
    limits["expires_at"] = payload.get("exp")
    if plan == "enterprise":
        limits["max_projects"] = 999
        limits["max_mocks"] = 999
    else:
        limits["max_projects"] = int(payload.get("max_projects", 2) or 2)
        limits["max_mocks"] = int(payload.get("max_mocks", 2) or 2)
    return limits
