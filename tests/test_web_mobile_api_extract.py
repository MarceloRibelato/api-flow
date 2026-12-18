import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.company_models import CompanyDB
from app.models.environment_model import Environment
from app.models.product_models import ProductModel
from app.models.variable_model import Variable
from app.services.appium_executor_service import AppiumExecutorService
from app.services.appium_inspector_service import AppiumInspectorService, _active_sessions as mobile_sessions
from app.services.web_inspector_service import WebInspectorService, _WebInspectorServiceImpl, _active_sessions as web_sessions


def _setup_product_and_env(db_session):
    company = CompanyDB(name="ExtractCo", cnpj="22222222000122")
    db_session.add(company)
    db_session.flush()

    product = ProductModel(name="Extract Product", company_id=company.id)
    db_session.add(product)
    db_session.flush()

    env = Environment(name="QA", project_id=product.id)
    db_session.add(env)
    db_session.commit()
    db_session.refresh(env)
    return company, product, env


def test_appium_set_variable_context_preserves_env_id_and_persists_extract(db_session):
    _, product, env = _setup_product_and_env(db_session)

    executor = AppiumExecutorService()
    executor.set_variable_context(
        variables={"BASE": "https://api.example.test"},
        db=db_session,
        product_id=product.id,
        env_id=env.id,
    )
    # AppiumInspectorService.interact omits env_id when refreshing session vars
    executor.set_variable_context(variables={"TOKEN": "old"}, db=db_session)
    assert executor._env_id == env.id

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.headers = {"content-type": "application/json"}
    fake_resp.text = '{"access_token": "mob_tok_999"}'
    fake_resp.json.return_value = {"access_token": "mob_tok_999"}

    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.request.return_value = fake_resp

    with patch("httpx.Client", return_value=fake_client):
        result = executor._execute_api_step_sync(
            {"id": "step_1", "type": "api_request", "name": "Login API"},
            {
                "method": "POST",
                "url": "{{BASE}}/login",
                "extracts": '[{"source":"body","property":"access_token","variable":"AUTH_TOKEN"}]',
            },
            db=db_session,
        )

    assert result["status"] == 200
    assert result["extracted"] == {"AUTH_TOKEN": "mob_tok_999"}

    saved = (
        db_session.query(Variable)
        .filter(
            Variable.project_id == product.id,
            Variable.environment_id == env.id,
            Variable.name == "AUTH_TOKEN",
        )
        .first()
    )
    assert saved is not None
    assert saved.value == "mob_tok_999"


def test_appium_inspector_start_session_resolves_fallback_env_and_project(db_session):
    _, product, env = _setup_product_and_env(db_session)
    db_session.add(
        Variable(
            name="API_HOST",
            value="https://mobile.example.test",
            type="static",
            project_id=product.id,
            environment_id=env.id,
        )
    )
    db_session.commit()

    sid = "mob_sess_test_env"
    mobile_sessions.pop(sid, None)
    try:
        with patch.object(AppiumExecutorService, "start_sync", return_value=None), \
             patch.object(AppiumInspectorService, "get_snapshot", return_value={"image_b64": "", "tree": []}), \
             patch("app.services.appium_inspector_service.redis_client.set"):
            AppiumInspectorService.start_session(
                session_id=sid,
                db=db_session,
                product_id=product.id,
                steps=[],
                environment_id=None,
            )

        exec_inst = mobile_sessions[sid]
        assert exec_inst._env_id == env.id
        assert exec_inst._product_id == product.id
        assert "API_HOST" in exec_inst._variables
    finally:
        mobile_sessions.pop(sid, None)


