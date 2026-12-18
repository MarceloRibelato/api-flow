import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.company_models import CompanyDB
from app.models.feature_models import FeatureModel
from app.models.product_models import ProductModel
from app.models.user_models import UserDB
from app.schemas.flow_schemas import FlowSaveSchema
from app.services.flow_executor_service import FlowExecutorService
from app.services.flow_service import FlowService
from app.services.history_service import HistoryService


def _create_project_feature(db_session):
    company = CompanyDB(name="TestCo", cnpj="00000000000100")
    db_session.add(company)
    db_session.flush()

    user = UserDB(
        username="conduser",
        email="cond@example.com",
        hashed_password="x",
        company_id=company.id,
        role="admin",
    )
    db_session.add(user)
    db_session.flush()

    product = ProductModel(name="Cond Product", company_id=company.id)
    db_session.add(product)
    db_session.flush()

    feature = FeatureModel(name="Cond Feature", product_id=product.id)
    db_session.add(feature)
    db_session.commit()
    db_session.refresh(feature)
    return company, user, product, feature


def _make_api_card(name, url_path, should_fail=False):
    assertions = (
        [{"source": "statusCode", "operator": "equals", "target": 200}]
        if not should_fail
        else [{"source": "statusCode", "operator": "equals", "target": 999}]
    )
    return {
        "name": name,
        "nodeType": "api",
        "apiCalls": [
            {
                "id": f"call_{url_path}",
                "name": name,
                "method": "GET",
                "url": f"https://example.test/{url_path}",
                "assertions": assertions,
            }
        ],
    }


def test_flow_service_roundtrip_preserves_source_handle_with_custom_or_false_only_labels(db_session):
    company, user, _product, feature = _create_project_feature(db_session)

    payload = FlowSaveSchema(
        projectId=feature.id,
        flow_type="e2e",
        nodes=[
            {"id": "start", "type": "startNode", "position": {"x": 0, "y": 0}, "data": {"name": "Start", "nodeType": "start"}},
            {"id": "cond_1", "type": "custom", "position": {"x": 200, "y": 0}, "data": {"name": "IF Login", "nodeType": "condition", "conditionConfig": {"conditionType": "text_present", "target": "Painel"}}},
            {"id": "n_false", "type": "custom", "position": {"x": 450, "y": 100}, "data": {"name": "Tela Erro", "nodeType": "e2e"}},
            {"id": "cond_2", "type": "custom", "position": {"x": 200, "y": 250}, "data": {"name": "IF Custom", "nodeType": "condition"}},
            {"id": "n_custom_true", "type": "custom", "position": {"x": 450, "y": 220}, "data": {"name": "Logado", "nodeType": "e2e"}},
            {"id": "n_custom_false", "type": "custom", "position": {"x": 450, "y": 320}, "data": {"name": "Sem acesso", "nodeType": "e2e"}},
        ],
        edges=[
            {"id": "e1", "source": "cond_1", "target": "n_false", "sourceHandle": "false", "label": ""},
            {"id": "e2", "source": "cond_2", "target": "n_custom_true", "sourceHandle": "true", "label": "Logado"},
            {"id": "e3", "source": "cond_2", "target": "n_custom_false", "sourceHandle": "false", "label": "Sem acesso"},
        ],
        cardData={
            "cond_1": {"name": "IF Login", "nodeType": "condition", "conditionConfig": {"conditionType": "text_present", "target": "Painel"}},
            "n_false": {"name": "Tela Erro", "nodeType": "e2e"},
            "cond_2": {"name": "IF Custom", "nodeType": "condition"},
            "n_custom_true": {"name": "Logado", "nodeType": "e2e"},
            "n_custom_false": {"name": "Sem acesso", "nodeType": "e2e"},
        },
        is_definitive=True,
    )

    FlowService.save(db_session, payload, company.id, user.id)
    loaded = FlowService.load(db_session, feature.id, company.id)

    edges_by_id = {e["id"]: e for e in loaded["edges"]}
    assert edges_by_id["e1"]["sourceHandle"] == "false"
    assert edges_by_id["e1"]["label"] == "FALSE"
    assert edges_by_id["e2"]["sourceHandle"] == "true"
    assert edges_by_id["e2"]["label"] == "Logado"
    assert edges_by_id["e3"]["sourceHandle"] == "false"
    assert edges_by_id["e3"]["label"] == "Sem acesso"


