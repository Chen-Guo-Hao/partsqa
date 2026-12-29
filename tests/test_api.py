"""RESTful API（FastAPI）：驗證、HTTP 狀態碼、權限過濾、對話追問、R4 審核與 R5 管理功能。"""

import pytest
from fastapi.testclient import TestClient

from partsqa.api import create_app
from partsqa.app_store import AppStore
from partsqa.auth import seed_users
from partsqa.llm_client import MockLLM

PW = "test-password-123"
API = "/api/v1"


@pytest.fixture()
def api(mini):
    seed_users(AppStore(mini[0].app_db), PW)
    mock = MockLLM()
    client = TestClient(create_app(mini[0], client=mock))
    return client, mock


def _login(client: TestClient, username: str) -> dict:
    r = client.post(f"{API}/auth/token", json={"username": username, "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_health_and_openapi(api):
    client, _ = api
    assert client.get("/health").json()["status"] == "ok"
    paths = client.get("/openapi.json").json()["paths"]
    assert f"{API}/conversations/{{cid}}/messages" in paths and f"{API}/parts/{{part_no}}/bom" in paths


def test_auth_required_and_wrong_password(api):
    client, _ = api
    assert client.get(f"{API}/me").status_code == 401
    assert client.get(f"{API}/me", headers={"Authorization": "Bearer not-a-token"}).status_code == 401
    r = client.post(f"{API}/auth/token", json={"username": "r3_tx", "password": "wrong-password"})
    assert r.status_code == 401


def test_me_and_logout(api):
    client, _ = api
    h = _login(client, "r2_srv")
    me = client.get(f"{API}/me", headers=h).json()
    assert me["role"] == "R2" and me["scope"] == "SRV"
    assert client.delete(f"{API}/auth/token", headers=h).status_code == 204
    assert client.get(f"{API}/me", headers=h).status_code == 401


def test_part_resources_respect_rbac(api):
    client, _ = api
    edge = _login(client, "r2_edge")
    # R2 不可查看其他產品線的 BOM → 403
    assert client.get(f"{API}/parts/FGS100-01/bom", headers=edge).status_code == 403
    ok = client.get(f"{API}/parts/FGE100-01/bom", params={"full": True}, headers=edge)
    assert ok.status_code == 200
    # R2 看單價：只給供應商家數，不給單價
    price = client.get(f"{API}/parts/CAP-000001/price", headers=_login(client, "r2_srv")).json()
    assert "unit_cost_usd" not in price and price["supplier_count"] == "少於 3"
    # R3 只能查自己的工廠
    hc = _login(client, "r3_hc")
    assert client.get(f"{API}/parts/CAP-000001/stock", params={"plant": "TW-KH"}, headers=hc).status_code == 403
    stock = client.get(f"{API}/parts/CAP-000001/stock", params={"plant": "TW-HC", "prod_date": "2026-11-20"}, headers=hc)
    assert stock.status_code == 200
    # R5 依職責分離不可查料件
    assert client.get(f"{API}/parts/CAP-000001", headers=_login(client, "r5_admin")).status_code == 403


def test_shortage_check_and_invalid_args(api):
    client, _ = api
    h = _login(client, "r1_scm")
    r = client.post(f"{API}/shortage-checks", headers=h,
                    json={"root": "FGS100-01", "qty": 100, "plant": "TW-HC", "prod_date": "2026-11-20"})
    assert r.status_code == 200 and "CAP-000001" in r.text
    bad = client.post(f"{API}/shortage-checks", headers=h, json={"root": "FGS100-01", "qty": -1, "plant": "XX"})
    assert bad.status_code == 422
    assert client.post(f"{API}/tools/no_such_tool", headers=h, json={}).status_code == 404
    tools = client.get(f"{API}/tools", headers=h).json()["tools"]
    assert {t["name"] for t in tools} >= {"shortage_check", "check_alternates"}


def test_conversation_keeps_history_for_follow_up(api):
    client, mock = api
    h = _login(client, "r2_srv")
    cid = client.post(f"{API}/conversations", headers=h).json()["conversation_id"]
    mock.script = [{"tool": "shortage_check", "input": {"root": "FGS100-01", "qty": 100, "plant": "TW-HC", "prod_date": "2026-11-20"}},
                   {"text": "缺 CAP-000001"}, {"text": "加上在途後仍缺"}]
    first = client.post(f"{API}/conversations/{cid}/messages", headers=h, json={"question": "新竹廠 11/20 做 FGS100-01 100 台缺什麼？"})
    body = first.json()
    assert first.status_code == 200 and body["answer"] == "缺 CAP-000001" and body["tools"][0]["status"] == "ok"
    client.post(f"{API}/conversations/{cid}/messages", headers=h, json={"question": "承上題，加上在途呢？"})
    # 追問時把前一輪問答一起送給模型
    sent = mock.calls[-1]["messages"]
    assert sent[0]["content"].startswith("新竹廠") and sent[1]["content"] == "缺 CAP-000001"
    assert len(client.get(f"{API}/conversations/{cid}/messages", headers=h).json()["messages"]) == 4
    # 別人看不到這段對話
    assert client.get(f"{API}/conversations/{cid}/messages", headers=_login(client, "r1_scm")).status_code == 404


def test_r4_review_and_role_checks(api):
    client, _ = api
    r4 = _login(client, "r4_power")
    items = client.get(f"{API}/reviews", headers=r4).json()["items"]
    assert items, "合成資料應有待人工確認項目"
    key = items[0]["review_key"]
    r = client.put(f"{API}/reviews/{key}", headers=r4, json={"decision": "approved", "note": "API 測試"})
    assert r.status_code == 200 and r.json()["decision"] == "approved"
    assert client.put(f"{API}/reviews/{key}", headers=r4, json={"decision": "maybe"}).status_code == 422
    assert client.get(f"{API}/reviews", headers=_login(client, "r2_srv")).status_code == 403


def test_r5_admin_endpoints(api, monkeypatch):
    import partsqa.api as api_mod
    from partsqa.report import write_cleaning_report

    # 測試資料的清理報告寫到暫存資料夾，不覆蓋專案根目錄的「資料清理說明報告.md」
    monkeypatch.setattr(api_mod, "write_cleaning_report", lambda stats, d: write_cleaning_report(stats, d, out_path=d / "report.md"))
    client, _ = api
    r5 = _login(client, "r5_admin")
    run = client.post(f"{API}/cleaning-runs", headers=r5)
    assert run.status_code == 201 and run.json()["review_items"] > 0
    logs = client.get(f"{API}/audit-logs", params={"limit": 50}, headers=r5).json()["items"]
    assert logs and all("answer" not in row for row in logs)
    assert client.get(f"{API}/usage", headers=r5).status_code == 200
    assert client.get(f"{API}/audit-logs", headers=_login(client, "r1_scm")).status_code == 403
    assert client.post(f"{API}/cleaning-runs", headers=_login(client, "r1_scm")).status_code == 403
