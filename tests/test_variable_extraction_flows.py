import inspect
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.models.variable_model import Variable
from app.schemas.variable_schemas import VariableCreate
from app.services.appium_executor_service import AppiumExecutorService
from app.services.extraction_engine import extract_value, persist_extracted_vars, process_extractions
from app.services.flow_executor_service import FlowExecutorService
from app.services.queue_executor_service import QueueExecutorService
from app.services.variable_resolver import replace_vars, replace_vars_in_data
from app.services.variable_service import VariableService


class TestVariableResolver:
    def test_case_insensitive_plain_string_and_whitespace(self):
        vars_map = {"order_id": "ORD-42", "USER_TOKEN": {"name": "USER_TOKEN", "value": "tok-123"}}
        assert replace_vars("Order={{ order_id }} Auth={{USER_TOKEN}}", vars_map) == "Order=ORD-42 Auth=tok-123"

    def test_none_serializes_to_empty_string(self):
        assert replace_vars("v={{EMPTY}}", {"EMPTY": None}) == "v="

    def test_replace_vars_in_data_safe_for_quotes_and_newlines(self):
        payload = {
            "body": {"msg": "Hello {{ MSG }}"},
            "items": ["{{ MSG }}"],
            "target": "{{ DONT_TOUCH }}",
        }
        vars_map = {"MSG": 'line1\n"quoted"', "DONT_TOUCH": "SHOULD_NOT_REPLACE"}
        resolved = replace_vars_in_data(payload, vars_map, skip_keys={"target"})
        assert resolved["body"]["msg"] == 'Hello line1\n"quoted"'
        assert resolved["items"][0] == 'line1\n"quoted"'
        assert resolved["target"] == "{{ DONT_TOUCH }}"

    def test_faker_dynamic_generation(self):
        vars_map = {
            "DYN_EMAIL": {"name": "DYN_EMAIL", "type": "faker", "faker_type": "email", "faker_options": {}}
        }
        first = replace_vars("{{DYN_EMAIL}}", vars_map)
        second = replace_vars("{{DYN_EMAIL}}", vars_map)
        assert "@" in first
        assert first == second  # cached per execution path


class TestExtractionEngine:
    def test_extracts_falsy_json_header_status_text_and_aliases(self):
        headers = {"X-Request-Id": "req-99"}
        body = {"count": 0, "ok": False, "items": [{"code": "A1"}], "meta": {"id": 7}}

        assert extract_value({"source": "body", "property": "count", "variable": "cnt"}, headers, body) == ("CNT", "0")
        assert extract_value({"source": "body", "property": "ok", "variable": "flag"}, headers, body) == ("FLAG", "False")
        assert extract_value({"source": "body", "path": "$.items[0].code", "variable_name": "first_code"}, headers, body) == ("FIRST_CODE", "A1")
        assert extract_value({"source": "headers", "property": "x-request-id", "variable": "req_id"}, headers, body) == ("REQ_ID", "req-99")
        assert extract_value({"source": "header", "property": "x-request-id", "variable": "req_id2"}, headers, body) == ("REQ_ID2", "req-99")
        assert extract_value({"source": "status", "variable": "http_status"}, headers, body, resp_status=201) == ("HTTP_STATUS", "201")
        assert extract_value({"source": "text", "variable": "raw"}, headers, None, resp_text="plain-ok") == ("RAW", "plain-ok")

        # Dicts/lists serialize cleanly as JSON strings
        var_name, meta_val = extract_value({"source": "body", "property": "meta", "target_variable": "meta_json"}, headers, body)
        assert var_name == "META_JSON"
        assert json.loads(meta_val) == {"id": 7}

    def test_process_extractions_persists_and_respects_save_to_env(self, db_session):
        vars_map = {}
        rules = [
            {"source": "body", "property": "token", "variable": "AUTH_TOKEN"},
            {"source": "body", "property": "ephemeral", "variable": "TEMP_VAL", "save_to_env": False},
        ]
        extracted = process_extractions(
            rules, {}, {"token": "jwt-1", "ephemeral": "tmp"}, vars_map,
            db=db_session, product_id=10, env_id=5
        )
        assert extracted == {"AUTH_TOKEN": "jwt-1", "TEMP_VAL": "tmp"}
        assert vars_map["AUTH_TOKEN"] == "jwt-1"
        assert vars_map["TEMP_VAL"] == "tmp"

        rows = db_session.query(Variable).filter(Variable.project_id == 10, Variable.environment_id == 5).all()
        names = [r.name for r in rows]
        assert "AUTH_TOKEN" in names
        assert "TEMP_VAL" not in names