def test_condition_executes_true_and_false_custom_portuguese_labels(db_session):
    company, user, product, feature = _create_project_feature(db_session)
    executed_urls = []

    def fake_request(method, url, **kwargs):
        executed_urls.append(url)
        resp = MagicMock()
        resp.status_code = 200
        resp.reason = "OK"
        resp.headers = {}
        resp.text = '{"ok": true}'
        resp.json.return_value = {"ok": True}
        return resp

    flow_meta = {"id": 10, "name": "Cond Flow", "project_id": feature.id, "flow_type": "api"}
    nodes = [
        {"id": "start", "type": "startNode", "position": {"x": 0, "y": 0}, "data": {"name": "Start", "nodeType": "start"}},
        {"id": "cond", "type": "custom", "position": {"x": 200, "y": 0}, "data": {"name": "Check Role", "nodeType": "condition", "conditionConfig": {"conditionType": "var_equals", "target": "{{ROLE}}", "expectedValue": "admin"}}},
        {"id": "yes_node", "type": "custom", "position": {"x": 400, "y": -50}, "data": {"name": "Admin", "nodeType": "api"}},
        {"id": "no_node", "type": "custom", "position": {"x": 400, "y": 80}, "data": {"name": "Guest", "nodeType": "api"}},
    ]
    edges = [
        {"id": "e_start", "source": "start", "target": "cond"},
        {"id": "e_true", "source": "cond", "target": "yes_node", "sourceHandle": "true", "label": "Sim"},
        {"id": "e_false", "source": "cond", "target": "no_node", "sourceHandle": "false", "label": "Não"},
    ]
    card_data = {
        "cond": {"name": "Check Role", "nodeType": "condition", "conditionConfig": {"conditionType": "var_equals", "target": "{{ROLE}}", "expectedValue": "admin"}},
        "yes_node": _make_api_card("Admin", "admin-route"),
        "no_node": _make_api_card("Guest", "guest-route"),
    }

    with patch("app.services.flow_service.FlowService.load") as mock_load, \
         patch("requests.Session.request", side_effect=fake_request):
        mock_load.return_value = {"id": 10, "project_id": feature.id, "flow_type": "api", "nodes": nodes, "edges": edges, "cardData": card_data}

        executed_urls.clear()
        s_t, f_t = FlowExecutorService.execute_flow_logic(
            db_session, flow_meta, product.id, None, company.id, {"ROLE": "admin"}, feature_name=feature.name, user_id=user.id
        )
        assert f_t == 0
        assert s_t >= 2
        assert executed_urls == ["https://example.test/admin-route"]

        executed_urls.clear()
        s_f, f_f = FlowExecutorService.execute_flow_logic(
            db_session, flow_meta, product.id, None, company.id, {"ROLE": "guest"}, feature_name=feature.name, user_id=user.id
        )
        assert f_f == 0
        assert s_f >= 2
        assert executed_urls == ["https://example.test/guest-route"]


