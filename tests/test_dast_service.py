import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services.dast_service import DastService, _normalize_origin, compute_effective_step_timeout
from app.services.url_utils import (
    is_blocked_domain,
    is_dast_excluded_third_party,
    is_internal_protected_url,
    rewrite_loopback_for_proxy,
)


class TestDastService(unittest.TestCase):
    def test_zap_hosts_blocked_by_ssrf_guard(self):
        self.assertTrue(is_internal_protected_url("http://zap:8080/JSON/core/view/version/"))
        self.assertTrue(is_internal_protected_url("http://flow-zap:8080/"))
        self.assertTrue(is_blocked_domain("http://zap:8080/OTHER/core/other/"))
        self.assertFalse(is_internal_protected_url("https://staging.example.com/login"))

    @patch("app.services.dast_service.requests.get")
    def test_check_health_online_and_offline(self, mock_get):
        ok_resp = MagicMock()
        ok_resp.content = b'{"version":"2.15.0"}'
        ok_resp.json.return_value = {"version": "2.15.0"}
        ok_resp.raise_for_status.return_value = None
        mock_get.return_value = ok_resp

        status = DastService.check_health()
        self.assertTrue(status["available"])
        self.assertEqual(status["version"], "2.15.0")

        mock_get.side_effect = RuntimeError("connection refused")
        offline = DastService.check_health()
        self.assertFalse(offline["available"])
        self.assertIsNone(offline["version"])
        self.assertIn("connection refused", offline["error"])

    def test_map_owasp_category_and_summarize_alerts(self):
        self.assertEqual(
            DastService.map_owasp_category({"OWASP_2021_A03": "https://owasp.org"}, "79"),
            "OWASP 2021 A03",
        )
        self.assertEqual(
            DastService.map_owasp_category({}, "89"),
            "A03:2021 Injection (SQLi)",
        )
        summary = DastService.summarize_alerts([
            {"risk": "High"},
            {"risk": "Medium"},
            {"risk": "Medium"},
            {"risk": "Low"},
            {"risk": "Informational"},
        ])
        self.assertEqual(
            summary,
            {
                "high_count": 1,
                "medium_count": 2,
                "low_count": 1,
                "info_count": 1,
                "total_alerts": 5,
            },
        )

    @patch("app.services.dast_service.requests.get")
    def test_fetch_alerts_deduplicates_filters_blocked_and_sorts(self, mock_get):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "alerts": [
                {
                    "alert": "X-Content-Type-Options Header Missing",
                    "risk": "Low",
                    "cweid": "693",
                    "url": "https://app.example.com/login",
                    "method": "GET",
                    "param": "",
                },
                {
                    "alert": "Cross Site Scripting (Reflected)",
                    "risk": "High",
                    "cweid": "79",
                    "url": "https://app.example.com/search",
                    "method": "GET",
                    "param": "q",
                    "tags": {"OWASP_2021_A03": "https://owasp.org"},
                },
                # Duplicate of XSS alert
                {
                    "alert": "Cross Site Scripting (Reflected)",
                    "risk": "High",
                    "cweid": "79",
                    "url": "https://app.example.com/search",
                    "method": "GET",
                    "param": "q",
                },
                # Blocked internal SSRF URL should be filtered out
                {
                    "alert": "Internal Host Info",
                    "risk": "Medium",
                    "cweid": "200",
                    "url": "http://flow-db:5432/",
                    "method": "GET",
                    "param": "",
                },
            ]
        }
        mock_get.return_value = resp

        alerts = DastService.fetch_alerts(["https://app.example.com/dashboard"])
        self.assertEqual(len(alerts), 2)
        self.assertEqual(alerts[0]["risk"], "High")
        self.assertEqual(alerts[0]["alert"], "Cross Site Scripting (Reflected)")
        self.assertEqual(alerts[1]["risk"], "Low")

    def test_run_active_scan_rejects_internal_targets(self):
        with self.assertRaises(ValueError):
            DastService.run_active_scan("http://zap:8080/admin")
        with self.assertRaises(ValueError):
            DastService.run_active_scan("http://169.254.169.254/latest/meta-data/")

    def test_derive_product_feature(self):
        self.assertEqual(
            DastService._derive_product_feature(SimpleNamespace(type="suite", target_id=12)),
            {"product_id": 12, "feature_id": None},
        )
        self.assertEqual(
            DastService._derive_product_feature(SimpleNamespace(type="feature", target_id=34)),
            {"product_id": None, "feature_id": 34},
        )

    def test_compute_effective_step_timeout(self):
        self.assertEqual(compute_effective_step_timeout(5000, "browser", False), 5000)
        self.assertEqual(compute_effective_step_timeout(5000, "browser", True), 30000)
        self.assertEqual(compute_effective_step_timeout(45000, "browser", True), 45000)
        self.assertEqual(compute_effective_step_timeout(5000, "click", True), 15000)
        self.assertEqual(compute_effective_step_timeout(20000, "click", True), 20000)

    @patch("app.services.dast_service.requests.get")
    @patch("app.services.dast_service._get_redis_client")
    def test_prepare_session_clears_alerts_when_sole_scan(self, mock_redis, mock_get):
        rc = MagicMock()
        mock_redis.return_value = rc
        ok_resp = MagicMock()
        ok_resp.raise_for_status.return_value = None
        mock_get.return_value = ok_resp

        rc.scard.return_value = 1
        self.assertTrue(DastService.prepare_session(101))
        self.assertTrue(any("newSession" in str(c.args[0]) for c in mock_get.call_args_list))
        rc.set.assert_called_with("dast_session_cleared:101", "1", ex=3600)

        # Fallback to deleteAllAlerts when newSession fails
        mock_get.reset_mock()
        mock_get.side_effect = [RuntimeError("session error"), ok_resp]
        self.assertTrue(DastService.prepare_session(103))
        self.assertTrue(any("deleteAllAlerts" in str(c.args[0]) for c in mock_get.call_args_list))

        mock_get.reset_mock()
        mock_get.side_effect = None
        rc.scard.return_value = 2
        self.assertFalse(DastService.prepare_session(102))
        self.assertFalse(mock_get.called)

    @patch("app.services.dast_service._get_redis_client")
    def test_record_auth_headers_skips_logout_and_stores_per_origin(self, mock_redis):
        state = {}

        def _hget(key, field):
            return state.get((key, field))

        def _hset(key, field, val):
            state[(key, field)] = val

        rc = MagicMock()
        rc.hget.side_effect = _hget
        rc.hset.side_effect = _hset
        rc.hgetall.side_effect = lambda key: {f: v for (k, f), v in state.items() if k == key}
        mock_redis.return_value = rc

        # Logout URLs must never capture or overwrite session auth
        self.assertFalse(
            DastService.record_auth_headers(
                77,
                "https://app.example.com/api/logout",
                {"Authorization": "Bearer expired"},
            )
        )
        self.assertFalse(
            DastService.record_auth_headers(
                77,
                "https://app.example.com/auth/sign-out",
                {"Cookie": "sid=dead"},
            )
        )

        # Merge Authorization and Cookie across two requests for the same origin
        self.assertTrue(
            DastService.record_auth_headers(
                77,
                "https://app.example.com/dashboard",
                {"authorization": "Bearer token-123"},
            )
        )
        self.assertTrue(
            DastService.record_auth_headers(
                77,
                "https://app.example.com/profile",
                {"Cookie": "sid=abc"},
            )
        )

        loaded = DastService.get_auth_headers(77)
        self.assertEqual(
            loaded,
            {"https://app.example.com": {"Authorization": "Bearer token-123", "Cookie": "sid=abc"}},
        )

    @patch("app.services.dast_service.time.sleep", return_value=None)
    @patch("app.services.dast_service.requests.get")
    def test_run_spider_polls_and_counts_results(self, mock_get, _mock_sleep):
        with self.assertRaises(ValueError):
            DastService.run_spider("http://zap:8080/internal")

        start_resp = MagicMock()
        start_resp.json.return_value = {"scan": "4"}
        status_50 = MagicMock()
        status_50.json.return_value = {"status": "50"}
        status_100 = MagicMock()
        status_100.json.return_value = {"status": "100"}
        results_resp = MagicMock()
        results_resp.json.return_value = {
            "results": [
                "https://staging.example.com/",
                "https://staging.example.com/search",
                "https://staging.example.com/transfer",
            ]
        }
        for r in (start_resp, status_50, status_100, results_resp):
            r.raise_for_status.return_value = None

        mock_get.side_effect = [start_resp, status_50, status_100, results_resp]
        res = DastService.run_spider("https://staging.example.com", max_wait_seconds=10)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["progress"], 100)
        self.assertEqual(res["urls_found"], 3)

    def test_tag_alert_sources_splits_passive_and_active(self):
        passive_alert = {
            "alert": "Missing Anti-clickjacking Header",
            "risk": "Medium",
            "url": "https://staging.example.com/",
            "param": "",
        }
        active_alert = {
            "alert": "SQL Injection",
            "risk": "High",
            "url": "https://staging.example.com/search",
            "param": "q",
        }
        tagged = DastService.tag_alert_sources(
            final_alerts=[passive_alert, active_alert],
            passive_snapshot=[passive_alert],
            is_active_mode=True,
        )
        self.assertEqual(tagged[0]["source"], "passive")
        self.assertEqual(tagged[1]["source"], "active")

    @patch("app.services.dast_service.DastService.release_session")
    @patch("app.services.dast_service.DastService.fetch_alerts")
    @patch("app.services.dast_service.DastService.run_active_scan")
    @patch("app.services.dast_service.DastService.run_spider")
    @patch("app.services.dast_service.DastService.wait_passive_scan", return_value=0)
    @patch("app.services.dast_service.DastService.check_health", return_value={"available": True, "version": "2.15.0"})
    @patch("app.services.dast_service.DastService.get_auth_headers")
    @patch("app.services.dast_service.DastService._remove_replacer_rule")
    @patch("app.services.dast_service.DastService._add_replacer_rule", return_value=True)
    def test_finalize_scan_injects_and_always_removes_replacer_rules(
        self,
        mock_add_rule,
        mock_remove_rule,
        mock_get_auth,
        _mock_health,
        _mock_wait_pscan,
        mock_spider,
        mock_ascan,
        mock_fetch_alerts,
        mock_release,
    ):
        mock_get_auth.return_value = {
            "https://staging.example.com": {"Authorization": "Bearer secret-jwt", "Cookie": "sid=xyz"}
        }
        mock_spider.return_value = {"scan_id": "1", "status": "completed", "progress": 100, "urls_found": 5}
        passive_item = {
            "alert": "X-Content-Type-Options Header Missing",
            "risk": "Low",
            "url": "https://staging.example.com/",
            "param": "",
        }
        active_item = {
            "alert": "Cross Site Scripting (Reflected)",
            "risk": "High",
            "url": "https://staging.example.com/search",
            "param": "q",
        }
        mock_fetch_alerts.side_effect = [[passive_item], [passive_item, active_item]]
        mock_ascan.return_value = {"scan_id": "2", "status": "completed", "progress": 100}

        class FakeScanModel:
            def __init__(self, **kwargs):
                self.id = 999
                self.error_message = None
                self.scan_metrics = None
                self.alerts = []
                for k, v in kwargs.items():
                    setattr(self, k, v)

        fake_models_mod = SimpleNamespace(DastScanModel=FakeScanModel)
        fake_audit_mod = SimpleNamespace(AuditService=SimpleNamespace(log_action=MagicMock()))
        fake_db = MagicMock()
        schedule = SimpleNamespace(id=55, company_id=1, type="feature", target_id=10, environment_id=2)

        with patch.dict(sys.modules, {"app.models.dast_models": fake_models_mod, "app.services.audit_service": fake_audit_mod}):
            row = DastService.finalize_scan(
                db=fake_db,
                schedule=schedule,
                mode="active",
                target_urls=["https://staging.example.com"],
                user_id=1,
                session_cleared=True,
            )

            self.assertEqual(row.status, "completed")
            self.assertEqual(mock_add_rule.call_count, 2)
            self.assertEqual(mock_remove_rule.call_count, 2)
            self.assertTrue(row.scan_metrics["session_cleared"])
            self.assertTrue(row.scan_metrics["auth_injected"])
            self.assertEqual(row.scan_metrics["spider_urls_found"], 5)
            self.assertEqual(row.scan_metrics["active_progress"], 100)
            self.assertEqual(row.scan_metrics["passive_alerts_count"], 1)
            self.assertEqual(row.scan_metrics["active_alerts_count"], 1)
            self.assertEqual(mock_release.call_count, 1)

            # Even if active scan raises an exception, Replacer rules MUST still be removed in finally:
            mock_add_rule.reset_mock()
            mock_remove_rule.reset_mock()
            mock_release.reset_mock()
            mock_fetch_alerts.side_effect = [[passive_item]]
            mock_ascan.side_effect = RuntimeError("ZAP socket closed")

            failed_row = DastService.finalize_scan(
                db=fake_db,
                schedule=schedule,
                mode="active",
                target_urls=["https://staging.example.com"],
                user_id=1,
                session_cleared=True,
            )
            self.assertEqual(failed_row.status, "failed")
            self.assertEqual(mock_add_rule.call_count, 2)
            self.assertEqual(mock_remove_rule.call_count, 2)
            self.assertEqual(mock_release.call_count, 1)

    @patch("app.services.dast_service._get_redis_client")
    def test_live_status_set_get_and_clear(self, mock_redis):
        store = {}
        rc = MagicMock()
        rc.set.side_effect = lambda k, v, ex=None: store.__setitem__(k, v)
        rc.get.side_effect = lambda k: store.get(k)
        rc.delete.side_effect = lambda *keys: [store.pop(k, None) for k in keys]
        mock_redis.return_value = rc

        DastService.set_live_status(
            88,
            phase="active_attack",
            mode="active",
            progress=42,
            target="https://app.mockbank.io",
        )
        live = DastService.get_live_status(88)
        self.assertIsNotNone(live)
        self.assertEqual(live["phase"], "active_attack")
        self.assertEqual(live["mode"], "active")
        self.assertEqual(live["progress"], 42)
        self.assertEqual(live["target"], "https://app.mockbank.io")

        DastService.release_session(88)
        self.assertIsNone(DastService.get_live_status(88))

    @patch("app.services.dast_service.DastService.set_live_status")
    @patch("app.services.dast_service.time.sleep", return_value=None)
    @patch("app.services.dast_service.requests.get")
    def test_spider_and_active_scan_emit_live_progress(self, mock_get, _mock_sleep, mock_set_live):
        start_sp = MagicMock()
        start_sp.json.return_value = {"scan": "1"}
        stat_sp = MagicMock()
        stat_sp.json.return_value = {"status": "100"}
        res_sp = MagicMock()
        res_sp.json.return_value = {"results": ["https://staging.example.com/a"]}

        seed_ac = MagicMock()
        start_ac = MagicMock()
        start_ac.json.return_value = {"scan": "2"}
        stat_ac_30 = MagicMock()
        stat_ac_30.json.return_value = {"status": "30"}
        stat_ac_100 = MagicMock()
        stat_ac_100.json.return_value = {"status": "100"}

        for r in (start_sp, stat_sp, res_sp, seed_ac, start_ac, stat_ac_30, stat_ac_100):
            r.raise_for_status.return_value = None

        mock_get.side_effect = [start_sp, stat_sp, res_sp, seed_ac, start_ac, stat_ac_30, stat_ac_100]

        DastService.run_spider("https://staging.example.com", max_wait_seconds=10, schedule_id=91)
        DastService.run_active_scan("https://staging.example.com", max_wait_seconds=10, schedule_id=91)

        phases = [(c.kwargs.get("phase"), c.kwargs.get("progress")) for c in mock_set_live.call_args_list]
        self.assertIn(("spider", 0), phases)
        self.assertIn(("spider", 100), phases)
        self.assertIn(("active_attack", 0), phases)
        self.assertIn(("active_attack", 30), phases)
        self.assertIn(("active_attack", 100), phases)

    @patch("app.services.dast_service._get_redis_client")
    def test_get_dast_options_reads_persisted_schedule_before_redis(self, mock_redis):
        rc = MagicMock()
        rc.get.return_value = None
        mock_redis.return_value = rc

        sched = SimpleNamespace(dast_enabled=True, dast_mode="active")
        opts = DastService.get_dast_options(333, schedule=sched)
        self.assertEqual(opts, {"enabled": True, "mode": "active"})
        rc.get.assert_not_called()

        disabled_sched = SimpleNamespace(dast_enabled=False, dast_mode="passive")
        self.assertEqual(
            DastService.get_dast_options(334, schedule=disabled_sched),
            {"enabled": False, "mode": "passive"},
        )

    def test_compute_ci_execution_status_waits_for_dast(self):
        # While DAST live phase is active, CI must still see 'running' even if steps finished
        self.assertEqual(
            DastService.compute_ci_execution_status(
                schedule_status="running",
                last_run_status="success",
                total_steps=10,
                failed_steps=0,
                dast_live_status={"phase": "active_attack", "progress": 50},
            ),
            "running",
        )
        # Even if dast_live_status cleared briefly while finalize_scan persists, schedule.status='running' stays running
        self.assertEqual(
            DastService.compute_ci_execution_status(
                schedule_status="running",
                last_run_status="success",
                total_steps=10,
                failed_steps=0,
                dast_live_status=None,
            ),
            "running",
        )
        # Once schedule_status becomes completed and no live DAST phase remains, reflects passed/failed
        self.assertEqual(
            DastService.compute_ci_execution_status(
                schedule_status="completed",
                last_run_status="success",
                total_steps=10,
                failed_steps=0,
                dast_live_status=None,
            ),
            "passed",
        )
        self.assertEqual(
            DastService.compute_ci_execution_status(
                schedule_status="completed",
                last_run_status="failure",
                total_steps=10,
                failed_steps=2,
                dast_live_status=None,
            ),
            "failed",
        )

    def test_serialize_scan_summary(self):
        self.assertIsNone(DastService.serialize_scan_summary(None))
        row = SimpleNamespace(
            id=5,
            mode="active",
            status="completed",
            high_count=1,
            medium_count=2,
            low_count=3,
            info_count=4,
            total_alerts=10,
            scan_metrics={"active_progress": 100},
        )
        summary = DastService.serialize_scan_summary(row)
        self.assertEqual(summary["high_count"], 1)
        self.assertEqual(summary["total_alerts"], 10)
        self.assertEqual(summary["scan_metrics"], {"active_progress": 100})

    @patch("app.services.dast_service.requests.get")
    def test_third_party_cdns_and_fonts_excluded_from_dast(self, mock_get):
        self.assertTrue(is_dast_excluded_third_party("https://fonts.gstatic.com/robots.txt"))
        self.assertTrue(is_dast_excluded_third_party("https://fonts.googleapis.com/css2?family=Inter"))
        self.assertFalse(is_dast_excluded_third_party("http://flow-frontend/login"))
        self.assertFalse(is_dast_excluded_third_party("https://app.mockbank.io/login"))

        with self.assertRaises(ValueError):
            DastService.run_active_scan("https://fonts.gstatic.com")
        with self.assertRaises(ValueError):
            DastService.run_spider("https://fonts.gstatic.com")

        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "alerts": [
                {
                    "alert": "Content Security Policy (CSP) Header Not Set",
                    "risk": "Medium",
                    "cweid": "693",
                    "url": "https://fonts.gstatic.com/robots.txt",
                    "method": "GET",
                },
                {
                    "alert": "Cookie Without SameSite Attribute",
                    "risk": "Low",
                    "cweid": "1275",
                    "url": "http://flow-frontend/login",
                    "method": "GET",
                },
            ]
        }
        mock_get.return_value = resp
        alerts = DastService.fetch_alerts(["http://flow-frontend/login", "https://fonts.gstatic.com"])
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["url"], "http://flow-frontend/login")

    def test_rewrite_loopback_for_proxy_rewrites_8000_for_docker_zap(self):
        self.assertEqual(
            rewrite_loopback_for_proxy("http://127.0.0.1:8000/auth/login", "http://zap:8080"),
            "http://backend:8000/auth/login",
        )
        self.assertEqual(
            rewrite_loopback_for_proxy("http://localhost:8000/items?page=2", "http://flow-zap:8080"),
            "http://backend:8000/items?page=2",
        )

    def test_rewrite_loopback_for_proxy_preserves_external_and_local_proxy(self):
        self.assertEqual(
            rewrite_loopback_for_proxy("https://staging.example.com/api/v1/users", "http://zap:8080"),
            "https://staging.example.com/api/v1/users",
        )
        self.assertEqual(
            rewrite_loopback_for_proxy("http://127.0.0.1:8000/auth/login", "http://127.0.0.1:8080"),
            "http://127.0.0.1:8000/auth/login",
        )
        self.assertEqual(
            rewrite_loopback_for_proxy("http://127.0.0.1:8000/auth/login", None),
            "http://127.0.0.1:8000/auth/login",
        )

    def test_api_executor_and_flow_executor_wire_dast(self):
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app", "services"))
        api_exec_path = os.path.join(base_dir, "executors", "api_executor_service.py")
        flow_exec_path = os.path.join(base_dir, "flow_executor_service.py")

        for path in (api_exec_path, flow_exec_path):
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertIn("flow_session.proxies", content, f"Missing flow_session.proxies in {path}")
            self.assertIn("DastService.record_target_origin", content, f"Missing record_target_origin in {path}")
            self.assertIn("DastService.record_auth_headers", content, f"Missing record_auth_headers in {path}")
            self.assertIn("rewrite_loopback_for_proxy", content, f"Missing rewrite_loopback_for_proxy in {path}")
            self.assertIn("not dast_proxy_url", content, f"Missing cache bypass for DAST in {path}")

    def test_history_get_batches_surfaces_backend_api_dast_runs(self):
        hist_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app", "services", "history_service.py"))
        with open(hist_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("and_", content)
        self.assertIn("or_", content)
        self.assertIn("ModelClass.project_id == int(flow_id)", content)

    def test_normalize_origin_strips_default_ports(self):
        self.assertEqual(_normalize_origin("http://flow-frontend:80/api"), "http://flow-frontend")
        self.assertEqual(_normalize_origin("https://example.com:443/v1"), "https://example.com")
        self.assertEqual(_normalize_origin("http://backend:8000/auth/login"), "http://backend:8000")

    @patch("app.services.dast_service.time.sleep", return_value=None)
    @patch("app.services.dast_service.requests.get")
    def test_wait_passive_scan_requires_two_consecutive_zero_reads(self, mock_get, _mock_sleep):
        r0 = MagicMock()
        r0.content = b'{"recordsToScan":"0"}'
        r0.json.return_value = {"recordsToScan": "0"}
        r2 = MagicMock()
        r2.content = b'{"recordsToScan":"2"}'
        r2.json.return_value = {"recordsToScan": "2"}
        r0_b = MagicMock()
        r0_b.content = b'{"recordsToScan":"0"}'
        r0_b.json.return_value = {"recordsToScan": "0"}
        r0_c = MagicMock()
        r0_c.content = b'{"recordsToScan":"0"}'
        r0_c.json.return_value = {"recordsToScan": "0"}
        for r in (r0, r2, r0_b, r0_c):
            r.raise_for_status.return_value = None

        mock_get.side_effect = [r0, r2, r0_b, r0_c]
        remaining = DastService.wait_passive_scan(max_wait_seconds=10)
        self.assertEqual(remaining, 0)
        self.assertEqual(mock_get.call_count, 4)

    def test_flow_executor_only_reuses_batch_id_on_explicit_retry(self):
        flow_exec_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "app", "services", "flow_executor_service.py")
        )
        with open(flow_exec_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("if failed_item_ids:", content)
        start = content.index("current_session_retry_count = 0")
        end = content.index("if _base_batch_id:")
        block = content[start:end]
        # Verify both existing_batch_id and current_session_retry_count lookups stay strictly inside `if failed_item_ids:`
        self.assertIn("if failed_item_ids:", block)
        self.assertGreater(block.index("existing_batch_id = first_hist[0]"), block.index("if failed_item_ids:"))
        self.assertGreater(block.index("current_session_retry_count = (max_retry or 0) + 1"), block.index("if failed_item_ids:"))

    def test_flow_executor_tracks_active_node_transitions_in_redis(self):
        from app.services.flow_executor_service import FlowExecutorService

        store = {}
        ttls = {}

        class _FakePipe:
            def __init__(self):
                self.ops = []

            def srem(self, key, member):
                self.ops.append(("srem", key, member))
                return self

            def sadd(self, key, member):
                self.ops.append(("sadd", key, member))
                return self

            def expire(self, key, ttl):
                self.ops.append(("expire", key, ttl))
                return self

            def execute(self):
                for op, key, val in self.ops:
                    if op == "srem":
                        store.get(key, set()).discard(val)
                    elif op == "sadd":
                        store.setdefault(key, set()).add(val)
                    elif op == "expire":
                        ttls[key] = val

        class _FakeRedis:
            def pipeline(self):
                return _FakePipe()

            def srem(self, key, member):
                store.get(key, set()).discard(member)

            def delete(self, key):
                store.pop(key, None)

            def smembers(self, key):
                return set(store.get(key, set()))

        fake_rc = _FakeRedis()
        with patch.object(FlowExecutorService, "_get_exec_redis_client", return_value=fake_rc):
            FlowExecutorService._mark_node_active(99, "node_1", replace_node_id=None)
            self.assertEqual(FlowExecutorService.get_active_nodes(99), ["node_1"])
            self.assertEqual(ttls.get("exec_active_nodes:99"), 600)

            FlowExecutorService._mark_node_active(99, "node_2", replace_node_id="node_1")
            self.assertEqual(FlowExecutorService.get_active_nodes(99), ["node_2"])

            # Parallel branch runs node_3 concurrently alongside node_2
            FlowExecutorService._mark_node_active(99, "node_3", replace_node_id=None)
            self.assertEqual(FlowExecutorService.get_active_nodes(99), ["node_2", "node_3"])

            FlowExecutorService._mark_node_inactive(99, "node_2")
            self.assertEqual(FlowExecutorService.get_active_nodes(99), ["node_3"])

            FlowExecutorService._clear_active_nodes(99)
            self.assertEqual(FlowExecutorService.get_active_nodes(99), [])
