import hashlib
import json
import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from app.api.deps import _effective_role, get_db, require_admin, require_curator
from app.config import settings
from app.db import SessionLocal
from app.models.batch import Batch
from app.models.event import Event
from app.models.line import Line
from app.models.page import Page
from app.models.transcription import Transcription, TranscriptionKind
from app.models.user import User
from app.services import alignment, import_runner
from app.storage import resolve_image_url

router = APIRouter()

_COMPLETION_TARGET = settings.transcription_target


@router.get("/curators")
def curator_list(
    _: Annotated[User, Depends(require_curator)],
    db: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    rows = (
        db.execute(
            select(User.id, User.email).where(User.role.in_(["curator", "admin"]))
        )
        .mappings()
        .all()
    )
    return [{"user_id": str(r["id"]), "email": r["email"]} for r in rows]


@router.get("/curator/check")
def curator_check(
    _: Annotated[User, Depends(require_curator)],
) -> dict:
    """Lightweight endpoint the frontend uses to verify curator access."""
    return {"ok": True}


@router.get("/stats")
def admin_stats(
    _: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    now = datetime.now(UTC)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = now - timedelta(days=7)

    total_users: int = db.execute(select(func.count(User.id))).scalar_one()

    active_today: int = db.execute(
        select(func.count(func.distinct(Transcription.user_id))).where(
            Transcription.updated_at >= today_start
        )
    ).scalar_one()

    active_week: int = db.execute(
        select(func.count(func.distinct(Transcription.user_id))).where(
            Transcription.updated_at >= week_start
        )
    ).scalar_one()

    total_transcriptions: int = db.execute(
        select(func.count(Transcription.id))
    ).scalar_one()

    text_transcriptions: int = db.execute(
        select(func.count(Transcription.id)).where(
            Transcription.kind == TranscriptionKind.text
        )
    ).scalar_one()

    total_lines: int = db.execute(select(func.count(Line.id))).scalar_one()
    complete_lines: int = db.execute(
        select(func.count(Line.id)).where(
            Line.transcription_count >= _COMPLETION_TARGET
        )
    ).scalar_one()

    completion_pct = (
        round(100.0 * complete_lines / total_lines, 1) if total_lines else 0.0
    )

    total_words: int = db.execute(
        select(
            func.coalesce(
                func.sum(
                    func.array_length(
                        func.string_to_array(func.btrim(Transcription.text), " "), 1
                    )
                ),
                0,
            )
        ).where(
            Transcription.kind == TranscriptionKind.text,
            Transcription.text.isnot(None),
            func.btrim(Transcription.text) != "",
        )
    ).scalar_one()

    return {
        "total_users": total_users,
        "active_today": active_today,
        "active_this_week": active_week,
        "total_transcriptions": total_transcriptions,
        "text_transcriptions": text_transcriptions,
        "overall_completion_pct": completion_pct,
        "total_words": int(total_words),
    }


@router.get("/users")
def admin_users(
    _: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    rows = (
        db.execute(
            select(
                User.id,
                User.display_name,
                User.email,
                User.role,
                User.created_at,
                func.max(Transcription.updated_at).label("last_active"),
                func.count(Transcription.id).label("total_submissions"),
                func.count(
                    case(
                        (Transcription.kind == TranscriptionKind.text, Transcription.id)
                    )
                ).label("text_count"),
                func.count(
                    case(
                        (
                            Transcription.kind == TranscriptionKind.cant_read,
                            Transcription.id,
                        )
                    )
                ).label("cant_read_count"),
                func.count(
                    case(
                        (
                            Transcription.kind.in_(
                                [
                                    TranscriptionKind.bad_crop,
                                    TranscriptionKind.not_hebrew,
                                    TranscriptionKind.not_text,
                                ]
                            ),
                            Transcription.id,
                        )
                    )
                ).label("flag_count"),
            )
            .outerjoin(Transcription, Transcription.user_id == User.id)
            .group_by(
                User.id, User.display_name, User.email, User.role, User.created_at
            )
            .order_by(
                func.count(
                    case(
                        (Transcription.kind == TranscriptionKind.text, Transcription.id)
                    )
                ).desc()
            )
        )
        .mappings()
        .all()
    )

    return [
        {
            "user_id": str(r["id"]),
            "display_name": r["display_name"],
            "email": r["email"],
            "role": r["role"],
            "joined_at": r["created_at"].isoformat() if r["created_at"] else None,
            "last_active": r["last_active"].isoformat() if r["last_active"] else None,
            "total_submissions": r["total_submissions"],
            "text_count": r["text_count"],
            "cant_read_count": r["cant_read_count"],
            "flag_count": r["flag_count"],
        }
        for r in rows
    ]


_VALID_ROLES = {"user", "curator", "admin"}


class UpdateUserRequest(BaseModel):
    role: str


@router.patch("/users/{user_id}")
def admin_update_user(
    user_id: str,
    body: UpdateUserRequest,
    _: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    if body.role not in _VALID_ROLES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid role. Must be one of: {', '.join(sorted(_VALID_ROLES))}",
        )
    try:
        uid = uuid.UUID(user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid user_id") from e

    target = db.get(User, uid)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")

    target.role = body.role
    db.commit()
    return {"user_id": str(target.id), "role": target.role}


@router.get("/coverage")
def admin_coverage(
    _: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    coverage_cte = (
        select(
            Batch.id,
            Batch.external_id,
            func.count(func.distinct(Page.id)).label("total_pages"),
            func.count(Line.id).label("total_lines"),
            func.count(case((Line.transcription_count > 0, Line.id))).label(
                "lines_with_any"
            ),
            func.count(
                case((Line.transcription_count >= _COMPLETION_TARGET, Line.id))
            ).label("lines_complete"),
            func.round(
                100.0
                * func.count(
                    case((Line.transcription_count >= _COMPLETION_TARGET, Line.id))
                )
                / func.nullif(func.count(Line.id), 0),
                1,
            ).label("completion_pct"),
        )
        .join(Page, Page.batch_id == Batch.id)
        .join(Line, Line.page_id == Page.id)
        .group_by(Batch.id, Batch.external_id)
    ).cte("coverage")

    rows = (
        db.execute(
            select(coverage_cte).order_by(
                coverage_cte.c.completion_pct.desc(),
                coverage_cte.c.lines_with_any.desc(),
            )
        )
        .mappings()
        .all()
    )

    return [
        {
            "batch_id": str(r["id"]),
            "external_id": r["external_id"],
            "total_pages": r["total_pages"],
            "total_lines": r["total_lines"],
            "lines_with_any": r["lines_with_any"],
            "lines_complete": r["lines_complete"],
            "completion_pct": float(r["completion_pct"] or 0.0),
        }
        for r in rows
    ]


_VALID_PAGE_STATUSES = {"approved", "rejected", "unreviewed"}
_VALID_TRANSCRIPTION_FILTERS = {"transcribed", "not-transcribed"}


@router.get("/batches")
def admin_batches(
    _: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    rows = (
        db.execute(
            select(Batch.id, Batch.external_id, Batch.source, Batch.license).order_by(
                Batch.external_id
            )
        )
        .mappings()
        .all()
    )
    return [
        {
            "id": str(r["id"]),
            "external_id": r["external_id"],
            "source": r["source"],
            "license": r["license"],
        }
        for r in rows
    ]


@router.get("/transcriptions")
def admin_transcriptions(
    _: Annotated[User, Depends(require_curator)],
    db: Annotated[Session, Depends(get_db)],
    page: int = 1,
    page_size: int = 50,
    user_email: str | None = Query(None),
    batch_id: str | None = Query(None),
    page_id: str | None = Query(None),
) -> dict:
    """
    Flat, paginated list of individual transcription submissions (one row per
    Transcription, i.e. one user's response to one line — regardless of
    `kind`), newest first. Each row carries the submitting user, the line/page
    it belongs to, and the manuscript (batch) the page belongs to.

    `user_email` is an exact, case-insensitive match on the *transcriber's*
    `User.email` (not to be confused with `Batch.submitter_fingerprint`, which
    hashes the email of whoever submitted the source manuscript).

    `batch_id` and `page_id` are exact-match filters on the system-internal
    UUIDs of the batch ("submission id") and page respectively.
    """
    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    offset = (page - 1) * page_size

    batch_uuid: uuid.UUID | None = None
    if batch_id is not None:
        try:
            batch_uuid = uuid.UUID(batch_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="Invalid batch_id") from e

    page_uuid: uuid.UUID | None = None
    if page_id is not None:
        try:
            page_uuid = uuid.UUID(page_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="Invalid page_id") from e

    base_query = (
        select(
            Transcription.id.label("transcription_id"),
            Transcription.kind,
            Transcription.text,
            Transcription.created_at,
            User.id.label("user_id"),
            User.display_name,
            User.email,
            Line.id.label("line_id"),
            Line.line_index,
            Line.external_id.label("line_external_id"),
            Page.id.label("page_id"),
            Page.external_id.label("page_external_id"),
            Batch.id.label("batch_id"),
            Batch.external_id.label("batch_external_id"),
        )
        .join(User, User.id == Transcription.user_id)
        .join(Line, Line.id == Transcription.line_id)
        .join(Page, Page.id == Line.page_id)
        .join(Batch, Batch.id == Page.batch_id)
    )

    if user_email and user_email.strip():
        base_query = base_query.where(
            func.lower(User.email) == user_email.strip().lower()
        )
    if batch_uuid is not None:
        base_query = base_query.where(Page.batch_id == batch_uuid)
    if page_uuid is not None:
        base_query = base_query.where(Line.page_id == page_uuid)

    count_query = select(func.count()).select_from(base_query.subquery())
    total: int = db.execute(count_query).scalar_one()

    rows_query = (
        base_query.order_by(Transcription.created_at.desc(), Transcription.id.desc())
        .offset(offset)
        .limit(page_size)
    )

    rows = db.execute(rows_query).mappings().all()

    items = [
        {
            "transcription_id": str(r["transcription_id"]),
            "kind": r["kind"],
            "text": r["text"],
            "created_at": r["created_at"].isoformat(),
            "user_id": str(r["user_id"]),
            "display_name": r["display_name"],
            "email": r["email"],
            "line_id": str(r["line_id"]),
            "line_index": r["line_index"],
            "line_external_id": r["line_external_id"],
            "page_id": str(r["page_id"]),
            "page_external_id": r["page_external_id"],
            "batch_id": str(r["batch_id"]),
            "batch_external_id": r["batch_external_id"],
        }
        for r in rows
    ]

    total_pages = (total + page_size - 1) // page_size if page_size else 1

    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


@router.get("/pages")
def admin_pages(
    caller: Annotated[User, Depends(require_curator)],
    db: Annotated[Session, Depends(get_db)],
    page: int = 1,
    page_size: int = 50,
    status: Annotated[list[str] | None, Query()] = None,
    batch_id: str | None = Query(None),
    page_id: str | None = Query(None),
    batch_external_id: str | None = Query(None),
    submitter_email: str | None = Query(None),
    transcriptions: str | None = Query(None),
) -> dict:
    """
    Flat paginated list of manuscript pages ordered by (batch, page).
    Each item carries its batch info for display.

    `status` is a repeatable filter (`?status=approved&status=rejected`).
    Omitted/empty means no filtering (all pages). When multiple values are
    given they are OR'd together (e.g. both -> approved OR rejected).

    `unreviewed` as a status value means pages where both `approved` and
    `rejected` are false. It can be combined with other statuses.

    `batch_id` and `page_id` are exact-match filters on the system-internal
    UUIDs of the batch and page respectively. `batch_external_id` is a
    case-insensitive "contains" filter on the human-readable batch id.
    `submitter_email` filters by batches whose `submitter_fingerprint`
    matches the SHA-256 hash of (salt + normalized_email).

    `transcriptions` filters by existing transcription coverage:
    `transcribed` keeps only pages with at least one line that has >0
    transcriptions; `not-transcribed` keeps only pages where every line has
    zero transcriptions. Omitted/empty means no filtering.
    Any curator may use them.
    """
    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    offset = (page - 1) * page_size

    statuses = set(status or [])
    invalid = statuses - _VALID_PAGE_STATUSES
    if invalid:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid status filter(s): {', '.join(sorted(invalid))}",
        )

    transcriptions = (transcriptions or "").strip().lower()
    if transcriptions and transcriptions not in _VALID_TRANSCRIPTION_FILTERS:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid transcriptions filter: {transcriptions}",
        )

    batch_uuid: uuid.UUID | None = None
    if batch_id is not None:
        try:
            batch_uuid = uuid.UUID(batch_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="Invalid batch_id") from e

    page_uuid: uuid.UUID | None = None
    if page_id is not None:
        try:
            page_uuid = uuid.UUID(page_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="Invalid page_id") from e

    status_filter = None
    if statuses:
        conds = []
        if "approved" in statuses:
            conds.append(Page.approved.is_(True))
        if "rejected" in statuses:
            conds.append(Page.rejected.is_(True))
        if "unreviewed" in statuses:
            conds.append(Page.approved.is_(False) & Page.rejected.is_(False))
        if conds:
            status_filter = or_(*conds)

    total_lines_sq = (
        select(func.count(Line.id))
        .where(Line.page_id == Page.id)
        .correlate(Page)
        .scalar_subquery()
    )
    annotated_lines_sq = (
        select(func.count(Line.id))
        .where(Line.page_id == Page.id, Line.transcription_count >= 1)
        .correlate(Page)
        .scalar_subquery()
    )

    # Batch is joined into the count queries too (not just rows_query) so that
    # batch_external_id can be filtered there as well. Every page has exactly
    # one batch (NOT NULL FK), so this join never changes row cardinality.
    count_query = select(func.count(Page.id)).join(Batch, Batch.id == Page.batch_id)
    approved_count_query = (
        select(func.count(Page.id))
        .join(Batch, Batch.id == Page.batch_id)
        .where(Page.approved.is_(True))
    )
    rows_query = (
        select(
            Page.id,
            Page.external_id,
            Page.image_path,
            Page.approved,
            Page.approved_by,
            Page.rejected,
            Page.rejected_by,
            Page.updated_at,
            Batch.id.label("batch_id"),
            Batch.external_id.label("batch_external_id"),
            Batch.source,
            total_lines_sq.label("total_lines"),
            annotated_lines_sq.label("annotated_lines"),
        )
        .join(Batch, Batch.id == Page.batch_id)
        .order_by(Batch.external_id, Page.external_id)
    )

    if batch_uuid is not None:
        count_query = count_query.where(Page.batch_id == batch_uuid)
        approved_count_query = approved_count_query.where(Page.batch_id == batch_uuid)
        rows_query = rows_query.where(Page.batch_id == batch_uuid)

    if page_uuid is not None:
        count_query = count_query.where(Page.id == page_uuid)
        approved_count_query = approved_count_query.where(Page.id == page_uuid)
        rows_query = rows_query.where(Page.id == page_uuid)

    if batch_external_id and batch_external_id.strip():
        pattern = f"%{batch_external_id.strip()}%"
        count_query = count_query.where(Batch.external_id.ilike(pattern))
        approved_count_query = approved_count_query.where(
            Batch.external_id.ilike(pattern)
        )
        rows_query = rows_query.where(Batch.external_id.ilike(pattern))

    if submitter_email and submitter_email.strip():
        normalized = submitter_email.strip().lower()
        fp = hashlib.sha256(
            (settings.submitter_fingerprint_salt + normalized).encode()
        ).hexdigest()
        count_query = count_query.where(Batch.submitter_fingerprint == fp)
        approved_count_query = approved_count_query.where(
            Batch.submitter_fingerprint == fp
        )
        rows_query = rows_query.where(Batch.submitter_fingerprint == fp)

    if status_filter is not None:
        count_query = count_query.where(status_filter)
        rows_query = rows_query.where(status_filter)

    if transcriptions == "transcribed":
        count_query = count_query.where(annotated_lines_sq >= 1)
        approved_count_query = approved_count_query.where(annotated_lines_sq >= 1)
        rows_query = rows_query.where(annotated_lines_sq >= 1)
    elif transcriptions == "not-transcribed":
        count_query = count_query.where(annotated_lines_sq < 1)
        approved_count_query = approved_count_query.where(annotated_lines_sq < 1)
        rows_query = rows_query.where(annotated_lines_sq < 1)

    total: int = db.execute(count_query).scalar_one()
    approved_count: int = db.execute(approved_count_query).scalar_one()

    rows = db.execute(rows_query.offset(offset).limit(page_size)).mappings().all()

    items = [
        {
            "page_id": str(r["id"]),
            "page_external_id": r["external_id"],
            "image_path": r["image_path"],
            "approved": r["approved"],
            "approved_by": str(r["approved_by"]) if r["approved_by"] else None,
            "rejected": r["rejected"],
            "rejected_by": str(r["rejected_by"]) if r["rejected_by"] else None,
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            "batch_id": str(r["batch_id"]),
            "batch_external_id": r["batch_external_id"],
            "source": r["source"],
            "total_lines": r["total_lines"],
            "annotated_lines": r["annotated_lines"],
        }
        for r in rows
    ]

    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "approved_count": approved_count,
        "total_pages": (total + page_size - 1) // page_size if page_size else 0,
    }


@router.get("/page_lines")
def admin_page_lines(
    _: Annotated[User, Depends(require_curator)],
    db: Annotated[Session, Depends(get_db)],
    page_id: str,
) -> dict:
    try:
        pid = uuid.UUID(page_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="invalid page_id") from e

    page = db.get(Page, pid)
    if page is None:
        raise HTTPException(status_code=404, detail="page not found")

    lines = (
        db.execute(
            select(Line).where(Line.page_id == page.id).order_by(Line.line_index)
        )
        .scalars()
        .all()
    )

    line_ids = [line.id for line in lines]
    txn_rows = (
        db.execute(
            select(
                Transcription.line_id,
                Transcription.user_id,
                Transcription.kind,
                Transcription.text,
                Transcription.created_at,
                Transcription.updated_at,
                User.email,
                User.display_name,
            )
            .join(User, User.id == Transcription.user_id)
            .where(Transcription.line_id.in_(line_ids))
        )
        .mappings()
        .all()
    )

    txn_by_line: dict[uuid.UUID, list[dict]] = {}
    for t in txn_rows:
        txn_by_line.setdefault(t["line_id"], []).append(
            {
                "user_id": str(t["user_id"]),
                "display_name": t["display_name"],
                "email": t["email"],
                "kind": t["kind"],
                "text": t["text"],
                "created_at": t["created_at"].isoformat(),
                "updated_at": t["updated_at"].isoformat(),
            }
        )

    # Global 0-based position of this page within the *unfiltered*, stably
    # ordered (batch_external_id, page_external_id) dataset. Lets the curate
    # screen navigate prev/next across the whole dataset without depending on
    # whatever filter produced the list the user arrived from.
    batch_external_id = page.batch.external_id
    rank: int = db.execute(
        select(func.count(Page.id))
        .join(Batch, Batch.id == Page.batch_id)
        .where(
            or_(
                Batch.external_id < batch_external_id,
                and_(
                    Batch.external_id == batch_external_id,
                    Page.external_id < page.external_id,
                ),
            )
        )
    ).scalar_one()
    dataset_total: int = db.execute(select(func.count(Page.id))).scalar_one()

    return {
        "page_id": str(page.id),
        "external_id": page.external_id,
        "batch_external_id": page.batch.external_id,
        "document_name": page.document_name,
        "image_url": resolve_image_url(page.image_path),
        "width_px": page.width_px,
        "height_px": page.height_px,
        "image_rotation": page.image_rotation,
        "approved": page.approved,
        "rejected": page.rejected,
        "rank": rank,
        "dataset_total": dataset_total,
        "lines": [
            {
                "id": str(line.id),
                "external_id": line.external_id,
                "line_index": line.line_index,
                "bbox": line.bbox,
                "polygon": line.polygon,
                "detection_confidence": line.detection_confidence,
                "transcription_count": line.transcription_count,
                "transcriptions": txn_by_line.get(line.id, []),
            }
            for line in lines
        ],
    }


@router.post("/page_lines/suggest_alignment")
def suggest_page_alignment(
    _: Annotated[User, Depends(require_curator)],
    db: Annotated[Session, Depends(get_db)],
    page_id: uuid.UUID,
) -> dict:
    if not settings.orli_align_api_url.strip() or not settings.orli_api_key.get_secret_value().strip():
        raise HTTPException(status_code=503, detail="alignment suggestions are not configured")

    page = db.get(Page, page_id)
    if page is None:
        raise HTTPException(status_code=404, detail="page not found")

    try:
        suggestion = alignment.suggest_alignment(page.image_path, page.width_px, page.height_px)
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="alignment request timed out") from exc
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="could not get an alignment suggestion") from exc

    if not suggestion["lines"]:
        raise HTTPException(status_code=422, detail="no lines were detected")
    return suggestion


# ── Curation save (update page lines, rotation, approval) ────────────────────


class UpdatePageLinesRequest(BaseModel):
    rotation: int | None = None
    lines: list[dict] | None = None
    approved: bool | None = None
    rejected: bool | None = None


# These mirror frontend/src/utils/bbox.ts exactly. Rotation is always a
# lossless 90/180/270 axis transform, so re-deriving "what this line's bbox
# should look like after rotation" server-side lets us tell a pure
# rotation/no-op resend apart from an actual curator edit, per line.
def _rotate_bbox(bbox: dict, rotation: int, img_w: int, img_h: int) -> dict:
    r = rotation % 360
    if r == 90:
        return {"x": img_h - bbox["y"] - bbox["h"], "y": bbox["x"], "w": bbox["h"], "h": bbox["w"]}
    if r == 180:
        return {"x": img_w - bbox["x"] - bbox["w"], "y": img_h - bbox["y"] - bbox["h"], "w": bbox["w"], "h": bbox["h"]}
    if r == 270:
        return {"x": bbox["y"], "y": img_w - bbox["x"] - bbox["w"], "w": bbox["h"], "h": bbox["w"]}
    return dict(bbox)


def _rotate_polygon(poly: list | None, rotation: int, img_w: int, img_h: int) -> list | None:
    if not poly:
        return poly
    r = rotation % 360
    if r == 0:
        return poly

    def rotate_point(pt):
        is_tuple = isinstance(pt, (list, tuple))
        px = float(pt[0] if is_tuple else pt.get("x", 0))
        py = float(pt[1] if is_tuple else pt.get("y", 0))
        if r == 90:
            nx, ny = img_h - py, px
        elif r == 180:
            nx, ny = img_w - px, img_h - py
        else:  # 270
            nx, ny = py, img_w - px
        if is_tuple:
            return [nx, ny, *list(pt[2:])]
        return {**pt, "x": nx, "y": ny}

    return [rotate_point(pt) for pt in poly]


def _bbox_close(a: dict, b: dict, tol: float = 0.5) -> bool:
    return all(math.isclose(float(a.get(k, 0)), float(b.get(k, 0)), abs_tol=tol) for k in ("x", "y", "w", "h"))


def _polygon_close(a: list | None, b: list | None, tol: float = 0.5) -> bool:
    if a is None or b is None:
        return a == b
    if not isinstance(a, list) or not isinstance(b, list) or len(a) != len(b):
        return False
    for pa, pb in zip(a, b):
        pa_is_tuple = isinstance(pa, (list, tuple))
        pb_is_tuple = isinstance(pb, (list, tuple))
        if pa_is_tuple != pb_is_tuple or (pa_is_tuple and len(pa) != len(pb)):
            return False
        ax, ay = (pa[0], pa[1]) if pa_is_tuple else (pa.get("x", 0), pa.get("y", 0))
        bx, by = (pb[0], pb[1]) if pb_is_tuple else (pb.get("x", 0), pb.get("y", 0))
        if not (math.isclose(float(ax), float(bx), abs_tol=tol) and math.isclose(float(ay), float(by), abs_tol=tol)):
            return False
    return True


@router.put("/page_lines")
def update_page_lines(
    _: Annotated[User, Depends(require_curator)],
    db: Annotated[Session, Depends(get_db)],
    page_id: str,
    body: UpdatePageLinesRequest,
) -> dict:
    if body.rotation is not None and body.lines is None:
        raise HTTPException(
            status_code=422,
            detail="lines must be provided when rotation is specified",
        )

    try:
        pid = uuid.UUID(page_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="invalid page_id") from e

    page = db.get(Page, pid)
    if page is None:
        raise HTTPException(status_code=404, detail="page not found")

    old_rotation = page.image_rotation
    if body.rotation is not None:
        page.image_rotation = body.rotation

    if body.rejected is not None and body.approved is not None:
        if body.rejected and body.approved:
            raise HTTPException(
                status_code=422,
                detail="cannot specify both approved and rejected",
            )

    if body.rejected is not None:
        page.rejected = body.rejected
        page.rejected_by = _.id if body.rejected else None
        if body.rejected:
            page.approved = False
            page.approved_by = None

    if body.approved is not None:
        page.approved = body.approved
        page.approved_by = _.id if body.approved else None
        if body.approved:
            page.rejected = False
            page.rejected_by = None

    update_line_ids: list[str] | None = None
    update_line_external_ids: list[str] | None = None

    if body.lines is not None:
        # New rotation for this save (falls back to the pre-existing value
        # when only line edits were sent without a rotation change).
        new_rotation = body.rotation if body.rotation is not None else old_rotation
        delta_rotation = (new_rotation - old_rotation) % 360
        img_w = page.width_px
        img_h = page.height_px

        existing_by_external_id: dict[str, Line] = {
            line.external_id: line
            for line in db.query(Line).filter(Line.page_id == page.id).all()
        }

        # Sort lines by visual flow: top-to-bottom (y asc), right-to-left (x+w desc)
        sorted_lines = sorted(
            body.lines,
            key=lambda ld: (ld["bbox"]["y"], -(ld["bbox"]["x"] + ld["bbox"]["w"])),
        )

        seen_external_ids: set[str] = set()
        result_lines: list[Line] = []

        for idx, line_data in enumerate(sorted_lines):
            external_id = line_data["external_id"]
            seen_external_ids.add(external_id)
            incoming_bbox = line_data["bbox"]
            incoming_polygon = line_data.get("polygon")
            existing = existing_by_external_id.get(external_id)

            if existing is None:
                # Genuinely new line — no prior transcriptions to preserve,
                # and the client's transcription_count is never trusted.
                new_line = Line(
                    page_id=page.id,
                    line_index=idx,
                    bbox=incoming_bbox,
                    polygon=incoming_polygon,
                    detection_confidence=line_data.get("detection_confidence"),
                    external_id=external_id,
                    transcription_count=0,
                )
                db.add(new_line)
                result_lines.append(new_line)
                continue

            # Re-derive what this line's bbox/polygon *should* look like if
            # only the rotation changed and nothing else was edited. If the
            # client's payload matches that exactly, this is a same-content
            # resend (pure rotation or an untouched line on a content edit)
            # and its transcriptions stay intact. If it doesn't match, the
            # curator actually moved/resized this line, so it now points at
            # different pixels and its old transcriptions are invalidated.
            expected_bbox = _rotate_bbox(existing.bbox, delta_rotation, img_w, img_h)
            expected_polygon = _rotate_polygon(existing.polygon, delta_rotation, img_w, img_h)
            unchanged = _bbox_close(incoming_bbox, expected_bbox) and _polygon_close(
                incoming_polygon, expected_polygon
            )

            if not unchanged:
                db.query(Transcription).filter(Transcription.line_id == existing.id).delete(
                    synchronize_session=False
                )
                existing.transcription_count = 0

            existing.bbox = incoming_bbox
            existing.polygon = incoming_polygon
            existing.detection_confidence = line_data.get("detection_confidence")
            existing.line_index = idx
            result_lines.append(existing)

        # Lines whose external_id no longer appears in the payload were
        # actually removed by the curator — cascade correctly wipes their
        # transcriptions/progress rows since the line itself is truly gone.
        removed_external_ids = set(existing_by_external_id) - seen_external_ids
        if removed_external_ids:
            db.query(Line).filter(
                Line.page_id == page.id,
                Line.external_id.in_(removed_external_ids),
            ).delete(synchronize_session=False)

        db.flush()
        update_line_ids = [str(l.id) for l in result_lines]
        update_line_external_ids = [l.external_id for l in result_lines]

    page.curated_at = datetime.now(UTC)
    db.commit()
    db.refresh(page)

    return {
        "page_id": str(page.id),
        "image_rotation": page.image_rotation,
        "approved": page.approved,
        "rejected": page.rejected,
        "line_ids": update_line_ids,
        "line_external_ids": update_line_external_ids,
    }


@router.get("/export")
def admin_export(
    _: Annotated[User, Depends(require_admin)],
) -> StreamingResponse:
    q = (
        select(
            Line.id.label("line_id"),
            Line.external_id.label("line_external_id"),
            Line.line_index,
            Line.bbox,
            Line.polygon,
            Line.detection_confidence,
            Page.id.label("page_id"),
            Page.external_id.label("page_external_id"),
            Page.document_name,
            Page.image_path,
            Page.image_rotation,
            Batch.id.label("batch_id"),
            Batch.external_id.label("batch_external_id"),
            Batch.source,
            Batch.license,
            Transcription.user_id,
            Transcription.kind,
            Transcription.text,
            Transcription.created_at.label("txn_created_at"),
            Transcription.updated_at.label("txn_updated_at"),
        )
        .join(Page, Page.id == Line.page_id)
        .join(Batch, Batch.id == Page.batch_id)
        .join(Transcription, Transcription.line_id == Line.id)
        .where(Line.transcription_count >= 1)
        .order_by(
            Batch.external_id, Page.external_id, Line.line_index, Transcription.user_id
        )
    )

    def generate():
        # Opens its own session so the DI-managed session is not closed
        # before Starlette begins iterating this generator.
        with SessionLocal() as db:
            current_line_id = None
            current_record: dict | None = None
            for row in db.execute(q).mappings():
                lid = row["line_id"]
                if lid != current_line_id:
                    if current_record is not None:
                        yield json.dumps(current_record, ensure_ascii=False) + "\n"
                    current_line_id = lid
                    current_record = {
                        "line_id": str(lid),
                        "external_id": row["line_external_id"],
                        "line_index": row["line_index"],
                        "bbox": row["bbox"],
                        "polygon": row["polygon"],
                        "detection_confidence": row["detection_confidence"],
                        "page": {
                            "id": str(row["page_id"]),
                            "external_id": row["page_external_id"],
                            "document_name": row["document_name"],
                            "image_path": row["image_path"],
                            "image_rotation": row["image_rotation"],
                        },
                        "batch": {
                            "id": str(row["batch_id"]),
                            "external_id": row["batch_external_id"],
                            "source": row["source"],
                            "license": row["license"],
                        },
                        "transcriptions": [],
                    }
                current_record["transcriptions"].append(  # type: ignore[index]
                    {
                        "user_id": str(row["user_id"]),
                        "kind": row["kind"].value,
                        "text": row["text"],
                        "created_at": row["txn_created_at"].isoformat(),
                        "updated_at": row["txn_updated_at"].isoformat(),
                    }
                )
            if current_record is not None:
                yield json.dumps(current_record, ensure_ascii=False) + "\n"

    return StreamingResponse(
        generate(),
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": 'attachment; filename="transcriptor_export.jsonl"'
        },
    )