class TestVariableSchemaAndService:
    def test_schema_aliases_and_api_id_coercion(self):
        v1 = VariableCreate(name="v1", value="a", project_id=1, fakerType="email", apiId="1768939483831_abc12")
        assert v1.faker_type == "email"
        assert v1.api_id is None

        v2 = VariableCreate(name="v2", value="b", project_id=1, apiId="42")
        assert v2.api_id == 42

    def test_variable_service_preserves_metadata_and_other_suites(self, db_session):
        # Create a secret variable in general scope and another variable in suite-1
        VariableService.create(db_session, VariableCreate(
            name="API_SECRET", value="s3cr3t", type="secret", project_id=1, environment_id=2
        ))
        VariableService.create(db_session, VariableCreate(
            name="API_SECRET", value="suite-secret", type="static", project_id=1, environment_id=2, suite_id="suite-1"
        ))

        # Extracting API_SECRET in general scope updates value, preserves type="secret", and leaves suite-1 intact
        VariableService.create(db_session, VariableCreate(
            name="api_secret", value="new-secret", type="extracted", project_id=1, environment_id=2
        ))

        general_rows = db_session.query(Variable).filter(
            Variable.name == "API_SECRET", Variable.project_id == 1, Variable.environment_id == 2,
            (Variable.suite_id == None) | (Variable.suite_id == "")
        ).all()
        suite_rows = db_session.query(Variable).filter(
            Variable.name == "API_SECRET", Variable.project_id == 1, Variable.environment_id == 2,
            Variable.suite_id == "suite-1"
        ).all()
        assert len(general_rows) == 1
        assert general_rows[0].value == "new-secret"
        assert general_rows[0].type == "secret"
        assert len(suite_rows) == 1
        assert suite_rows[0].value == "suite-secret"

        assert VariableService.delete_by_name(db_session, "api_secret", project_id=1, environment_id=2) is True


class TestExecutorsVariableFlows:
    def test_appium_api_request_extracts_persists_and_propagates(self, db_session):
        executor = AppiumExecutorService()
        executor.set_variable_context(
            variables={"BASE_URL": "https://api.example.com"},
            db=db_session,
            product_id=77,
            env_id=3,
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"content-type": "application/json"}
        mock_resp.text = '{"data": {"token": "mob-jwt-99"}}'
        mock_resp.json.return_value = {"data": {"token": "mob-jwt-99"}}

        mock_client_inst = MagicMock()
        mock_client_inst.request.return_value = mock_resp
        mock_client_cm = MagicMock()
        mock_client_cm.__enter__.return_value = mock_client_inst
        mock_client_cm.__exit__.return_value = False

        with patch("httpx.Client", return_value=mock_client_cm):
            res = executor.execute_step_sync({
                "type": "api_request",
                "name": "Mobile Login API",
                "properties": {
                    "method": "POST",
                    "url": "{{BASE_URL}}/login",
                    "headers": "[]",
                    "assertions": "[]",
                    "extracts": json.dumps([
                        {"source": "body", "property": "data.token", "variable": "mobile_token"}
                    ]),
                }
            }, db=db_session)

        assert res["status"] == 200
        assert res["extracted"] == {"MOBILE_TOKEN": "mob-jwt-99"}
        assert executor._variables["MOBILE_TOKEN"] == "mob-jwt-99"

        saved_var = db_session.query(Variable).filter(
            Variable.name == "MOBILE_TOKEN", Variable.project_id == 77, Variable.environment_id == 3
        ).first()
        assert saved_var is not None
        assert saved_var.value == "mob-jwt-99"

        # Subsequent generate_variable + replace check
        gen_res = executor.execute_step_sync({
            "type": "generate_variable",
            "properties": {"variable": "gen_code", "faker_type": "number", "faker_options": {"length": 6}}
        }, db=db_session)
        assert gen_res["status"] == 200
        assert "GEN_CODE" in executor._variables
        assert len(executor._variables["GEN_CODE"]) == 6

    def test_appium_extract_text_step_persists_uppercase(self, db_session):
        executor = AppiumExecutorService()
        executor.set_variable_context(variables={}, db=db_session, product_id=88, env_id=4)
        executor._driver = MagicMock()
        executor._driver.get_window_size.return_value = {"width": 1080, "height": 1920}
        fake_el = MagicMock()
        fake_el.text = "Pedido #991"

        with patch.object(executor, "_find_element", return_value=fake_el):
            res = executor.execute_step_sync({
                "type": "extract",
                "properties": {"selector": "//*[@resource-id='order_id']", "variable": "order_label"}
            }, db=db_session)

        assert res["status"] == 200
        assert res["extracted"] == {"ORDER_LABEL": "Pedido #991"}
        assert executor._variables["ORDER_LABEL"] == "Pedido #991"
        row = db_session.query(Variable).filter(Variable.name == "ORDER_LABEL", Variable.project_id == 88).first()
        assert row is not None and row.value == "Pedido #991"

    def test_queue_executor_extract_without_missing_module(self):
        runtime_vars = {}
        with patch.object(
            QueueExecutorService,
            "_execute_rabbitmq",
            return_value={"status": 200, "message": json.dumps({"eventId": "evt-55"})},
        ):
            res = QueueExecutorService.execute_queue_step({
                "id": "q1",
                "name": "Consume Event",
                "broker": "rabbitmq",
                "action": "consume",
                "connectionString": "amqp://guest:guest@localhost/",
                "queueName": "orders",
                "extracts": [{"source": "body", "property": "eventId", "variable": "event_id"}],
                "assertions": [],
            }, runtime_vars)

        assert res["status"] == 200
        assert res["extracted"] == {"EVENT_ID": "evt-55"}
        assert runtime_vars["EVENT_ID"] == "evt-55"

    def test_flow_executor_uses_elif_for_e2e_not_if(self):
        src = inspect.getsource(FlowExecutorService.execute_flow_logic)
        assert "elif step_type == 'e2e':" in src
        assert "\n                                    if step_type == 'e2e':" not in src
