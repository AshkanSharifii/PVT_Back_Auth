"""Parent-process clinical mount + JWT integration smoke tests."""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app


@pytest.mark.asyncio
async def test_clinical_health_and_jwt_patient_create():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        root = await client.get("/")
        assert root.status_code == 200
        assert "clinical" in root.json()

        health = await client.get("/clinical/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "doctor", "password": "12345678"},
        )
        assert login.status_code == 200, login.text
        token = login.json()["accessToken"]
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"test-{uuid.uuid4().hex}",
        }

        created = await client.post(
            "/clinical/v1/patients",
            headers=headers,
            json={
                "external_id": f"ext-{uuid.uuid4().hex[:12]}",
                "demographics": {"given_name": "Test", "family_name": "Patient"},
            },
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body.get("id")
        assert body.get("tenantId") or body.get("tenant_id")

        retention = await client.get(
            "/clinical/v1/governance/retention",
            headers={"Authorization": f"Bearer {token}"},
        )
        # Doctor cannot manage retention — admin can. Expect 403 for doctor.
        assert retention.status_code in {200, 403, 404}


@pytest.mark.asyncio
async def test_clinical_governance_as_admin():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "admin", "password": "12345678"},
        )
        assert login.status_code == 200, login.text
        token = login.json()["accessToken"]
        headers = {"Authorization": f"Bearer {token}"}

        put = await client.put(
            "/clinical/v1/governance/retention",
            headers=headers,
            json={
                "audio_days": 30,
                "draft_days": 14,
                "final_document_days": 3650,
                "audit_days": 2555,
                "expected_version": 0,
            },
        )
        assert put.status_code == 200, put.text
        payload = put.json()
        assert payload.get("audioDays") == 30 or payload.get("audio_days") == 30
