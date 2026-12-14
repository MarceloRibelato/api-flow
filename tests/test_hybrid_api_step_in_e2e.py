from unittest.mock import AsyncMock, MagicMock, patch

from app.models.company_models import CompanyDB
from app.models.feature_models import FeatureModel
from app.models.product_models import ProductModel
from app.models.user_models import UserDB
from app.services.appium_executor_service import AppiumExecutorService
from app.services.flow_executor_service import FlowExecutorService


def _setup_feature(db_session):
    company = CompanyDB(name="HybridCo", cnpj="11111111000111")
    db_session.add(company)
    db_session.flush()

    user = UserDB(
        username="hybriduser",
        email="hybrid@example.com",
        hashed_password="x",
        company_id=company.id,
        role="admin",
    )
    db_session.add(user)
    db_session.flush()

    product = ProductModel(name="Hybrid Product", company_id=company.id)
    db_session.add(product)
    db_session.flush()

    feature = FeatureModel(name="Hybrid Feature", product_id=product.id)
    db_session.add(feature)
    db_session.commit()
    db_session.refresh(feature)
    return company, user, product, feature


def test_web_node_executes_inline_api_request_and_forwards_extracted_var_to_ui(db_session):
    company, user, product, feature = _setup_feature(db_session)
    seen_e2e_steps = []

    def fake_request(method, url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.reason = "OK"
        resp.headers = {"content-type": "application/json"}
        resp.text = '{"session_token": "tok_web_123"}'
        resp.json.return_value = {"session_token": "tok_web_123"}
        return resp

    fake_pw = MagicMock()
    fake_pw.start = AsyncMock()
    fake_pw.stop = AsyncMock()
    fake_pw.pop_captured_requests.return_value = []

    async def fake_execute_step(step_data, capture_screenshot=False, db=None, user_id=None):
        seen_e2e_steps.append(step_data)
        return {"status": 200, "reason": "OK", "text": "Typed ok"}

    fake_pw.execute_step = AsyncMock(side_effect=fake_execute_step)

    flow_meta = {"id": 50, "name": "Web Hybrid", "project_id": feature.id, "flow_type": "e2e"}
    nodes = [{"id": "n_web", "type": "custom", "position": {"x": 0, "y": 0}, "data": {"name": "Login Web", "nodeType": "e2e"}}]
    card_data = {
        "n_web": {
            "name": "Login Web",
            "nodeType": "e2e",
            "apiCalls": [{"id": "bg_ignored", "name": "BG", "method": "GET", "url": "https://example.test/ignored"}],
            "e2eSteps": [
                {
                    "id": "s_api",
                    "type": "api_request",
                    "name": "Seed Token",
                    "properties": {
                        "method": "POST",
                        "url": "https://api.example.test/token",
                        "extracts": '[{"source":"body","property":"session_token","variable":"TOKEN"}]',
                        "assertions": '[{"source":"statusCode","operator":"equals","target":200}]',
                    },
                },
                {
                    "id": "s_ui",
                    "type": "type",
                    "name": "Fill Token",
                    "properties": {"selector": "#token", "value": "{{TOKEN}}"},
                },
            ],
        }
    }

    with patch("app.services.flow_service.FlowService.load") as mock_load, \
         patch("requests.Session.request", side_effect=fake_request) as mock_req, \
         patch("app.services.playwright_executor_service.PlaywrightExecutorService", return_value=fake_pw):
        mock_load.return_value = {"id": 50, "project_id": feature.id, "flow_type": "e2e", "nodes": nodes, "edges": [], "cardData": card_data}
        s, f = FlowExecutorService.execute_flow_logic(
            db_session, flow_meta, product.id, None, company.id, {}, feature_name=feature.name, user_id=user.id
        )

    assert f == 0
    assert s == 2
    assert mock_req.call_count == 1
    assert mock_req.call_args[0][1] == "https://api.example.test/token"
    assert len(seen_e2e_steps) == 1
    assert seen_e2e_steps[0]["properties"]["value"] == "tok_web_123"


def test_mobile_node_executes_inline_api_request_and_forwards_extracted_var_to_tap(db_session):
    company, user, product, feature = _setup_feature(db_session)
    seen_mobile_steps = []

    def fake_request(method, url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.reason = "OK"
        resp.headers = {"content-type": "application/json"}
        resp.text = '{"otp": "998877"}'
        resp.json.return_value = {"otp": "998877"}
        return resp

    fake_appium = MagicMock()
    fake_appium.start = AsyncMock()
    fake_appium.stop = AsyncMock()
    fake_appium.restart = AsyncMock()
    fake_appium.pop_captured_requests.return_value = []
    fake_appium._acquired_device_info = {}
    fake_appium._settings = {}

    async def fake_execute_step(step_data, capture_screenshot=False, db=None, user_id=None):
        seen_mobile_steps.append(step_data)
        return {"status": 200, "reason": "OK", "text": "Typed OTP"}

    fake_appium.execute_step = AsyncMock(side_effect=fake_execute_step)

    flow_meta = {"id": 51, "name": "Mobile Hybrid", "project_id": feature.id, "flow_type": "mobile"}
    nodes = [{"id": "n_mob", "type": "custom", "position": {"x": 0, "y": 0}, "data": {"name": "Login Mobile", "nodeType": "mobile"}}]
    card_data = {
        "n_mob": {
            "name": "Login Mobile",
            "nodeType": "mobile",
            "e2eSteps": [
                {
                    "id": "m_api",
                    "type": "api_request",
                    "name": "Fetch OTP",
                    "properties": {
                        "method": "GET",
                        "url": "https://api.example.test/otp",
                        "extracts": '[{"source":"body","property":"otp","variable":"OTP_CODE"}]',
                    },
                },
                {
                    "id": "m_ui",
                    "type": "type",
                    "name": "Type OTP",
                    "properties": {"selector": "~otp-input", "value": "{{OTP_CODE}}"},
                },
            ],
        }
    }

    with patch("app.services.flow_service.FlowService.load") as mock_load, \
         patch("requests.Session.request", side_effect=fake_request) as mock_req, \
         patch("app.services.appium_executor_service.AppiumExecutorService", return_value=fake_appium):
        mock_load.return_value = {"id": 51, "project_id": feature.id, "flow_type": "mobile", "nodes": nodes, "edges": [], "cardData": card_data}
        s, f = FlowExecutorService.execute_flow_logic(
            db_session, flow_meta, product.id, None, company.id, {}, feature_name=feature.name, user_id=user.id, flow_type="mobile"
        )

    assert f == 0
    assert s == 2
    assert mock_req.call_count == 1
    assert len(seen_mobile_steps) == 1
    assert seen_mobile_steps[0]["properties"]["value"] == "998877"


def test_appium_execute_api_step_sync_handles_positive_and_negative_assertions():
    svc = AppiumExecutorService()
    svc._variables = {}

    def _mock_client_response(status_code, json_payload):
        mock_resp = MagicMock()
        mock_resp.status_code = status_code
        mock_resp.headers = {"content-type": "application/json"}
        mock_resp.text = str(json_payload)
        mock_resp.json.return_value = json_payload

        mock_client_cm = MagicMock()
        mock_client_cm.__enter__.return_value.request.return_value = mock_resp
        mock_client_cm.__exit__.return_value = False
        return mock_client_cm

    # 1. Passing 200 GET with extraction
    with patch("httpx.Client", return_value=_mock_client_response(200, {"id": 42})):
        res_ok = svc._execute_api_step_sync(
            {"id": "s1", "name": "Get Item"},
            {
                "method": "GET",
                "url": "https://api.example.test/item",
                "assertions": '[{"source":"statusCode","operator":"equals","target":200}]',
                "extracts": '[{"source":"body","property":"id","variable":"ITEM_ID"}]',
            },
        )
    assert res_ok["status"] == 200
    assert res_ok["extracted"]["ITEM_ID"] == "42"
    assert res_ok["api_result"]["assertions_passed"] is True

    # 2. Intentional 404 negative test with passing statusCode==404 assertion -> step status 200, api_result.status 404
    with patch("httpx.Client", return_value=_mock_client_response(404, {"detail": "Not found"})):
        res_neg_ok = svc._execute_api_step_sync(
            {"id": "s2", "name": "Expect 404"},
            {
                "method": "GET",
                "url": "https://api.example.test/missing",
                "assertions": '[{"source":"statusCode","operator":"equals","target":404}]',
            },
        )
    assert res_neg_ok["status"] == 200
    assert res_neg_ok["api_result"]["status"] == 404
    assert res_neg_ok["api_result"]["assertions_passed"] is True

    # 3. Failing assertion on 200 -> step status 400
    with patch("httpx.Client", return_value=_mock_client_response(200, {"ok": False})):
        res_fail = svc._execute_api_step_sync(
            {"id": "s3", "name": "Fail Assert"},
            {
                "method": "GET",
                "url": "https://api.example.test/check",
                "assertions": '[{"source":"statusCode","operator":"equals","target":201}]',
            },
        )
    assert res_fail["status"] == 400
    assert res_fail["api_result"]["assertions_passed"] is False
