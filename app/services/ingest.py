"""Orquesta la ingesta de un vídeo: metadata → transcripción → clasificación IA → BBDD."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    SOURCE_LLM,
    STATUS_ACTIVE,
    STATUS_PENDING,
    ContentTag,
    ContentVideo,
    VideoTag,
)
from . import llm, youtube


class IngestError(Exception):
    pass


def _tag_vocabulary(db: Session, tenant_id: int) -> list[str]:
    tags = db.execute(
        select(ContentTag).where(ContentTag.tenant_id == tenant_id)
    ).scalars().all()
    clean: list[str] = []
    seen: set[tuple[str, str]] = set()
    for t in tags:
        name = t.name.strip()
        if ":" in name and name.lower().startswith(("dolor:", "fase:", "objecion:", "objeción:")):
            continue
        key = (t.type, name.lower())
        if key not in seen:
            seen.add(key)
            clean.append(f"{t.type}={name}")
    return clean


def _get_or_create_tag(db: Session, tenant_id: int, name: str, ttype: str) -> ContentTag:
    tag = db.execute(
        select(ContentTag).where(
            ContentTag.tenant_id == tenant_id,
            ContentTag.name == name,
            ContentTag.type == ttype,
        )
    ).scalar_one_or_none()
    if tag is None:
        tag = ContentTag(tenant_id=tenant_id, name=name, type=ttype)
        db.add(tag)
        db.flush()
    return tag


def _apply_classification_tags(
    db: Session, tenant_id: int, video: ContentVideo, tags_data: list[dict], *, approve: bool
) -> None:
    existing_by_tag_id = {vt.tag_id: vt for vt in video.tags}
    for t in tags_data:
        tag = _get_or_create_tag(db, tenant_id, t["name"], t["type"])
        vt = existing_by_tag_id.get(tag.id)
        if vt is None:
            db.add(
                VideoTag(
                    video_id=video.id,
                    tag_id=tag.id,
                    confidence=t["confidence"],
                    source=SOURCE_LLM,
                    approved=approve,
                )
            )
        else:
            vt.confidence = t["confidence"]
            if approve:
                vt.approved = True


def ingest_video(
    db: Session,
    tenant_id: int,
    url_or_id: str,
    *,
    prefetched: dict | None = None,
    auto_approve: bool = False,
    refresh_existing: bool = False,
) -> ContentVideo:
    """Ingesta (o actualiza si refresh_existing=True) un vídeo de YouTube."""
    video_id = youtube.extract_video_id(url_or_id)
    if not video_id:
        raise IngestError("No se reconoció una URL/ID de YouTube válido.")

    redirect_url = youtube.redirect_url_for(url_or_id, video_id)

    existing = db.execute(
        select(ContentVideo).where(
            ContentVideo.tenant_id == tenant_id,
            ContentVideo.youtube_video_id == video_id,
        )
    ).scalar_one_or_none()

    if existing is not None and not refresh_existing:
        if url_or_id.strip().lower().startswith(("http://", "https://")) and redirect_url != existing.youtube_url:
            existing.youtube_url = redirect_url
            db.commit()
            db.refresh(existing)
        return existing

    # 1) Metadata y transcripción: usa datos pre-extraídos si vienen completos; si no, consulta YouTube.
    pf = prefetched or {}
    if pf.get("title"):
        pub = pf.get("published_at")
        if isinstance(pub, str) and pub.strip():
            try:
                pub = datetime.fromisoformat(pub.replace("Z", "+00:00"))
            except ValueError:
                pub = None
        meta = {
            "youtube_video_id": video_id,
            "youtube_url": redirect_url,
            "title": str(pf["title"]).strip(),
            "description": str(pf.get("description") or "").strip(),
            "thumbnail_url": pf.get("thumbnail_url")
            or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            "duration_seconds": pf.get("duration_seconds"),
            "channel_id": pf.get("channel_id"),
            "channel_name": pf.get("channel_name"),
            "published_at": pub,
        }
        transcript = pf.get("transcript")
        lang = pf.get("transcript_lang")
    else:
        meta = youtube.fetch_metadata(video_id)
        transcript, lang = youtube.fetch_transcript(video_id, settings.langs)

    # 2) Clasificación comercial (GPT-6.1 Terra / DeepSeek / mock)
    classification = llm.classify_video(
        title=meta["title"],
        description=meta["description"],
        transcript=transcript,
        tag_vocabulary=_tag_vocabulary(db, tenant_id),
    )

    # 3) Actualizar vídeo existente conservando ID y links trackeados
    if existing is not None:
        if url_or_id.strip().lower().startswith(("http://", "https://")):
            existing.youtube_url = redirect_url
        existing.title = meta["title"] or existing.title
        if meta["description"]:
            existing.description = meta["description"]
        if meta["thumbnail_url"]:
            existing.thumbnail_url = meta["thumbnail_url"]
        if meta["duration_seconds"] is not None:
            existing.duration_seconds = meta["duration_seconds"]
        if meta["channel_id"]:
            existing.channel_id = meta["channel_id"]
        if meta["channel_name"]:
            existing.channel_name = meta["channel_name"]
        if meta["published_at"] is not None:
            existing.published_at = meta["published_at"]
        if transcript:
            existing.transcript = transcript
            existing.transcript_lang = lang
        existing.summary = classification["summary"]
        existing.stage = classification["stage"]
        existing.pain_category = classification["pain_category"]
        existing.use_case = classification["use_case"]
        if auto_approve:
            existing.status = STATUS_ACTIVE
        _apply_classification_tags(db, tenant_id, existing, classification["tags"], approve=auto_approve)
        if auto_approve:
            for vt in existing.tags:
                vt.approved = True
        db.commit()
        db.refresh(existing)
        return existing

    # 4) Persistir vídeo nuevo
    video = ContentVideo(
        tenant_id=tenant_id,
        youtube_video_id=meta["youtube_video_id"],
        youtube_url=redirect_url,
        title=meta["title"],
        description=meta["description"],
        thumbnail_url=meta["thumbnail_url"],
        duration_seconds=meta["duration_seconds"],
        channel_id=meta["channel_id"],
        channel_name=meta["channel_name"],
        published_at=meta["published_at"],
        transcript=transcript,
        transcript_lang=lang,
        summary=classification["summary"],
        stage=classification["stage"],
        pain_category=classification["pain_category"],
        use_case=classification["use_case"],
        status=STATUS_ACTIVE if auto_approve else STATUS_PENDING,
    )
    db.add(video)
    try:
        db.flush()
        _apply_classification_tags(db, tenant_id, video, classification["tags"], approve=auto_approve)
        db.commit()
    except IntegrityError:
        db.rollback()
        again = db.execute(
            select(ContentVideo).where(
                ContentVideo.tenant_id == tenant_id,
                ContentVideo.youtube_video_id == video_id,
            )
        ).scalar_one_or_none()
        if again is not None:
            return again
        raise IngestError(
            "No se pudo guardar el vídeo por un conflicto en la base de datos. "
            "Si persiste, vuelve a desplegar para aplicar la migración."
        )
    db.refresh(video)
    return video
