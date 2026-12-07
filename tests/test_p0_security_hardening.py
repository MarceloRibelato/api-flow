import ast
import os
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
API_FLOW_ROOT = REPO_ROOT / "api-flow"
LICENSE_MANAGER_MAIN = REPO_ROOT / "flow-license-manager" / "backend" / "main.py"


class TestP0SecurityHardening(unittest.TestCase):
    def test_appium_executor_has_no_shell_true(self):
        appium_file = API_FLOW_ROOT / "app" / "services" / "appium_executor_service.py"
        source = appium_file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        self.fail(f"Found forbidden shell=True call at line {node.lineno}")

    def test_adb_validators_reject_shell_injection(self):
        from app.services.appium_executor_service import _build_adb_base_cmd, _validate_android_package

        self.assertEqual(_build_adb_base_cmd(None), ["adb"])
        self.assertEqual(_build_adb_base_cmd("Android Emulator"), ["adb"])
        self.assertEqual(_build_adb_base_cmd("emulator-5554"), ["adb", "-s", "emulator-5554"])
        self.assertEqual(_build_adb_base_cmd("-s 192.168.1.5:5555"), ["adb", "-s", "192.168.1.5:5555"])

        for bad_serial in ["emulator-5554; rm -rf /", "$(whoami)", "dev`id`", "dev | nc"]:
            with self.assertRaises(ValueError):
                _build_adb_base_cmd(bad_serial)

        self.assertEqual(_validate_android_package("com.flow.app"), "com.flow.app")
        for bad_pkg in ["com.flow.app; id", "com.app && curl evil", "123invalid", ""]:
            with self.assertRaises(ValueError):
                _validate_android_package(bad_pkg)

    def test_entrypoint_fails_fast_without_stamp_head(self):
        entrypoint = (API_FLOW_ROOT / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertNotIn("stamp head", entrypoint)
        self.assertIn("exit 1", entrypoint)
        self.assertNotIn("/app/entrypoint.log", entrypoint)

    def test_open_routes_require_get_current_user_and_ws_rejects_missing_token(self):
        route_files = [
            "app/routes/proxy_routes.py",
            "app/routes/integration_routes.py",
            "app/routes/hitl_routes.py",
            "app/routes/capture_routes.py",
            "app/routes/front_recording_routes.py",
        ]
        for rel in route_files:
            content = (API_FLOW_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("Depends(get_current_user)", content, f"{rel} missing get_current_user")

        front_rec = (API_FLOW_ROOT / "app" / "routes" / "front_recording_routes.py").read_text(encoding="utf-8")
        self.assertNotIn("else 1", front_rec)

        for ws_rel in ("app/routes/web_inspector_routes.py", "app/routes/appium_inspector_routes.py"):
            ws_content = (API_FLOW_ROOT / ws_rel).read_text(encoding="utf-8")
            self.assertIn("authenticate_ws_token", ws_content, f"{ws_rel} missing authenticate_ws_token")

    def test_proxy_ssrf_guards_if_fastapi_available(self):
        try:
            from fastapi import HTTPException
            from app.routes.proxy_routes import validate_safe_proxy_url
        except ImportError:
            self.skipTest("fastapi not installed in host environment")

        validate_safe_proxy_url("https://example.com/api/v1/users")
        for blocked in (
            "file:///etc/passwd",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://db:5432/",
            "http://redis:6379/",
            "http://zap:8080/",
            "http://flow-license-manager:8001/",
            "http://mcp-playwright:8931/",
        ):
            with self.assertRaises(HTTPException, msg=f"Expected block for {blocked}"):
                validate_safe_proxy_url(blocked)

    def test_license_manager_password_hashing_and_no_hardcoded_secrets(self):
        source = LICENSE_MANAGER_MAIN.read_text(encoding="utf-8")
        self.assertNotIn("flow-license-manager-jwt-secret-key", source)
        self.assertNotIn('"admin123"', source)
        self.assertIn("/app/data", source)
        self.assertIn("_validate_ai_target_url", source)

        # Extract and test hash_password / verify_password logic directly
        namespace = {}
        exec(
            "\n".join(
                [
                    "import os, hashlib, hmac",
                    "from typing import Tuple",
                    "_PBKDF2_ITERATIONS = 600_000",
                    re.search(r"def hash_password\(.*?\n(?=\n\ndef verify_password)", source, re.S).group(0),
                    re.search(r"def verify_password\(.*?\n(?=\n\ndef _validate_ai_target_url)", source, re.S).group(0),
                ]
            ),
            namespace,
        )
        hash_pw = namespace["hash_password"]
        verify_pw = namespace["verify_password"]

        h1 = hash_pw("StrongPass!2026")
        h2 = hash_pw("StrongPass!2026")
        self.assertNotEqual(h1, h2)  # random per-password salt
        self.assertEqual(verify_pw("StrongPass!2026", h1), (True, False))
        self.assertEqual(verify_pw("WrongPass", h1), (False, False))

        # Legacy SHA-256 hash should verify once and flag needs_rehash=True
        import hashlib
        legacy = hashlib.sha256(b"legacy123").hexdigest()
        self.assertEqual(verify_pw("legacy123", legacy), (True, True))

    def test_landing_compose_files_have_no_root_bind_mount(self):
        for fname in ("docker-compose.license.yml", "docker-compose.landing-license.yml"):
            text = (REPO_ROOT / fname).read_text(encoding="utf-8")
            self.assertNotIn("./landing-page:/usr/share/nginx/html", text, f"{fname} exposes landing-page directory")


if __name__ == "__main__":
    unittest.main()