def test_condition_branch_fanout_executes_all_downstream_flows_even_if_first_fails(db_session):
    company, user, product, feature = _create_project_feature(db_session)
    executed_urls = []

    def fake_request(method, url, **kwargs):
        executed_urls.append(url)
        resp = MagicMock()
        resp.status_code = 200
        resp.reason = "OK"
        resp.headers = {}
        resp.text = '{"ok": true}'
        resp.json.return_value = {"ok": True}
        return resp

    flow_meta = {"id": 11, "name": "Fanout Flow", "project_id": feature.id, "flow_type": "api"}
    nodes = [
        {"id": "start", "type": "startNode", "position": {"x": 0, "y": 0}, "data": {"name": "Start", "nodeType": "start"}},
        {"id": "cond", "type": "custom", "position": {"x": 150, "y": 0}, "data": {"name": "IF", "nodeType": "condition", "conditionConfig": {"conditionType": "var_is_not_empty", "target": "{{TOKEN}}"}}},
        {"id": "hub", "type": "custom", "position": {"x": 300, "y": 0}, "data": {"name": "Hub", "nodeType": "api"}},
        {"id": "flow_1", "type": "custom", "position": {"x": 500, "y": -80}, "data": {"name": "Flow 1", "nodeType": "api"}},
        {"id": "flow_2", "type": "custom", "position": {"x": 500, "y": 80}, "data": {"name": "Flow 2", "nodeType": "api"}},
    ]
    edges = [
        {"id": "e0", "source": "start", "target": "cond"},
        {"id": "e1", "source": "cond", "target": "hub", "sourceHandle": "true", "label": "TRUE"},
        {"id": "e2", "source": "hub", "target": "flow_1"},
        {"id": "e3", "source": "hub", "target": "flow_2"},
    ]
    card_data = {
        "cond": {"name": "IF", "nodeType": "condition", "conditionConfig": {"conditionType": "var_is_not_empty", "target": "{{TOKEN}}"}},
        "hub": _make_api_card("Hub", "hub"),
        "flow_1": _make_api_card("Flow 1", "flow-1", should_fail=True),
        "flow_2": _make_api_card("Flow 2", "flow-2", should_fail=False),
    }

    with patch("app.services.flow_service.FlowService.load") as mock_load, \
         patch("requests.Session.request", side_effect=fake_request):
        mock_load.return_value = {"id": 11, "project_id": feature.id, "flow_type": "api", "nodes": nodes, "edges": edges, "cardData": card_data}
        s, f = FlowExecutorService.execute_flow_logic(
            db_session, flow_meta, product.id, None, company.id, {"TOKEN": "abc"}, feature_name=feature.name, user_id=user.id
        )

    assert "https://example.test/flow-1" in executed_urls
    assert "https://example.test/flow-2" in executed_urls
    assert executed_urls.count("https://example.test/hub") == 2
    assert f == 1
    assert s >= 3


def test_condition_error_or_history_failure_does_not_abort_sibling_paths(db_session):
    company, user, product, feature = _create_project_feature(db_session)
    executed_urls = []

    def fake_request(method, url, **kwargs):
        executed_urls.append(url)
        resp = MagicMock()
        resp.status_code = 200
        resp.reason = "OK"
        resp.headers = {}
        resp.text = '{"ok": true}'
        resp.json.return_value = {"ok": True}
        return resp

    flow_meta = {"id": 12, "name": "Sibling Flow", "project_id": feature.id, "flow_type": "api"}
    nodes = [
        {"id": "start", "type": "startNode", "position": {"x": 0, "y": 0}, "data": {"name": "Start", "nodeType": "start"}},
        {"id": "cond", "type": "custom", "position": {"x": 200, "y": -80}, "data": {"name": "IF Broken", "nodeType": "condition", "conditionConfig": {"conditionType": "text_present", "target": "X" * 350, "timeoutMs": "3.5"}}},
        {"id": "after_cond", "type": "custom", "position": {"x": 450, "y": -80}, "data": {"name": "After False", "nodeType": "api"}},
        {"id": "sibling", "type": "custom", "position": {"x": 200, "y": 120}, "data": {"name": "Other Flow", "nodeType": "api"}},
    ]
    edges = [
        {"id": "e1", "source": "start", "target": "cond"},
        {"id": "e2", "source": "cond", "target": "after_cond", "sourceHandle": "false", "label": "FALSE"},
        {"id": "e3", "source": "start", "target": "sibling"},
    ]
    card_data = {
        "cond": {"name": "IF Broken", "nodeType": "condition", "conditionConfig": {"conditionType": "text_present", "target": "X" * 350, "timeoutMs": "3.5"}},
        "after_cond": _make_api_card("After False", "after-false"),
        "sibling": _make_api_card("Other Flow", "sibling-flow"),
    }

    orig_save_batch = HistoryService.save_batch
    def flaky_save_batch(db, histories, uid):
        for h in histories:
            if h.node_id == "cond":
                raise RuntimeError("Simulated control history write failure")
        return orig_save_batch(db, histories, uid)

    with patch("app.services.flow_service.FlowService.load") as mock_load, \
         patch("requests.Session.request", side_effect=fake_request), \
         patch("app.services.history_service.HistoryService.save_batch", side_effect=flaky_save_batch):
        mock_load.return_value = {"id": 12, "project_id": feature.id, "flow_type": "api", "nodes": nodes, "edges": edges, "cardData": card_data}
        s, f = FlowExecutorService.execute_flow_logic(
            db_session, flow_meta, product.id, None, company.id, {}, feature_name=feature.name, user_id=user.id
        )

    assert "https://example.test/after-false" in executed_urls
    assert "https://example.test/sibling-flow" in executed_urls
    assert s == 2
    assert f == 0


