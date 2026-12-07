import os
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
API_FLOW_ROOT = REPO_ROOT / "api-flow"


class TestP1Hardening(unittest.TestCase):
    def test_license_utils_resolves_public_key_path_regardless_of_cwd(self):
        from app.services.license_utils import PUBLIC_KEY_PATH, get_plan_limits

        self.assertTrue(PUBLIC_KEY_PATH.is_absolute())
        self.assertEqual(PUBLIC_KEY_PATH.name, "public_key.pem")
        self.assertEqual(PUBLIC_KEY_PATH.parent.name, "app")
        limits = get_plan_limits(None)
        self.assertEqual(limits["plan"], "basic")
        self.assertEqual(limits["max_projects"], 2)
        self.assertEqual(limits["max_mocks"], 2)

    def test_skill_service_blocks_path_traversal(self):
        from app.services.skill_service import SkillService

        for malicious in ("../../etc/passwd", "../config", "foo/bar", "a\\b"):
            with self.assertRaises(ValueError):
                SkillService.get_skill_definition(malicious)

    def test_main_redacts_sensitive_query_params_and_registers_api_routes(self):
        from app.main import _redact_url_for_log, app

        redacted = _redact_url_for_log("ws://localhost:8000/api/web-inspector/session/ws/123?token=secret123&mode=live")
        self.assertIn("mode=live", redacted)
        self.assertNotIn("secret123", redacted)
        self.assertIn("MASKED", redacted)

        paths = {getattr(r, "path", "") for r in app.routes if getattr(r, "path", "")}
        schema_paths = set(app.openapi().get("paths", {}).keys())
        all_paths = paths | schema_paths
        for required_path in (
            "/health/ready",
            "/api/health/ready",
            "/api/proxy/",
            "/api/front-recording/save",
            "/api/integrations/project/{product_id}/{provider}/config",
        ):
            self.assertIn(required_path, all_paths, f"Missing route: {required_path}")

    def test_main_disables_docs_in_production_source(self):
        main_src = (API_FLOW_ROOT / "app" / "main.py").read_text(encoding="utf-8")
        self.assertIn('docs_url=None if _is_prod else "/docs"', main_src)
        self.assertIn('redoc_url=None if _is_prod else "/redoc"', main_src)

    def test_performance_job_id_regex_blocks_traversal(self):
        from fastapi import HTTPException
        from types import SimpleNamespace
        from app.routes.performance_routes import _assert_job_access

        class DummyDB:
            def query(self, *args, **kwargs):
                return self

            def filter(self, *args, **kwargs):
                return self

            def first(self):
                return None

        user = SimpleNamespace(company_id=1)
        for bad_id in ("../secret", "job/1", "job id"):
            with self.assertRaises(HTTPException) as ctx:
                _assert_job_access(DummyDB(), bad_id, user)
            self.assertEqual(ctx.exception.status_code, 400)

    def test_admin_guards_on_license_and_company_settings(self):
        auth_src = (API_FLOW_ROOT / "app" / "routes" / "auth_routes.py").read_text(encoding="utf-8")
        company_src = (API_FLOW_ROOT / "app" / "routes" / "company_routes.py").read_text(encoding="utf-8")
        self.assertIn('if current_user.role != "admin":', auth_src)
        self.assertIn('if current_user.role != "admin":', company_src)

    def test_nginx_conf_optimizations_and_mobile_ws(self):
        nginx_conf = (REPO_ROOT / "QA-WorkFlow" / "nginx.conf").read_text(encoding="utf-8")
        self.assertIn("gzip_static on;", nginx_conf)
        self.assertIn("location /assets/", nginx_conf)
        self.assertIn("immutable", nginx_conf)
        self.assertIn("location ~ ^/api/(web|mobile)-inspector/session/ws/", nginx_conf)
        self.assertIn("proxy_connect_timeout 10s;", nginx_conf)

    def test_compose_ci_and_install_zip_synced(self):
        compose_src = (REPO_ROOT / "docker-compose.flow.yml").read_text(encoding="utf-8")
        self.assertIn("x-default-logging:", compose_src)
        self.assertIn("http://localhost:8000/health/ready", compose_src)
        self.assertTrue((REPO_ROOT / ".github" / "workflows" / "ci.yml").is_file())
        self.assertTrue((REPO_ROOT / "scripts" / "backup_postgres.sh").is_file())
        self.assertFalse((REPO_ROOT / "landing-page" / "Performance.gif").exists())

        zip_path = REPO_ROOT / "landing-page" / "flow-qa-install.zip"
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("docker-compose.flow.yml", names)
            self.assertIn("scripts/backup_postgres.sh", names)
            bundled_compose = zf.read("docker-compose.flow.yml").decode("utf-8")
            self.assertIn("zap:", bundled_compose)


if __name__ == "__main__":
    unittest.main()
