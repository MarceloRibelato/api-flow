import pytest
from datetime import datetime, timedelta
from app.models.schedule_models import ScheduleModel
from tests.test_projects import get_auth_token_and_admin

def test_create_schedule_cron(client, db_session):
    token = get_auth_token_and_admin(client, db_session, "sched_user_1")
    headers = {"Authorization": f"Bearer {token}"}

    # Create a product first for context
    prod_resp = client.post("/products/", headers=headers, json={"name": "Sched Product"})
    prod_id = prod_resp.json()["id"]

    # Create a feature
    feat_resp = client.post("/features/", headers=headers, json={"name": "Sched Feat", "product_id": prod_id})
    feat_id = feat_resp.json()["id"]

    payload = {
        "name": "Daily Health Check",
        "type": "feature",
        "target_id": feat_id,
        "cron_expression": "0 8 * * *",
        "notifications_enabled": True
    }

    response = client.post("/agendamentos/", headers=headers, json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Daily Health Check"
    assert data["cron_expression"] == "0 8 * * *"
    assert data["status"] == "active"

def test_create_schedule_run_at(client, db_session):
    token = get_auth_token_and_admin(client, db_session, "sched_user_2")
    headers = {"Authorization": f"Bearer {token}"}

    run_at = (datetime.utcnow() + timedelta(hours=1)).isoformat()
    
    payload = {
        "name": "One Time Run",
        "type": "feature",
        "target_id": 1,
        "run_at": run_at
    }

    response = client.post("/agendamentos/", headers=headers, json=payload)
    assert response.status_code == 200
    assert response.json()["status"] == "active"

def test_list_schedules(client, db_session):
    token = get_auth_token_and_admin(client, db_session, "sched_user_3")
    headers = {"Authorization": f"Bearer {token}"}

    client.post("/agendamentos/", headers=headers, json={
        "name": "List Test",
        "type": "feature",
        "target_id": 99,
        "cron_expression": "0 0 * * *"
    })

    response = client.get("/agendamentos/", headers=headers)
    assert response.status_code == 200
    assert len(response.json()) >= 1

def test_pause_and_resume_schedule(client, db_session):
    token = get_auth_token_and_admin(client, db_session, "sched_user_4")
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Create
    create_resp = client.post("/agendamentos/", headers=headers, json={
        "name": "Toggle Test",
        "type": "feature",
        "target_id": 100,
        "cron_expression": "0 0 * * *"
    })
    sched_id = create_resp.json()["id"]

    # 2. Pause
    pause_resp = client.post(f"/agendamentos/{sched_id}/pause", headers=headers)
    assert pause_resp.status_code == 200
    
    get_resp = client.get("/agendamentos/", headers=headers)
    sched = next(s for s in get_resp.json() if s["id"] == sched_id)
    assert sched["status"] == "paused"

    # 3. Resume
    resume_resp = client.post(f"/agendamentos/{sched_id}/resume", headers=headers)
    assert resume_resp.status_code == 200
    
    get_resp = client.get("/agendamentos/", headers=headers)
    sched = next(s for s in get_resp.json() if s["id"] == sched_id)
    assert sched["status"] == "active"

def test_delete_schedule(client, db_session):
    token = get_auth_token_and_admin(client, db_session, "sched_user_5")
    headers = {"Authorization": f"Bearer {token}"}

    create_resp = client.post("/agendamentos/", headers=headers, json={
        "name": "Delete Test",
        "type": "feature",
        "target_id": 101,
        "cron_expression": "0 0 * * *"
    })
    sched_id = create_resp.json()["id"]

    del_resp = client.delete(f"/agendamentos/{sched_id}", headers=headers)
    assert del_resp.status_code == 200

    # Verify 404
    get_resp = client.get("/agendamentos/", headers=headers)
    assert not any(s["id"] == sched_id for s in get_resp.json())

def test_schedule_multi_tenant_isolation(client, db_session):
    # User A from Company A
    token_a = get_auth_token_and_admin(client, db_session, "user_a", company="Company A")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    
    # User B from Company B
    token_b = get_auth_token_and_admin(client, db_session, "user_b", company="Company B")
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # User A creates a schedule
    client.post("/agendamentos/", headers=headers_a, json={
        "name": "Secret A",
        "type": "feature",
        "target_id": 1,
        "cron_expression": "0 0 * * *"
    })

    # User B should NOT see User A's schedule
    resp_b = client.get("/agendamentos/", headers=headers_b)
    # Filter to look for User A's name just in case there are other global/test data
    names_b = [s["name"] for s in resp_b.json()]
    assert "Secret A" not in names_b


def test_create_schedule_e2e_flow_type(client, db_session):
    """Verifica que um schedule criado com flow_type='e2e' persiste e retorna o tipo corretamente."""
    token = get_auth_token_and_admin(client, db_session, "sched_e2e_user")
    headers = {"Authorization": f"Bearer {token}"}

    prod_resp = client.post("/products/", headers=headers, json={"name": "E2E Sched Product"})
    prod_id = prod_resp.json()["id"]

    feat_resp = client.post("/features/", headers=headers, json={"name": "E2E Sched Feat", "product_id": prod_id})

    payload = {
        "name": "E2E Nightly Run",
        "type": "suite",
        "flow_type": "e2e",
        "target_id": prod_id,
        "cron_expression": "0 2 * * *",
        "notifications_enabled": False
    }

    response = client.post("/agendamentos/", headers=headers, json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "E2E Nightly Run"
    assert data["flow_type"] == "e2e"
    assert data["status"] == "active"


def test_create_schedule_api_flow_type_default(client, db_session):
    """Verifica que o flow_type padrão é 'api' quando não especificado."""
    token = get_auth_token_and_admin(client, db_session, "sched_api_default_user")
    headers = {"Authorization": f"Bearer {token}"}

    payload = {
        "name": "API Default Schedule",
        "type": "feature",
        "target_id": 1,
        "cron_expression": "0 6 * * *",
    }

    response = client.post("/agendamentos/", headers=headers, json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data.get("flow_type", "api") == "api"


def test_get_schedule_exposes_active_node_ids_and_clears_during_dast_or_completion(client, db_session, monkeypatch):
    token = get_auth_token_and_admin(client, db_session, "sched_active_nodes_user")
    headers = {"Authorization": f"Bearer {token}"}

    create_resp = client.post("/agendamentos/", headers=headers, json={
        "name": "Live Active Nodes Schedule",
        "type": "flow",
        "flow_type": "api",
        "target_id": 55,
        "run_at": (datetime.utcnow() + timedelta(minutes=10)).isoformat(),
        "dast_enabled": True,
        "dast_mode": "passive",
    })
    assert create_resp.status_code == 200
    sched_id = create_resp.json()["id"]

    from app.services.dast_service import DastService
    from app.services.flow_executor_service import FlowExecutorService

    monkeypatch.setattr(DastService, "get_live_status", staticmethod(lambda sid: None))
    monkeypatch.setattr(FlowExecutorService, "get_active_nodes", staticmethod(lambda sid: ["node_2"]))

    resp_running = client.get(f"/agendamentos/{sched_id}", headers=headers)
    assert resp_running.status_code == 200
    assert resp_running.json()["active_node_ids"] == ["node_2"]

    # During ZAP phase, active_node_ids must clear even if Redis still held a value
    monkeypatch.setattr(DastService, "get_live_status", staticmethod(lambda sid: {"phase": "passive_wait", "progress": 40}))
    resp_dast = client.get(f"/agendamentos/{sched_id}", headers=headers)
    assert resp_dast.status_code == 200
    assert resp_dast.json()["active_node_ids"] == []

    # Completed schedules always report active_node_ids=[] and dast_live_status=None
    sched_obj = db_session.query(ScheduleModel).filter(ScheduleModel.id == sched_id).first()
    sched_obj.status = "completed"
    db_session.commit()

    resp_done = client.get(f"/agendamentos/{sched_id}", headers=headers)
    assert resp_done.status_code == 200
    assert resp_done.json()["active_node_ids"] == []
    assert resp_done.json()["dast_live_status"] is None