def test_condition_inside_loop_runs_on_every_iteration_and_truncates_long_target(db_session):
    company, user, product, feature = _create_project_feature(db_session)
    executed_urls = []

    def fake_request(method, url, **kwargs):
        executed_urls.append(url)
        resp = MagicMock()
        resp.status_code = 200
        resp.reason = "OK"
        resp.headers = {}
        resp.text = '{"ok": true}'
        resp.json.return_value = {"ok": True}
        return resp

    long_target = "V" * 340
    flow_meta = {"id": 13, "name": "Loop Cond Flow", "project_id": feature.id, "flow_type": "api"}
    nodes = [
        {"id": "loop_1", "type": "custom", "position": {"x": 0, "y": 0}, "data": {"name": "Repeat 3x", "nodeType": "loop", "loopConfig": {"loopType": "repeat_count", "count": 3}}},
        {"id": "cond_1", "type": "custom", "position": {"x": 200, "y": 0}, "data": {"name": "IF Empty", "nodeType": "condition", "conditionConfig": {"conditionType": "var_is_empty", "target": "{{MISSING_VAR}}"}}},
        {"id": "body_node", "type": "custom", "position": {"x": 400, "y": 0}, "data": {"name": "Body Step", "nodeType": "api"}},
        {"id": "done_node", "type": "custom", "position": {"x": 200, "y": 150}, "data": {"name": "Done Step", "nodeType": "api"}},
    ]
    edges = [
        {"id": "e1", "source": "loop_1", "target": "cond_1", "sourceHandle": "loop", "label": "LOOP"},
        {"id": "e2", "source": "cond_1", "target": "body_node", "sourceHandle": "true", "label": "TRUE"},
        {"id": "e3", "source": "loop_1", "target": "done_node", "sourceHandle": "done", "label": "DONE"},
    ]
    card_data = {
        "loop_1": {"name": "Repeat 3x", "nodeType": "loop", "loopConfig": {"loopType": "repeat_count", "count": 3}},
        "cond_1": {"name": "IF Empty", "nodeType": "condition", "conditionConfig": {"conditionType": "var_is_empty", "target": "{{MISSING_VAR}}"}},
        "body_node": _make_api_card("Body Step", "loop-body"),
        "done_node": _make_api_card(long_target, "loop-done"),
    }

    with patch("app.services.flow_service.FlowService.load") as mock_load, \
         patch("requests.Session.request", side_effect=fake_request):
        mock_load.return_value = {"id": 13, "project_id": feature.id, "flow_type": "api", "nodes": nodes, "edges": edges, "cardData": card_data}
        s, f = FlowExecutorService.execute_flow_logic(
            db_session, flow_meta, product.id, None, company.id, {}, feature_name=feature.name, user_id=user.id
        )

    assert f == 0
    assert executed_urls.count("https://example.test/loop-body") == 3
    assert executed_urls.count("https://example.test/loop-done") == 1
    assert s >= 4


def test_playwright_and_appium_evaluate_condition_handle_non_int_timeout():
    import asyncio
    from app.services.playwright_executor_service import PlaywrightExecutorService
    from app.services.appium_executor_service import AppiumExecutorService

    pw = PlaywrightExecutorService()
    pw._page = MagicMock()
    pw._page.url = "https://example.test/dashboard"
    res_pw = asyncio.run(pw.evaluate_condition({
        "conditionType": "url_contains",
        "target": "dashboard",
        "timeoutMs": "3.5",
    }))
    assert res_pw is True

    app_exec = AppiumExecutorService()
    app_exec._driver = MagicMock()
    app_exec._driver.page_source = "<TextView text='Bem-vindo' />"
    res_app = app_exec.evaluate_condition_sync({
        "conditionType": "text_present",
        "target": "Bem-vindo",
        "timeoutMs": "invalid_ms",
    })
    assert res_app is True