@router.get("/queue")
def admin_queue(
    _: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    line_stats = (
        db.execute(
            select(
                func.count(Line.id).label("total"),
                func.count(case((Line.transcription_count == 0, Line.id))).label(
                    "untouched"
                ),
                func.count(
                    case(
                        (
                            (Line.transcription_count > 0)
                            & (Line.transcription_count < _COMPLETION_TARGET),
                            Line.id,
                        )
                    )
                ).label("in_progress"),
                func.count(
                    case((Line.transcription_count >= _COMPLETION_TARGET, Line.id))
                ).label("complete"),
            )
        )
        .mappings()
        .one()
    )

    # pages_started: at least one line touched
    pages_started: int = db.execute(
        select(func.count(func.distinct(Line.page_id))).where(
            Line.transcription_count > 0
        )
    ).scalar_one()

    # pages_covered: every line has >= 1 transcription
    pages_covered: int = db.execute(
        select(func.count(Page.id)).where(
            select(Line.id).where(Line.page_id == Page.id).exists(),
            ~select(Line.id)
            .where(Line.page_id == Page.id, Line.transcription_count < 1)
            .exists(),
        )
    ).scalar_one()

    # pages_complete: every line has >= COMPLETION_TARGET transcriptions
    pages_complete: int = db.execute(
        select(func.count(Page.id)).where(
            select(Line.id).where(Line.page_id == Page.id).exists(),
            ~select(Line.id)
            .where(
                Line.page_id == Page.id,
                Line.transcription_count < _COMPLETION_TARGET,
            )
            .exists(),
        )
    ).scalar_one()

    # batches_complete: has at least one line, and every line has
    # >= COMPLETION_TARGET transcriptions. Without the existence guard, a
    # batch with zero pages/lines is vacuously "complete" (no line fails the
    # NOT EXISTS check) while being entirely absent from /admin/coverage,
    # which inner-joins it away — mirrors the pages_complete guard above.
    batches_complete: int = db.execute(
        select(func.count(Batch.id)).where(
            select(Line.id)
            .join(Page, Page.id == Line.page_id)
            .where(Page.batch_id == Batch.id)
            .exists(),
            ~select(Page.id)
            .join(Line, Line.page_id == Page.id)
            .where(
                Page.batch_id == Batch.id,
                Line.transcription_count < _COMPLETION_TARGET,
            )
            .exists(),
        )
    ).scalar_one()

    return {
        "total_lines": line_stats["total"],
        "lines_untouched": line_stats["untouched"],
        "lines_with_any": line_stats["total"] - line_stats["untouched"],
        "lines_in_progress": line_stats["in_progress"],
        "lines_complete": line_stats["complete"],
        "pages_started": pages_started,
        "pages_covered": pages_covered,
        "pages_complete": pages_complete,
        "batches_complete": batches_complete,
    }


# ── User-reported problems ────────────────────────────────────────────────────
#
# Backed by `Event` rows with event_type="reported_problem" or "problem" (see
# app/api/routes/session.py) rather than a dedicated table.
# page_id/batch_id live inside Event.payload (JSONB) for these events, so we
# extract them with a `->>` cast to join back to Page/Batch; Event.line_id is
# a real FK column and joins directly to Line when the reporter was focused
# on a specific line.


@router.get("/reports")
def admin_reports(
    _: Annotated[User, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    page: int = 1,
    page_size: int = 50,
) -> dict:
    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    offset = (page - 1) * page_size

    payload_page_id = cast(Event.payload["page_id"].astext, PG_UUID)

    total: int = db.execute(
        select(func.count(Event.id)).where(
            Event.event_type.in_(("reported_problem", "problem"))
        )
    ).scalar_one()

    rows = (
        db.execute(
            select(
                Event.id,
                Event.created_at,
                Event.payload,
                Event.line_id,
                User.id.label("user_id"),
                User.display_name,
                User.email,
                Page.id.label("page_id"),
                Page.external_id.label("page_external_id"),
                Page.document_name,
                Batch.id.label("batch_id"),
                Batch.external_id.label("batch_external_id"),
                Line.external_id.label("line_external_id"),
                Line.line_index,
            )
            .join(User, User.id == Event.user_id)
            .outerjoin(Page, Page.id == payload_page_id)
            .outerjoin(Batch, Batch.id == Page.batch_id)
            .outerjoin(Line, Line.id == Event.line_id)
            .where(Event.event_type.in_(("reported_problem", "problem")))
            .order_by(Event.created_at.desc())
            .offset(offset)
            .limit(page_size)
        )
        .mappings()
        .all()
    )

    items = [
        {
            "event_id": str(r["id"]),
            "created_at": r["created_at"].isoformat(),
            "description": (r["payload"] or {}).get("description"),
            "user_id": str(r["user_id"]),
            "display_name": r["display_name"],
            "email": r["email"],
            "page_id": str(r["page_id"])
            if r["page_id"]
            else (r["payload"] or {}).get("page_id"),
            "page_external_id": r["page_external_id"]
            or (r["payload"] or {}).get("page_external_id"),
            "document_name": r["document_name"],
            "batch_id": str(r["batch_id"])
            if r["batch_id"]
            else (r["payload"] or {}).get("batch_id"),
            "batch_external_id": r["batch_external_id"]
            or (r["payload"] or {}).get("batch_external_id"),
            "line_id": str(r["line_id"]) if r["line_id"] else None,
            "line_external_id": r["line_external_id"],
            "line_index": r["line_index"],
        }
        for r in rows
    ]

    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": (total + page_size - 1) // page_size if page_size else 0,
    }


# ── Source-data import ────────────────────────────────────────────────────────


class ImportStartRequest(BaseModel):
    mode: Literal["local-folder", "default-s3", "custom-s3"]
    source: str
    license: str
    # local-folder: filesystem path on the server. default-s3: optional key
    # prefix within the configured bucket. custom-s3: full s3://bucket/prefix URI.
    data_path: str | None = None
    clear_existing: bool = False
    metadata_only: bool = False
    backfill_raw_images: bool = False
    # custom-s3 only. Passed to the subprocess via env, never stored or returned.
    s3_key: str | None = None
    s3_secret: str | None = None
    s3_region: str | None = None


@router.get("/import/status")
def admin_import_status(
    _: Annotated[User, Depends(require_admin)],
) -> dict:
    state = import_runner.get_status()
    return {
        **state.to_public_dict(),
        "default_s3_available": import_runner.default_s3_available(),
    }


@router.get("/import/logs")
def admin_import_logs(
    _: Annotated[User, Depends(require_admin)],
    tail: int | None = None,
) -> dict:
    return {"logs": import_runner.get_logs(tail=tail)}


@router.post("/import")
def admin_import_start(
    _: Annotated[User, Depends(require_admin)],
    body: ImportStartRequest,
) -> dict:
    try:
        state = import_runner.start_import(
            mode=body.mode,
            source=body.source,
            license_=body.license,
            data_path=body.data_path,
            s3_key=body.s3_key,
            s3_secret=body.s3_secret,
            s3_region=body.s3_region,
            clear_existing=body.clear_existing,
            metadata_only=body.metadata_only,
            backfill_raw_images=body.backfill_raw_images,
        )
    except import_runner.ImportAlreadyRunning as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except import_runner.ImportConfigError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return state.to_public_dict()