def test_web_inspector_start_session_and_interact_api_extracts_to_env(db_session):
    _, product, env = _setup_product_and_env(db_session)
    db_session.add(
        Variable(
            name="API_URL",
            value="https://web.example.test",
            type="static",
            project_id=product.id,
            environment_id=env.id,
        )
    )
    db_session.commit()

    sid = "web_sess_test_extract"
    web_sessions.pop(sid, None)

    fake_page = MagicMock()
    fake_page.on = MagicMock()
    fake_page.close = AsyncMock()
    fake_context = MagicMock()
    fake_context.add_init_script = AsyncMock()
    fake_context.new_page = AsyncMock(return_value=fake_page)
    fake_context.close = AsyncMock()
    fake_browser = MagicMock()
    fake_browser.new_context = AsyncMock(return_value=fake_context)

    fake_http_resp = MagicMock()
    fake_http_resp.status_code = 200
    fake_http_resp.headers = {"content-type": "application/json"}
    fake_http_resp.text = '{"driver_id": 42}'
    fake_http_resp.json.return_value = {"driver_id": 42}

    fake_async_client = MagicMock()
    fake_async_client.__aenter__ = AsyncMock(return_value=fake_async_client)
    fake_async_client.__aexit__ = AsyncMock(return_value=False)
    fake_async_client.request = AsyncMock(return_value=fake_http_resp)

    async def _run():
        with patch.object(_WebInspectorServiceImpl, "_get_shared_browser", new=AsyncMock(return_value=fake_browser)), \
             patch.object(_WebInspectorServiceImpl, "get_snapshot", new=AsyncMock(return_value=({"url": "", "tree": []}, b""))), \
             patch("app.services.web_inspector_service.ensure_ephemeral_observer", new=AsyncMock()):
            await WebInspectorService.start_session(
                session_id=sid,
                db=db_session,
                product_id=product.id,
                environment_id=None,
            )

        assert web_sessions[sid]["environment_id"] == env.id
        assert web_sessions[sid]["persist_project_id"] == product.id
        assert "API_URL" in web_sessions[sid]["variables"]

        with patch("app.services.web_inspector_service.ensure_ephemeral_observer", new=AsyncMock()), \
             patch("httpx.AsyncClient", return_value=fake_async_client):
            res, _ = await WebInspectorService.interact(
                session_id=sid,
                action={
                    "type": "api_request",
                    "name": "Create Driver",
                    "properties": {
                        "method": "POST",
                        "url": "{{API_URL}}/drivers",
                        "extractions": '[{"source":"body","property":"driver_id","variable":"CREATED_DRIVER_ID"}]',
                    },
                },
                return_snapshot=False,
                db=db_session,
            )
        return res

    try:
        res = asyncio.run(_run())
        assert res["extracted"] == {"CREATED_DRIVER_ID": "42"}

        saved = (
            db_session.query(Variable)
            .filter(
                Variable.project_id == product.id,
                Variable.environment_id == env.id,
                Variable.name == "CREATED_DRIVER_ID",
            )
            .first()
        )
        assert saved is not None
        assert saved.value == "42"
    finally:
        web_sessions.pop(sid, None)


def test_extraction_engine_normalizes_braces_body_prefix_and_plain_text(db_session):
    from app.services.extraction_engine import (
        collect_extract_rules,
        extract_value,
        persist_extracted_vars,
        resolve_json_path,
    )

    _, product, env = _setup_product_and_env(db_session)

    # 1. Strip {{...}} template braces on variable name & fallback body./response. prefix
    var_name, val = extract_value(
        {"source": "body", "property": "body.data.token", "variable": " {{auth_token}} "},
        {},
        {"data": {"token": "jwt_abc"}},
    )
    assert var_name == "AUTH_TOKEN"
    assert val == "jwt_abc"

    # 2. When JSON literally contains a top-level "body" key, exact traversal wins
    assert resolve_json_path({"body": {"id": 99}, "id": 1}, "body.id") == 99

    # 3. Plain-text response body extraction with empty property
    var_name2, val2 = extract_value(
        {"source": "body", "property": "", "variable": "{{RAW_OUT}}"},
        {},
        None,
        resp_status=200,
        resp_text="plain-ok",
    )
    assert var_name2 == "RAW_OUT"
    assert val2 == "plain-ok"

    # 4. collect_extract_rules parses JSON-stringified extracts cleanly
    rules = collect_extract_rules(
        {"extracts": '[{"source":"body","property":"token","variable":"T1"}]'},
        {"extractions": '[{"source":"header","property":"X-Id","variable":"H1"}]'},
    )
    assert len(rules) == 2
    assert rules[0]["variable"] == "T1"
    assert rules[1]["variable"] == "H1"

    # 5. persist_extracted_vars strips {{...}} too
    persist_extracted_vars({"{{FRESH_VAR}}": "val_1"}, db=db_session, product_id=product.id, env_id=env.id)
    saved = (
        db_session.query(Variable)
        .filter(
            Variable.project_id == product.id,
            Variable.environment_id == env.id,
            Variable.name == "FRESH_VAR",
        )
        .first()
    )
    assert saved is not None
    assert saved.value == "val_1"

