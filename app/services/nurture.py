"""Seguimiento adaptativo pre-llamada para citas agendadas.

Calcula dinámicamente cuándo notificar por Slack según el margen entre el momento
de la reserva (`booked_at`) y la hora de la cita (`appointment_start`), respetando
horas razonables en horario de Madrid (08:30–20:30) para evitar avisos de madrugada
o inmediatamente después de reservar.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..models import (
    FOLLOWUP_CANCELLED,
    FOLLOWUP_PENDING,
    FOLLOWUP_SENT_NOT_OPENED,
    FOLLOWUP_SENT_OPENED,
    FOLLOWUP_SKIPPED_SHORT,
    NurtureBooking,
    TrackedContentLink,
)
from . import links as links_service

QUIET_START = time(8, 30)
QUIET_END = time(20, 30)


def as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_dt(value: str | datetime, default_tz: str = "Europe/Madrid") -> datetime:
    """Parsea un ISO string (con o sin zona horaria) devolviendo datetime UTC aware."""
    if isinstance(value, datetime):
        return as_utc(value)  # type: ignore[return-value]
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        try:
            tz = ZoneInfo(default_tz or "Europe/Madrid")
        except ZoneInfoNotFoundError:
            tz = ZoneInfo("Europe/Madrid")
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def _clamp_business_hours(
    target_utc: datetime,
    booked_utc: datetime,
    appt_utc: datetime,
    tz_name: str = "Europe/Madrid",
) -> datetime:
    """Ajusta un aviso que cae de noche (20:30–08:30) a una hora cómoda sin pisar la cita ni la reserva."""
    try:
        tz = ZoneInfo(tz_name or "Europe/Madrid")
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("Europe/Madrid")

    local = target_utc.astimezone(tz)
    t = local.time()
    if QUIET_START <= t <= QUIET_END:
        return target_utc

    if t < QUIET_START:
        next_morning = local.replace(hour=QUIET_START.hour, minute=QUIET_START.minute, second=0, microsecond=0)
        prev_evening = (local - timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
    else:
        next_morning = (local + timedelta(days=1)).replace(hour=QUIET_START.hour, minute=QUIET_START.minute, second=0, microsecond=0)
        prev_evening = local.replace(hour=20, minute=0, second=0, microsecond=0)

    next_morning_utc = next_morning.astimezone(timezone.utc)
    prev_evening_utc = prev_evening.astimezone(timezone.utc)

    # Preferimos la mañana siguiente (08:30) si aún deja al menos 2h antes de la cita.
    if next_morning_utc <= appt_utc - timedelta(hours=2):
        return next_morning_utc
    # Si la cita es muy temprano por la mañana, adelantamos a las 20:00 de la tarde previa
    # siempre que hayan pasado al menos 4h desde la reserva.
    if prev_evening_utc >= booked_utc + timedelta(hours=4) and prev_evening_utc < appt_utc - timedelta(hours=1):
        return prev_evening_utc
    return target_utc


def compute_adaptive_followup(
    booked_at: datetime,
    appointment_start: datetime,
    *,
    tz_name: str = "Europe/Madrid",
) -> tuple[datetime | None, str, str]:
    """Devuelve `(followup_due_at_utc, policy, reason_es)`.

    Reglas adaptativas según `lead_time = appointment_start - booked_at`:
      1. `>= 72h` (3+ días): 48h (2 días) antes de la cita (garantiza >=24h tras la reserva).
      2. `36h .. <72h`: `max(booked + 20h, appt - 24h)` (~1 día antes, dando >=20h para ver el vídeo).
      3. `14h .. <36h`: ventana corta -> ~40% antes de la cita (mín. 4h antes, mín. 6h tras reservar).
      4. `6h .. <14h`: reserva mismo día -> 3h antes de la cita (mín. 3h tras reservar).
      5. `< 6h`: demasiado cerca -> se omite seguimiento (`None`) para no duplicar tras el email inicial.
    """
    booked_utc = as_utc(booked_at)
    appt_utc = as_utc(appointment_start)
    assert booked_utc is not None and appt_utc is not None

    lead_hours = (appt_utc - booked_utc).total_seconds() / 3600.0
    if lead_hours < 6.0:
        return (
            None,
            FOLLOWUP_SKIPPED_SHORT,
            f"Cita agendada con menos de 6h de antelación ({lead_hours:.1f}h); se omite seguimiento en Slack.",
        )

    if lead_hours >= 72.0:
        raw_due = appt_utc - timedelta(hours=48)
        policy = "standard_48h_before"
        reason = f"Reserva con {lead_hours / 24:.1f} días de margen → seguimiento 48h (2 días) antes de la cita."
    elif lead_hours >= 36.0:
        raw_due = max(booked_utc + timedelta(hours=20), appt_utc - timedelta(hours=24))
        raw_due = min(raw_due, appt_utc - timedelta(hours=12))
        policy = "adaptive_24h_before"
        reason = f"Reserva con {lead_hours:.0f}h de margen → seguimiento adaptado ~24h antes (dando margen tras la reserva)."
    elif lead_hours >= 14.0:
        before_hours = max(4.0, min(12.0, lead_hours * 0.4))
        raw_due = max(booked_utc + timedelta(hours=6), appt_utc - timedelta(hours=before_hours))
        raw_due = min(raw_due, appt_utc - timedelta(hours=3))
        policy = "adaptive_short_window"
        reason = f"Ventana corta ({lead_hours:.0f}h hasta la cita) → seguimiento ~{before_hours:.0f}h antes de la cita."
    else:
        raw_due = max(booked_utc + timedelta(hours=3), appt_utc - timedelta(hours=3))
        policy = "same_day_3h_before"
        reason = f"Reserva el mismo día ({lead_hours:.1f}h hasta la cita) → seguimiento 3h antes."

    due_utc = _clamp_business_hours(raw_due, booked_utc, appt_utc, tz_name=tz_name)
    return due_utc, policy, reason


def register_booking(
    db: Session,
    *,
    tenant_id: int,
    appointment_id: str,
    contact_id: str | None,
    contact_name: str,
    contact_phone: str,
    contact_email: str,
    calendar_id: str | None,
    calendar_name: str,
    booked_at: datetime,
    appointment_start: datetime,
    appointment_timezone: str,
    lead_context: str,
    problem_summary: str,
    first_link_id: int | None,
    first_video_id: int | None,
    mark_email_sent: bool = True,
) -> tuple[NurtureBooking, bool]:
    """Crea o actualiza de forma idempotente un seguimiento de cita. Devuelve `(booking, created)`."""
    existing = db.execute(
        select(NurtureBooking).where(
            NurtureBooking.tenant_id == tenant_id,
            NurtureBooking.appointment_id == appointment_id,
        )
    ).scalar_one_or_none()

    booked_utc = as_utc(booked_at)
    appt_utc = as_utc(appointment_start)
    assert booked_utc is not None and appt_utc is not None

    due_utc, policy, reason = compute_adaptive_followup(
        booked_utc, appt_utc, tz_name=appointment_timezone or "Europe/Madrid"
    )
    status = FOLLOWUP_PENDING if due_utc is not None else FOLLOWUP_SKIPPED_SHORT
    now = datetime.now(timezone.utc)

    if existing is not None:
        if lead_context:
            existing.lead_context = lead_context
        if problem_summary:
            existing.problem_summary = problem_summary
        if first_link_id and not existing.first_link_id:
            existing.first_link_id = first_link_id
        if first_video_id and not existing.first_video_id:
            existing.first_video_id = first_video_id
        if mark_email_sent and existing.email_sent_at is None:
            existing.email_sent_at = now
        if existing.followup_status == FOLLOWUP_PENDING and as_utc(existing.appointment_start) != appt_utc:
            existing.appointment_start = appt_utc
            existing.followup_due_at = due_utc
            existing.followup_policy = policy
            existing.followup_reason = reason
            existing.followup_status = status
        db.commit()
        db.refresh(existing)
        return existing, False

    booking = NurtureBooking(
        tenant_id=tenant_id,
        appointment_id=appointment_id,
        contact_id=contact_id,
        contact_name=contact_name,
        contact_phone=contact_phone,
        contact_email=contact_email,
        calendar_id=calendar_id,
        calendar_name=calendar_name,
        booked_at=booked_utc,
        appointment_start=appt_utc,
        appointment_timezone=appointment_timezone or "Europe/Madrid",
        lead_context=lead_context,
        problem_summary=problem_summary,
        first_link_id=first_link_id,
        first_video_id=first_video_id,
        email_sent_at=now if mark_email_sent else None,
        followup_due_at=due_utc,
        followup_policy=policy,
        followup_reason=reason,
        followup_status=status,
    )
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return booking, True


def _load_booking_query(tenant_id: int):
    return (
        select(NurtureBooking)
        .where(NurtureBooking.tenant_id == tenant_id)
        .options(
            selectinload(NurtureBooking.first_link),
            selectinload(NurtureBooking.first_video),
            selectinload(NurtureBooking.second_link),
            selectinload(NurtureBooking.second_video),
        )
    )


def get_booking(db: Session, tenant_id: int, appointment_id: str) -> NurtureBooking | None:
    return db.execute(
        _load_booking_query(tenant_id).where(NurtureBooking.appointment_id == appointment_id)
    ).scalar_one_or_none()


def list_due_bookings(
    db: Session, tenant_id: int, *, now: datetime | None = None
) -> list[NurtureBooking]:
    """Devuelve citas pendientes cuyo seguimiento adaptativo ya venció y cuya cita aún no pasó."""
    now_utc = as_utc(now) or datetime.now(timezone.utc)
    rows = db.execute(
        _load_booking_query(tenant_id)
        .where(NurtureBooking.followup_status == FOLLOWUP_PENDING)
        .order_by(NurtureBooking.followup_due_at.asc())
    ).scalars().all()

    due: list[NurtureBooking] = []
    for b in rows:
        due_at = as_utc(b.followup_due_at)
        appt_at = as_utc(b.appointment_start)
        if due_at is None or appt_at is None:
            continue
        # Si la cita ya pasó, no tiene sentido notificar seguimiento pre-llamada.
        if appt_at <= now_utc:
            b.followup_status = FOLLOWUP_CANCELLED
            b.followup_reason = "Cita ya pasada antes de enviar seguimiento."
            continue
        if due_at <= now_utc:
            due.append(b)
    db.commit()
    return due


def update_booking(
    db: Session,
    booking: NurtureBooking,
    *,
    action: str,
    appointment_start: datetime | None = None,
    second_link_id: int | None = None,
    second_video_id: int | None = None,
    reason: str | None = None,
) -> NurtureBooking:
    now = datetime.now(timezone.utc)
    if action == "cancel":
        booking.followup_status = FOLLOWUP_CANCELLED
        if reason:
            booking.followup_reason = reason
    elif action == "reschedule" and appointment_start is not None:
        appt_utc = as_utc(appointment_start)
        assert appt_utc is not None
        booking.appointment_start = appt_utc
        due_utc, policy, new_reason = compute_adaptive_followup(
            as_utc(booking.booked_at) or now,
            appt_utc,
            tz_name=booking.appointment_timezone or "Europe/Madrid",
        )
        booking.followup_due_at = due_utc
        booking.followup_policy = policy
        booking.followup_reason = f"Cita reagendada. {new_reason}"
        booking.followup_status = FOLLOWUP_PENDING if due_utc is not None else FOLLOWUP_SKIPPED_SHORT
    elif action == "complete_opened":
        booking.followup_status = FOLLOWUP_SENT_OPENED
        booking.followup_sent_at = now
        if second_link_id is not None:
            booking.second_link_id = second_link_id
        if second_video_id is not None:
            booking.second_video_id = second_video_id
    elif action == "complete_not_opened":
        booking.followup_status = FOLLOWUP_SENT_NOT_OPENED
        booking.followup_sent_at = now
    else:
        raise ValueError(f"Acción de booking no soportada: {action}")
    db.commit()
    db.refresh(booking)
    return booking


def booking_to_dict(db: Session, booking: NurtureBooking) -> dict:
    """Serializa la cita enriquecida con estado LIVE de apertura de vídeo(s)."""
    first_link = booking.first_link
    opened = bool(first_link and first_link.human_click_count > 0)
    human_clicks = first_link.human_click_count if first_link else 0
    first_clicked_at = as_utc(first_link.first_clicked_at) if first_link and first_link.first_clicked_at else None

    # Comprobamos también cualquier otro link enviado al mismo contacto para el mismo vídeo o tras reservar
    # (p.ej. si Germán mandó un enlace manual desde el dashboard).
    watched_video_ids: list[int] = []
    sent_video_ids: list[int] = []
    if booking.first_video_id:
        sent_video_ids.append(booking.first_video_id)
    if opened and booking.first_video_id:
        watched_video_ids.append(booking.first_video_id)

    if booking.contact_id:
        contact_links = db.execute(
            select(TrackedContentLink).where(
                TrackedContentLink.tenant_id == booking.tenant_id,
                TrackedContentLink.contact_id == booking.contact_id,
            )
        ).scalars().all()
        booked_utc = as_utc(booking.booked_at)
        for cl in contact_links:
            if cl.video_id not in sent_video_ids:
                sent_video_ids.append(cl.video_id)
            if cl.human_click_count > 0:
                if cl.video_id not in watched_video_ids:
                    watched_video_ids.append(cl.video_id)
                cl_sent = as_utc(cl.sent_at)
                if booked_utc is None or (cl_sent and cl_sent >= booked_utc - timedelta(hours=1)):
                    opened = True
                    human_clicks = max(human_clicks, cl.human_click_count)
                    cl_first = as_utc(cl.first_clicked_at)
                    if cl_first and (first_clicked_at is None or cl_first < first_clicked_at):
                        first_clicked_at = cl_first

    now_utc = datetime.now(timezone.utc)
    booked_utc = as_utc(booking.booked_at)
    appt_utc = as_utc(booking.appointment_start)
    due_utc = as_utc(booking.followup_due_at)

    return {
        "id": booking.id,
        "appointment_id": booking.appointment_id,
        "contact_id": booking.contact_id,
        "contact_name": booking.contact_name,
        "contact_phone": booking.contact_phone,
        "contact_email": booking.contact_email,
        "calendar_id": booking.calendar_id,
        "calendar_name": booking.calendar_name,
        "booked_at": booked_utc.isoformat() if booked_utc else None,
        "appointment_start": appt_utc.isoformat() if appt_utc else None,
        "appointment_timezone": booking.appointment_timezone,
        "lead_context": booking.lead_context,
        "problem_summary": booking.problem_summary,
        "email_sent_at": as_utc(booking.email_sent_at).isoformat() if booking.email_sent_at else None,
        "followup_due_at": due_utc.isoformat() if due_utc else None,
        "followup_policy": booking.followup_policy,
        "followup_reason": booking.followup_reason,
        "followup_status": booking.followup_status,
        "followup_sent_at": as_utc(booking.followup_sent_at).isoformat() if booking.followup_sent_at else None,
        "hours_since_booking": round((now_utc - booked_utc).total_seconds() / 3600.0, 1) if booked_utc else None,
        "hours_until_appointment": round((appt_utc - now_utc).total_seconds() / 3600.0, 1) if appt_utc else None,
        "first_video_opened": opened,
        "first_video_human_clicks": human_clicks,
        "first_video_clicked_at": first_clicked_at.isoformat() if first_clicked_at else None,
        "sent_video_ids": sent_video_ids,
        "watched_video_ids": watched_video_ids,
        "first_link": (
            {
                "id": first_link.id,
                "token": first_link.token,
                "url": links_service.build_url(first_link.token, first_link.contact_id),
                "video_id": first_link.video_id,
                "video_title": booking.first_video.title if booking.first_video else None,
                "human_click_count": first_link.human_click_count,
                "first_clicked_at": as_utc(first_link.first_clicked_at).isoformat()
                if first_link.first_clicked_at
                else None,
            }
            if first_link
            else None
        ),
        "second_link": (
            {
                "id": booking.second_link.id,
                "token": booking.second_link.token,
                "url": links_service.build_url(booking.second_link.token, booking.second_link.contact_id),
                "video_id": booking.second_link.video_id,
                "video_title": booking.second_video.title if booking.second_video else None,
            }
            if booking.second_link
            else None
        ),
    }
