"""Tests unitarios y de integración para GPT-6.1 Terra, ingesta pre-extraída y seguimiento adaptativo."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ["DATABASE_URL"] = "sqlite:///./data/test_nurture.db"
os.environ["OPENAI_API_KEY"] = ""
os.environ["DEEPINFRA_API_KEY"] = ""
os.environ["BOOTSTRAP_ADMIN_EMAIL"] = "test@example.com"
os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = "test-pass-123"
os.environ["BOOTSTRAP_TENANT_NAME"] = "TestTenant"

from pathlib import Path
Path("./data/test_nurture.db").unlink(missing_ok=True)

from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.main import app
from app.models import Tenant
from app.services import llm, nurture


def test_adaptive_followup_horizons():
    madrid = ZoneInfo("Europe/Madrid")

    # 1. Margen largo (5.5 días: martes noche -> martes siguiente 11:00) -> 48h antes (domingo 11:00)
    booked = datetime(2026, 11, 18, 22, 23, tzinfo=madrid)
    appt = datetime(2026, 11, 24, 11, 0, tzinfo=madrid)
    due, policy, _ = nurture.compute_adaptive_followup(booked, appt, tz_name="Europe/Madrid")
    assert policy == "standard_48h_before"
    assert due is not None
    assert due.astimezone(madrid) == datetime(2026, 11, 22, 11, 0, tzinfo=madrid)

    # 2. Margen medio (48h: lunes 12:00 -> miércoles 12:00) -> 24h antes (martes 12:00)
    booked = datetime(2026, 11, 23, 12, 0, tzinfo=madrid)
    appt = datetime(2026, 11, 25, 12, 0, tzinfo=madrid)
    due, policy, _ = nurture.compute_adaptive_followup(booked, appt, tz_name="Europe/Madrid")
    assert policy == "adaptive_24h_before"
    assert due is not None
    assert due.astimezone(madrid) == datetime(2026, 11, 24, 12, 0, tzinfo=madrid)

    # 3. Ventana corta (24h: martes 16:00 -> miércoles 16:00) -> ~9.6h antes, pero cae 06:24 -> sube a 08:30
    booked = datetime(2026, 11, 24, 16, 0, tzinfo=madrid)
    appt = datetime(2026, 11, 25, 16, 0, tzinfo=madrid)
    due, policy, _ = nurture.compute_adaptive_followup(booked, appt, tz_name="Europe/Madrid")
    assert policy == "adaptive_short_window"
    assert due is not None
    local_due = due.astimezone(madrid)
    assert local_due.hour == 8 and local_due.minute == 30 and local_due.day == 25

    # 4. Mismo día (9h: martes 09:00 -> martes 18:00) -> 3h antes (15:00)
    booked = datetime(2026, 11, 24, 9, 0, tzinfo=madrid)
    appt = datetime(2026, 11, 24, 18, 0, tzinfo=madrid)
    due, policy, _ = nurture.compute_adaptive_followup(booked, appt, tz_name="Europe/Madrid")
    assert policy == "same_day_3h_before"
    assert due is not None
    assert due.astimezone(madrid) == datetime(2026, 11, 24, 15, 0, tzinfo=madrid)

    # 5. Menos de 6h (3h antes) -> omitido
    booked = datetime(2026, 11, 24, 15, 0, tzinfo=madrid)
    appt = datetime(2026, 11, 24, 18, 0, tzinfo=madrid)
    due, policy, _ = nurture.compute_adaptive_followup(booked, appt, tz_name="Europe/Madrid")
    assert policy == "skipped_too_short"
    assert due is None


def test_reasoning_model_detection_and_tag_cleanup():
    assert llm._is_reasoning_style_model("gpt-6.1-terra") is True
    assert llm._is_reasoning_style_model("gpt-5.4-mini") is True
    assert llm._is_reasoning_style_model("deepseek-ai/DeepSeek-V4-Flash") is False
    norm = llm._normalize_classification({
        "summary": "Resumen",
        "stage": "pre-call",
        "pain_category": "no-show",
        "use_case": "Para evitar plantones",
        "tags": [
            {"name": "dolor: no-show", "type": "dolor", "confidence": 0.9},
            {"name": "no-show", "type": "dolor", "confidence": 0.8},
            {"name": "fase: pre-call", "type": "fase", "confidence": 0.95},
        ],
    })
    assert [(t["type"], t["name"]) for t in norm["tags"]] == [
        ("dolor", "no-show"),
        ("fase", "pre-call"),
    ]


def test_full_api_lifecycle():
    with TestClient(app) as client:
        h = client.get("/healthz")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"

        with SessionLocal() as db:
            tenant = db.query(Tenant).first()
            assert tenant and tenant.api_key
            api_key = tenant.api_key
        headers = {"X-Api-Key": api_key}

        # 1. Ingest 2 pre-fetched videos with auto_approve
        v1 = client.post(
            "/api/videos",
            headers=headers,
            json={
                "url": "https://www.youtube.com/watch?v=AAAAAAAAAAA",
                "title": "Cómo evitar no-shows en llamadas B2B",
                "description": "Sistema anti no-show",
                "duration_seconds": 540,
                "transcript": "En este vídeo explico cómo evitar plantones y no-shows.",
                "transcript_lang": "es",
                "auto_approve": True,
            },
        )
        assert v1.status_code == 200, v1.text
        v1_data = v1.json()
        assert v1_data["status"] == "active"
        assert v1_data["has_transcript"] is True

        v2 = client.post(
            "/api/videos",
            headers=headers,
            json={
                "url": "https://www.youtube.com/watch?v=BBBBBBBBBBB",
                "title": "3 claves para seguimiento comercial que recupera ventas",
                "description": "Falta de seguimiento en comerciales",
                "duration_seconds": 840,
                "transcript": "Tus comerciales pierden ventas por falta de seguimiento.",
                "transcript_lang": "es",
                "auto_approve": True,
            },
        )
        assert v2.status_code == 200, v2.text
        v2_data = v2.json()

        # 2. Recommend video #1 and video #2 excluding #1
        rec1 = client.post("/api/recommend", headers=headers, json={"context": "Tienen muchos no-shows"}).json()
        assert rec1["video"]["id"] == v1_data["id"]

        rec2 = client.post(
            "/api/recommend",
            headers=headers,
            json={"context": "Tienen muchos no-shows", "exclude_video_ids": [v1_data["id"]]},
        ).json()
        assert rec2["video"]["id"] == v2_data["id"]

        # 3. Create link #1 and patch message
        link1 = client.post(
            "/api/links",
            headers=headers,
            json={
                "video_id": v1_data["id"],
                "contact_id": "GHL_CONTACT_1",
                "contact_name": "Iván",
                "appointment_id": "APPT_123",
                "context": "No-shows",
            },
        ).json()
        assert link1["id"] > 0

        patched = client.patch(
            f"/api/links/{link1['token']}",
            headers=headers,
            json={"message": "Mensaje personalizado final"},
        ).json()
        assert patched["message"] == "Mensaje personalizado final"

        # 4. Register booking due NOW (booked 3 days ago, appt in 24h -> standard_48h_before was 24h ago = due!)
        now = datetime.now(timezone.utc)
        reg = client.post(
            "/api/nurture/bookings",
            headers=headers,
            json={
                "appointment_id": "APPT_123",
                "contact_id": "GHL_CONTACT_1",
                "contact_name": "Iván",
                "contact_phone": "+34600000001",
                "booked_at": (now - timedelta(days=3)).isoformat(),
                "appointment_start": (now + timedelta(hours=24)).isoformat(),
                "appointment_timezone": "Europe/Madrid",
                "lead_context": "No-shows",
                "problem_summary": "Muchos plantones",
                "first_link_id": link1["id"],
                "first_video_id": v1_data["id"],
            },
        ).json()
        assert reg["created"] is True
        assert reg["followup_status"] == "pending"
        assert reg["first_video_opened"] is False

        # Idempotent re-register returns created=False
        reg_dup = client.post(
            "/api/nurture/bookings",
            headers=headers,
            json={
                "appointment_id": "APPT_123",
                "contact_id": "GHL_CONTACT_1",
                "contact_name": "Iván",
                "appointment_start": (now + timedelta(hours=24)).isoformat(),
            },
        ).json()
        assert reg_dup["created"] is False

        # Due list contains APPT_123 with first_video_opened=False
        due = client.get("/api/nurture/bookings/due", headers=headers).json()
        assert len(due) == 1
        assert due[0]["appointment_id"] == "APPT_123"
        assert due[0]["first_video_opened"] is False

        # Simulate human click on /r/<token>
        click_resp = client.get(
            f"/r/{link1['token']}?c=GHL_CONTACT_1",
            headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"},
        )
        assert click_resp.status_code == 200

        due2 = client.get("/api/nurture/bookings/due", headers=headers).json()
        assert due2[0]["first_video_opened"] is True
        assert v1_data["id"] in due2[0]["watched_video_ids"]

        # Complete opened
        comp = client.patch(
            "/api/nurture/bookings/APPT_123",
            headers=headers,
            json={"action": "complete_opened", "second_video_id": v2_data["id"]},
        ).json()
        assert comp["followup_status"] == "sent_opened"
        assert client.get("/api/nurture/bookings/due", headers=headers).json() == []

        # Default library UI filter shows only active videos; status=all and status=archived filter accordingly
        login_resp = client.post(
            "/login",
            data={"email": "test@example.com", "password": "test-pass-123"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303

        archived_ingest = client.post(
            "/api/videos",
            headers=headers,
            json={
                "url": "https://youtu.be/TEST_ARCH_001",
                "title": "Video Archivado Oculto",
                "transcript": "Contenido de prueba archivado.",
                "auto_approve": False,
            },
        ).json()
        assert client.post(
            f"/videos/{archived_ingest['id']}/status",
            data={"status": "archived"},
            follow_redirects=False,
        ).status_code == 303

        default_ui = client.get("/")
        assert default_ui.status_code == 200
        assert "Cómo evitar no-shows en llamadas B2B" in default_ui.text
        assert "Video Archivado Oculto" not in default_ui.text

        all_ui = client.get("/?status=all")
        assert all_ui.status_code == 200
        assert "Cómo evitar no-shows en llamadas B2B" in all_ui.text
        assert "Video Archivado Oculto" in all_ui.text

        archived_ui = client.get("/?status=archived")
        assert archived_ui.status_code == 200
        assert "Video Archivado Oculto" in archived_ui.text
        assert "Cómo evitar no-shows en llamadas B2B" not in archived_ui.text

        # Delete cleanup
        assert client.delete("/api/nurture/bookings/APPT_123", headers=headers).status_code == 200


if __name__ == "__main__":
    test_adaptive_followup_horizons()
    test_reasoning_model_detection_and_tag_cleanup()
    test_full_api_lifecycle()
    print("ALL TESTS PASSED!")