def test_condition_unwraps_dict_variables_from_get_merged_variables(db_session):
    """Variables shaped like {'name': ..., 'value': ..., 'type': ...} must unwrap cleanly to TRUE."""
    company, user, product, feature = _create_project_feature(db_session)
    executed_urls = []

    def fake_request(method, url, **kwargs):
        executed_urls.append(url)
        resp = MagicMock()
        resp.status_code = 200
        resp.reason = "OK"
        resp.headers = {}
        resp.text = '{"ok": true}'
        resp.json.return_value = {"ok": True}
        return resp

    dict_vars = {
        "ROLE": {"name": "ROLE", "value": "admin", "type": "static"},
        "USER_MSG": {"name": "USER_MSG", "value": "Welcome admin user", "type": "static"},
    }
    flow_meta = {"id": 20, "name": "Dict Var Flow", "project_id": feature.id, "flow_type": "api"}
    nodes = [
        {"id": "start", "type": "startNode", "position": {"x": 0, "y": 0}, "data": {"name": "Start", "nodeType": "start"}},
        {"id": "cond_eq", "type": "custom", "position": {"x": 200, "y": 0}, "data": {"name": "IF ROLE admin", "nodeType": "condition"}},
        {"id": "cond_contains", "type": "custom", "position": {"x": 400, "y": 0}, "data": {"name": "IF MSG contains", "nodeType": "condition"}},
        {"id": "cond_not_empty", "type": "custom", "position": {"x": 600, "y": 0}, "data": {"name": "IF ROLE non-empty", "nodeType": "condition"}},
        {"id": "true_leaf", "type": "custom", "position": {"x": 800, "y": 0}, "data": {"name": "True Leaf", "nodeType": "api"}},
        {"id": "false_leaf", "type": "custom", "position": {"x": 400, "y": 150}, "data": {"name": "False Leaf", "nodeType": "api"}},
    ]
    edges = [
        {"id": "e1", "source": "start", "target": "cond_eq"},
        {"id": "e2", "source": "cond_eq", "target": "cond_contains", "sourceHandle": "true", "label": "TRUE"},
        {"id": "e3", "source": "cond_eq", "target": "false_leaf", "sourceHandle": "false", "label": "FALSE"},
        {"id": "e4", "source": "cond_contains", "target": "cond_not_empty", "sourceHandle": "true", "label": "TRUE"},
        {"id": "e5", "source": "cond_not_empty", "target": "true_leaf", "sourceHandle": "true", "label": "TRUE"},
    ]
    card_data = {
        "cond_eq": {
            "name": "IF ROLE admin",
            "nodeType": "condition",
            "conditionConfig": {"conditionType": "var_equals", "target": "{{ROLE}}", "expectedValue": "admin"},
        },
        "cond_contains": {
            "name": "IF MSG contains",
            "nodeType": "condition",
            "conditionConfig": {"conditionType": "var_contains", "target": "USER_MSG", "expectedValue": "admin"},
        },
        "cond_not_empty": {
            "name": "IF ROLE non-empty",
            "nodeType": "condition",
            "conditionConfig": {"conditionType": "var_is_not_empty", "target": "ROLE"},
        },
        "true_leaf": _make_api_card("True Leaf", "true-leaf"),
        "false_leaf": _make_api_card("False Leaf", "false-leaf"),
    }

    with patch("app.services.flow_service.FlowService.load") as mock_load, \
         patch("requests.Session.request", side_effect=fake_request):
        mock_load.return_value = {"id": 20, "project_id": feature.id, "flow_type": "api", "nodes": nodes, "edges": edges, "cardData": card_data}
        s, f = FlowExecutorService.execute_flow_logic(
            db_session, flow_meta, product.id, None, company.id, dict_vars, feature_name=feature.name, user_id=user.id
        )

    assert "https://example.test/true-leaf" in executed_urls
    assert "https://example.test/false-leaf" not in executed_urls
    assert s == 4
    assert f == 0


