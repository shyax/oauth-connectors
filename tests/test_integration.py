"""Tenant isolation and token refresh against real Postgres and Redis.

Skipped unless TEST_DATABASE_URL and TEST_REDIS_URL are set. CI always sets both.
"""
import hashlib
import hmac
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.auth.token_manager import decrypt_token, encrypt_token, get_valid_access_token
from app.config import settings
from app.db import SessionLocal, engine
from app.main import app
from app.models import ConnectorJob, Integration
from app.redis_client import redis_conn

pytestmark = pytest.mark.skipif(
    not (os.environ.get("TEST_DATABASE_URL") and os.environ.get("TEST_REDIS_URL")),
    reason="TEST_DATABASE_URL and TEST_REDIS_URL are not set",
)

TENANT_A = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
TENANT_B = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000002")
KEYS = {"key-a": TENANT_A, "key-b": TENANT_B}


@pytest.fixture(scope="module", autouse=True)
def schema():
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE integrations, connector_jobs, external_objects, sync_cursors CASCADE"))
    redis_conn.flushdb()
    monkeypatch.setattr(settings, "API_KEYS", {hashlib.sha256(k.encode()).hexdigest(): t for k, t in KEYS.items()})
    monkeypatch.setattr(settings, "SLACK_SIGNING_SECRET", "test-signing-secret")


@pytest.fixture
def client():
    return TestClient(app)


def add_integration(tenant_id, provider="slack", **fields) -> uuid.UUID:
    fields = {"access_token": encrypt_token("old"), "scopes": ["chat:write"], "status": "active", **fields}
    with SessionLocal() as db:
        integration = Integration(tenant_id=tenant_id, provider=provider, **fields)
        db.add(integration)
        db.commit()
        return integration.id


def post_slack_event(client, team_id, event_id="Ev1"):
    body = json.dumps({"type": "event_callback", "team_id": team_id, "event_id": event_id, "event": {"type": "message"}})
    ts = str(int(time.time()))
    digest = hmac.new(b"test-signing-secret", f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    return client.post(
        "/webhooks/slack/events",
        content=body,
        headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": f"v0={digest}"},
    )


def jobs() -> list[ConnectorJob]:
    with SessionLocal() as db:
        return db.query(ConnectorJob).all()


# ---------- webhook routing ----------

@pytest.mark.parametrize("team_id,tenant_id", [("T_A", TENANT_A), ("T_B", TENANT_B)])
def test_webhook_goes_to_the_tenant_that_owns_the_workspace(client, team_id, tenant_id):
    add_integration(TENANT_A, external_account_id="T_A")
    add_integration(TENANT_B, external_account_id="T_B")

    assert post_slack_event(client, team_id).status_code == 200
    assert [j.tenant_id for j in jobs()] == [tenant_id]


def test_webhook_for_unknown_workspace_is_dropped(client):
    add_integration(TENANT_A, external_account_id="T_A")
    add_integration(TENANT_B, external_account_id=None)  # connected before migration 0002

    assert post_slack_event(client, "T_UNKNOWN").status_code == 200
    assert jobs() == []


# ---------- tenant authentication ----------

@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}, {"X-Tenant-ID": str(TENANT_A)}])
def test_requests_without_a_valid_key_are_rejected(client, headers):
    assert client.get("/admin/integrations", headers=headers).status_code == 401
    assert client.post("/connect/slack", headers=headers).status_code == 401


def test_key_only_exposes_its_own_tenant(client):
    own = add_integration(TENANT_A, external_account_id="T_A")
    add_integration(TENANT_B, external_account_id="T_B")

    # A forged tenant header must have no effect
    resp = client.get("/admin/integrations", headers={"X-API-Key": "key-a", "X-Tenant-ID": str(TENANT_B)})
    assert [i["id"] for i in resp.json()] == [str(own)]


# ---------- connecting a workspace ----------

def connect_slack(client, api_key, team_id, token="xoxb-new"):
    url = client.post("/connect/slack", headers={"X-API-Key": api_key}).json()["authorization_url"]
    state = url.split("state=")[1].split("&")[0]
    token_data = {"access_token": token, "refresh_token": None, "expires_at": None, "scopes": [], "external_account_id": team_id}
    with patch("app.auth.router.slack_exchange_code", return_value=token_data):
        return client.get("/connect/slack/callback", params={"code": "c", "state": state})


def test_workspace_cannot_be_claimed_by_a_second_tenant(client):
    assert connect_slack(client, "key-a", "T_A").status_code == 200
    assert connect_slack(client, "key-b", "T_A").status_code == 409


def test_reconnecting_a_workspace_replaces_its_token(client):
    first = connect_slack(client, "key-a", "T_A", token="xoxb-1").json()["integration_id"]
    second = connect_slack(client, "key-a", "T_A", token="xoxb-2").json()["integration_id"]

    assert first == second
    with SessionLocal() as db:
        assert decrypt_token(db.get(Integration, uuid.UUID(first)).access_token) == "xoxb-2"


# ---------- token refresh ----------

def test_concurrent_refresh_calls_provider_once_and_everyone_gets_the_new_token():
    integration_id = add_integration(
        TENANT_A,
        provider="google",
        refresh_token=encrypt_token("refresh"),
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )

    def slow_refresh(_):
        time.sleep(1)  # longer than the 0.5s that losers used to wait
        return {"access_token": "new", "expires_at": datetime.now(timezone.utc) + timedelta(hours=1)}

    def worker(_):
        with SessionLocal() as db:
            return get_valid_access_token(db.get(Integration, integration_id), db)

    with patch("app.auth.oauth_google.google_refresh", side_effect=slow_refresh) as refresh:
        with ThreadPoolExecutor(5) as pool:
            tokens = list(pool.map(worker, range(5)))

    assert tokens == ["new"] * 5
    assert refresh.call_count == 1
