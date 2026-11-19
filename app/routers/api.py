"""API JSON (multi-tenant) — para integrar con n8n / GHL / Chatwoot.

Autenticación por tenant con la cabecera `X-Api-Key` (cada tenant tiene la suya,
visible en Settings)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..auth import api_tenant
from ..db import get_db
from ..models import STATUS_ACTIVE, ContentVideo, NurtureBooking, Tenant, TrackedContentLink
from ..schemas import (
    ApproveRequest,
    CreateLinkRequest,
    IngestRequest,
    RecommendRequest,
    RegisterBookingRequest,
    UpdateBookingRequest,
    UpdateLinkRequest,
    link_to_dict,
    video_to_dict,
)
from ..services import links as links_service
from ..services import nurture as nurture_service
from ..services import recommend as recommend_service
from ..services.ingest import IngestError, ingest_video
from ..services.llm import LLMError
from ..services.youtube import YouTubeError

router = APIRouter(prefix="/api", tags=["api"])


def _get_video(db: Session, tenant: Tenant, video_id: int) -> ContentVideo:
    video = db.get(ContentVideo, video_id)
    if not video or video.tenant_id != tenant.id:
        raise HTTPException(404, "Vídeo no encontrado")
    return video


@router.get("/videos")
def list_videos(
    status: str | None = None,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> list[dict]:
    stmt = (
        select(ContentVideo)
        .where(ContentVideo.tenant_id == tenant.id)
        .order_by(ContentVideo.created_at.desc())
    )
    if status:
        stmt = stmt.where(ContentVideo.status == status)
    return [video_to_dict(v) for v in db.execute(stmt).scalars().all()]


@router.get("/videos/{video_id}")
def get_video(
    video_id: int, tenant: Tenant = Depends(api_tenant), db: Session = Depends(get_db)
) -> dict:
    return video_to_dict(_get_video(db, tenant, video_id))


@router.post("/videos")
def ingest(
    body: IngestRequest, tenant: Tenant = Depends(api_tenant), db: Session = Depends(get_db)
) -> dict:
    prefetched = None
    if body.title:
        prefetched = {
            "title": body.title,
            "description": body.description,
            "thumbnail_url": body.thumbnail_url,
            "duration_seconds": body.duration_seconds,
            "channel_id": body.channel_id,
            "channel_name": body.channel_name,
            "published_at": body.published_at,
            "transcript": body.transcript,
            "transcript_lang": body.transcript_lang,
        }
    try:
        video = ingest_video(
            db,
            tenant.id,
            body.url,
            prefetched=prefetched,
            auto_approve=body.auto_approve,
            refresh_existing=body.refresh_existing,
        )
    except (IngestError, YouTubeError) as err:
        raise HTTPException(400, str(err)) from err
    except LLMError as err:
        raise HTTPException(502, f"Error del modelo: {err}") from err
    return video_to_dict(video)


@router.post("/videos/{video_id}/approve")
def approve(
    video_id: int,
    body: ApproveRequest,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> dict:
    video = _get_video(db, tenant, video_id)
    if body.approve_all_tags:
        for vt in video.tags:
            vt.approved = True
    video.status = STATUS_ACTIVE
    db.commit()
    db.refresh(video)
    return video_to_dict(video)


@router.post("/recommend")
def recommend(
    body: RecommendRequest, tenant: Tenant = Depends(api_tenant), db: Session = Depends(get_db)
) -> dict:
    try:
        result = recommend_service.recommend(
            db, tenant.id, body.context, exclude_video_ids=body.exclude_video_ids
        )
    except LLMError as err:
        raise HTTPException(400, str(err)) from err
    return {
        "video": video_to_dict(result["video"]),
        "reasoning": result["reasoning"],
        "confidence": result["confidence"],
        "alternatives": [video_to_dict(v) for v in result["alternatives"]],
    }


@router.get("/links")
def list_links(
    contact_id: str | None = None,
    video_id: int | None = None,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> list[dict]:
    """¿Abrió el contacto el vídeo? Filtrable por contact_id y/o video_id."""
    stmt = (
        select(TrackedContentLink)
        .where(TrackedContentLink.tenant_id == tenant.id)
        .order_by(TrackedContentLink.created_at.desc())
        .options(selectinload(TrackedContentLink.video))
    )
    if contact_id:
        stmt = stmt.where(TrackedContentLink.contact_id == contact_id)
    if video_id is not None:
        stmt = stmt.where(TrackedContentLink.video_id == video_id)
    return [link_to_dict(link) for link in db.execute(stmt).scalars().all()]


@router.get("/links/{token}")
def get_link(
    token: str, tenant: Tenant = Depends(api_tenant), db: Session = Depends(get_db)
) -> dict:
    link = db.execute(
        select(TrackedContentLink)
        .where(TrackedContentLink.token == token, TrackedContentLink.tenant_id == tenant.id)
        .options(selectinload(TrackedContentLink.video))
    ).scalar_one_or_none()
    if not link:
        raise HTTPException(404, "Link no encontrado")
    return link_to_dict(link)


@router.post("/links")
def create_link(
    body: CreateLinkRequest, tenant: Tenant = Depends(api_tenant), db: Session = Depends(get_db)
) -> dict:
    _get_video(db, tenant, body.video_id)
    link = links_service.create_link(
        db,
        tenant=tenant,
        video_id=body.video_id,
        message=body.message,
        context=body.context,
        setter_name=body.setter_name,
        contact_id=body.contact_id,
        contact_name=body.contact_name,
        conversation_id=body.conversation_id,
        appointment_id=body.appointment_id,
    )
    return link_to_dict(link)


@router.patch("/links/{token}")
def update_link(
    token: str,
    body: UpdateLinkRequest,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> dict:
    link = db.execute(
        select(TrackedContentLink)
        .where(TrackedContentLink.token == token, TrackedContentLink.tenant_id == tenant.id)
        .options(selectinload(TrackedContentLink.video))
    ).scalar_one_or_none()
    if not link:
        raise HTTPException(404, "Link no encontrado")
    if body.message is not None:
        link.message = body.message
    if body.context is not None:
        link.context = body.context
    db.commit()
    db.refresh(link)
    return link_to_dict(link)


# ── Seguimiento adaptativo pre-llamada (bookings) ────────────────────────────


@router.post("/nurture/bookings")
def register_nurture_booking(
    body: RegisterBookingRequest,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> dict:
    from datetime import datetime, timezone

    tz_name = body.appointment_timezone or "Europe/Madrid"
    try:
        appt_start = nurture_service.parse_dt(body.appointment_start, default_tz=tz_name)
        booked_at = (
            nurture_service.parse_dt(body.booked_at, default_tz=tz_name)
            if body.booked_at
            else datetime.now(timezone.utc)
        )
    except ValueError as err:
        raise HTTPException(400, f"Fecha inválida: {err}") from err

    booking, created = nurture_service.register_booking(
        db,
        tenant_id=tenant.id,
        appointment_id=body.appointment_id,
        contact_id=body.contact_id,
        contact_name=body.contact_name,
        contact_phone=body.contact_phone,
        contact_email=body.contact_email,
        calendar_id=body.calendar_id,
        calendar_name=body.calendar_name,
        booked_at=booked_at,
        appointment_start=appt_start,
        appointment_timezone=tz_name,
        lead_context=body.lead_context,
        problem_summary=body.problem_summary,
        first_link_id=body.first_link_id,
        first_video_id=body.first_video_id,
        mark_email_sent=body.mark_email_sent,
    )
    loaded = nurture_service.get_booking(db, tenant.id, booking.appointment_id)
    assert loaded is not None
    data = nurture_service.booking_to_dict(db, loaded)
    data["created"] = created
    return data


@router.get("/nurture/bookings")
def list_nurture_bookings(
    status: str | None = None,
    limit: int = 50,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> list[dict]:
    stmt = (
        select(NurtureBooking)
        .where(NurtureBooking.tenant_id == tenant.id)
        .options(
            selectinload(NurtureBooking.first_link),
            selectinload(NurtureBooking.first_video),
            selectinload(NurtureBooking.second_link),
            selectinload(NurtureBooking.second_video),
        )
        .order_by(NurtureBooking.created_at.desc())
        .limit(min(max(limit, 1), 200))
    )
    if status:
        stmt = stmt.where(NurtureBooking.followup_status == status)
    rows = db.execute(stmt).scalars().all()
    return [nurture_service.booking_to_dict(db, b) for b in rows]


@router.get("/nurture/bookings/due")
def list_due_nurture_bookings(
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> list[dict]:
    due = nurture_service.list_due_bookings(db, tenant.id)
    return [nurture_service.booking_to_dict(db, b) for b in due]


@router.get("/nurture/bookings/{appointment_id}")
def get_nurture_booking(
    appointment_id: str,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> dict:
    booking = nurture_service.get_booking(db, tenant.id, appointment_id)
    if not booking:
        raise HTTPException(404, "Booking no encontrado")
    return nurture_service.booking_to_dict(db, booking)


@router.patch("/nurture/bookings/{appointment_id}")
def update_nurture_booking(
    appointment_id: str,
    body: UpdateBookingRequest,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> dict:
    booking = nurture_service.get_booking(db, tenant.id, appointment_id)
    if not booking:
        raise HTTPException(404, "Booking no encontrado")
    appt_dt = None
    if body.appointment_start:
        try:
            appt_dt = nurture_service.parse_dt(
                body.appointment_start, default_tz=booking.appointment_timezone or "Europe/Madrid"
            )
        except ValueError as err:
            raise HTTPException(400, f"Fecha inválida: {err}") from err
    try:
        updated = nurture_service.update_booking(
            db,
            booking,
            action=body.action,
            appointment_start=appt_dt,
            second_link_id=body.second_link_id,
            second_video_id=body.second_video_id,
            reason=body.reason,
        )
    except ValueError as err:
        raise HTTPException(400, str(err)) from err
    loaded = nurture_service.get_booking(db, tenant.id, updated.appointment_id)
    assert loaded is not None
    return nurture_service.booking_to_dict(db, loaded)


@router.delete("/nurture/bookings/{appointment_id}")
def delete_nurture_booking(
    appointment_id: str,
    tenant: Tenant = Depends(api_tenant),
    db: Session = Depends(get_db),
) -> dict:
    booking = nurture_service.get_booking(db, tenant.id, appointment_id)
    if not booking:
        raise HTTPException(404, "Booking no encontrado")
    db.delete(booking)
    db.commit()
    return {"deleted": True, "appointment_id": appointment_id}