def test_stale_empty_node_condition_does_not_shadow_saved_card_condition(db_session):
    """Empty node.data.conditionConfig must never overwrite saved non-empty cardData conditionConfig."""
    company, user, product, feature = _create_project_feature(db_session)
    save_payload = FlowSaveSchema(
        projectId=feature.id,
        flowId=None,
        flow_type="api",
        nodes=[
            {
                "id": "cond_saved",
                "type": "custom",
                "position": {"x": 150, "y": 0},
                "data": {
                    "name": "Saved Cond",
                    "nodeType": "condition",
                    "conditionConfig": {"conditionType": "var_equals", "target": "", "expectedValue": ""},
                },
            }
        ],
        edges=[],
        cardData={
            "cond_saved": {
                "name": "Saved Cond",
                "nodeType": "condition",
                "conditionConfig": {"conditionType": "var_equals", "target": "{{STATUS}}", "expectedValue": "OK"},
            }
        },
    )
    saved = FlowService.save(db_session, save_payload, company.id, user.id)
    loaded = FlowService.load(db_session, feature.id, company.id)
    loaded_node = next(n for n in loaded["nodes"] if n["id"] == "cond_saved")
    assert loaded_node["data"]["conditionConfig"]["target"] == "{{STATUS}}"
    assert loaded["cardData"]["cond_saved"]["conditionConfig"]["expectedValue"] == "OK"

    # Also verify FlowExecutorService._resolve_condition_config ignores empty node config in favor of cardData
    resolved = FlowExecutorService._resolve_condition_config(
        {"conditionConfig": {"conditionType": "var_equals", "target": "", "expectedValue": ""}},
        {"conditionConfig": {"conditionType": "var_equals", "target": "{{STATUS}}", "expectedValue": "OK"}},
    )
    assert resolved["target"] == "{{STATUS}}"
    assert resolved["expectedValue"] == "OK"


def test_playwright_evaluate_condition_checks_nth_visibility_and_frames():
    """If .nth(0) is hidden and .nth(1) is visible (or text is in an iframe), evaluate_condition returns True."""
    import asyncio
    from app.services.playwright_executor_service import PlaywrightExecutorService

    pw = PlaywrightExecutorService()
    pw._page = MagicMock()
    pw._page.url = "https://example.test/home"
    pw._page.frames = []

    hidden_item = MagicMock()
    hidden_item.is_visible = AsyncMock(return_value=False)
    visible_item = MagicMock()
    visible_item.is_visible = AsyncMock(return_value=True)

    main_loc = MagicMock()
    main_loc.count = AsyncMock(return_value=2)
    main_loc.nth = MagicMock(side_effect=lambda i: hidden_item if i == 0 else visible_item)
    pw._page.get_by_text = MagicMock(return_value=main_loc)

    res = asyncio.run(pw.evaluate_condition({
        "conditionType": "text_present",
        "target": "Sucesso",
        "timeoutMs": 500,
    }))
    assert res is True
    assert pw._last_condition_detail.get("actual_value") == "Sucesso"

    # Also test text inside an iframe when main page has 0 matches
    empty_loc = MagicMock()
    empty_loc.count = AsyncMock(return_value=0)
    pw._page.get_by_text = MagicMock(return_value=empty_loc)

    iframe_item = MagicMock()
    iframe_item.is_visible = AsyncMock(return_value=True)
    iframe_loc = MagicMock()
    iframe_loc.count = AsyncMock(return_value=1)
    iframe_loc.nth = MagicMock(return_value=iframe_item)
    iframe_mock = MagicMock()
    iframe_mock.get_by_text = MagicMock(return_value=iframe_loc)
    pw._page.frames = [iframe_mock]

    res_frame = asyncio.run(pw.evaluate_condition({
        "conditionType": "text_present",
        "target": "Dentro do Iframe",
        "timeoutMs": 500,
    }))
    assert res_frame is True


def test_appium_evaluate_condition_unescapes_html_entities_and_whitespace():
    from app.services.appium_executor_service import AppiumExecutorService

    app_exec = AppiumExecutorService()
    app_exec._driver = MagicMock()
    app_exec._driver.current_package = "com.demo.app"
    app_exec._driver.current_activity = ".MainActivity"
    app_exec._driver.page_source = "<TextView text='Ação &amp; Teste   Concluído' />"

    res = app_exec.evaluate_condition_sync({
        "conditionType": "text_present",
        "target": "Ação & Teste Concluído",
        "timeoutMs": 500,
    })
    assert res is True
    assert "Ação & Teste Concluído" in (app_exec._last_condition_detail.get("actual_value") or "")


def test_if_pause_recheck_and_continue_switches_false_to_true_branch(db_session):
    """Pause-on-IF loop must publish pause state, process 'recheck' override, re-evaluate to TRUE, and execute TRUE branch."""
    company, user, product, feature = _create_project_feature(db_session)
    executed_urls = []
    published_states = []
    commands_queue = [
        {"action": "recheck", "condition_type": "var_equals", "target": "{{ROLE}}", "expected_value": "admin"},
        {"action": "continue"},
    ]

    def fake_request(method, url, **kwargs):
        executed_urls.append(url)
        resp = MagicMock()
        resp.status_code = 200
        resp.reason = "OK"
        resp.headers = {}
        resp.text = '{"ok": true}'
        resp.json.return_value = {"ok": True}
        return resp

    flow_meta = {"id": 21, "name": "Pause IF Flow", "project_id": feature.id, "flow_type": "api"}
    nodes = [
        {"id": "start", "type": "startNode", "position": {"x": 0, "y": 0}, "data": {"name": "Start", "nodeType": "start"}},
        {"id": "cond_pause", "type": "custom", "position": {"x": 200, "y": 0}, "data": {"name": "IF Pause", "nodeType": "condition"}},
        {"id": "true_branch", "type": "custom", "position": {"x": 450, "y": -60}, "data": {"name": "True Target", "nodeType": "api"}},
        {"id": "false_branch", "type": "custom", "position": {"x": 450, "y": 80}, "data": {"name": "False Target", "nodeType": "api"}},
    ]
    edges = [
        {"id": "e1", "source": "start", "target": "cond_pause"},
        {"id": "e2", "source": "cond_pause", "target": "true_branch", "sourceHandle": "true", "label": "TRUE"},
        {"id": "e3", "source": "cond_pause", "target": "false_branch", "sourceHandle": "false", "label": "FALSE"},
    ]
    card_data = {
        "cond_pause": {
            "name": "IF Pause",
            "nodeType": "condition",
            "conditionConfig": {
                "conditionType": "var_equals",
                "target": "{{ROLE}}",
                "expectedValue": "wrong_role",
                "pauseForValidation": True,
            },
        },
        "true_branch": _make_api_card("True Target", "true-target"),
        "false_branch": _make_api_card("False Target", "false-target"),
    }

    with patch("app.services.flow_service.FlowService.load") as mock_load, \
         patch("requests.Session.request", side_effect=fake_request), \
         patch("app.services.flow_executor_service.FlowExecutorService._is_execution_cancelled", return_value=False), \
         patch("app.services.flow_executor_service.FlowExecutorService.is_pause_on_if_enabled", return_value=False), \
         patch("app.services.flow_executor_service.FlowExecutorService.set_if_pause_state", side_effect=lambda sid, st: published_states.append(dict(st))), \
         patch("app.services.flow_executor_service.FlowExecutorService.pop_if_command", side_effect=lambda sid: commands_queue.pop(0) if commands_queue else None), \
         patch("app.services.flow_executor_service.FlowExecutorService.clear_if_pause_state"):
        mock_load.return_value = {"id": 21, "project_id": feature.id, "flow_type": "api", "nodes": nodes, "edges": edges, "cardData": card_data}
        s, f = FlowExecutorService.execute_flow_logic(
            db_session,
            flow_meta,
            product.id,
            None,
            company.id,
            {"ROLE": {"name": "ROLE", "value": "admin", "type": "static"}},
            feature_name=feature.name,
            schedule_id=987,
            user_id=user.id,
        )

    assert len(published_states) == 2
    assert published_states[0]["evaluated_result"] is False
    assert published_states[0]["branch"] == "FALSE"
    assert published_states[1]["evaluated_result"] is True
    assert published_states[1]["branch"] == "TRUE"
    assert "https://example.test/true-target" in executed_urls
    assert "https://example.test/false-branch" not in executed_urls
    assert s == 2
    assert f == 0
