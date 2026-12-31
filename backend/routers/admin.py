import gzip
import io
import json
import struct
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.future import select
from sqlalchemy import delete, func, update

from db import get_db, engine
from models.users import User
from models.profile import UserProfileData
from models.global_settings import GlobalSettings
from models.media import Media
from models.collection import Collection
from models.sync import SyncJob, SyncStatus
from models.base import CollectionSource, MediaType
from models.media_request import MediaRequest, RequestStatus
from models.users import UserSettings
from dependencies import require_admin
from core.url_validator import validate_service_url
from core.backup import asyncpg_conn, restore_backup
import schemas
from core.timeutil import utcnow

router = APIRouter()


async def _get_or_create_global_settings(db: AsyncSession) -> GlobalSettings:
    result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
    gs = result.scalar_one_or_none()
    if not gs:
        gs = GlobalSettings(id=1)
        db.add(gs)
        await db.flush()
    return gs


@router.get("/settings", response_model=schemas.GlobalSettings)
async def get_global_settings(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    return await _get_or_create_global_settings(db)


@router.post("/settings/test-mdblist")
async def test_global_mdblist(
    body: schemas.ApiKeyTestRequest,
    response: Response,
    _: User = Depends(require_admin),
):
    from core import mdblist

    response.headers["Cache-Control"] = "no-store"
    api_key = body.key.get_secret_value().strip()
    if not api_key or not await mdblist.validate_api_key(api_key):
        raise HTTPException(status_code=400, detail="Failed to connect to MDBList")
    return {"status": "ok"}


@router.post("/settings/test-tmdb")
async def test_global_tmdb(
    body: schemas.ApiKeyTestRequest,
    response: Response,
    _: User = Depends(require_admin),
):
    from core import tmdb

    response.headers["Cache-Control"] = "no-store"
    api_key = body.key.get_secret_value().strip()
    if not api_key or not await tmdb.validate_api_key(api_key):
        raise HTTPException(status_code=400, detail="Failed to connect to TMDB")
    return {"status": "ok"}


@router.post("/settings/test-tvdb")
async def test_global_tvdb(
    body: schemas.ApiKeyTestRequest,
    response: Response,
    _: User = Depends(require_admin),
):
    from core import tvdb

    response.headers["Cache-Control"] = "no-store"
    api_key = body.key.get_secret_value().strip()
    pin = body.pin.get_secret_value().strip() if body.pin else None
    if not api_key or not await tvdb.validate_api_key(api_key, pin=pin or None):
        raise HTTPException(status_code=400, detail="Failed to connect to TVDB")
    return {"status": "ok"}


@router.post("/settings/test-seerrcatalog")
async def test_global_seerrcatalog(
    body: schemas.SeerrCatalogConnectionTestRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    from core import seerrcatalog

    response.headers["Cache-Control"] = "no-store"
    url = await validate_service_url(body.url.strip(), "SeerrCatalog URL")
    if not url:
        raise HTTPException(422, "SeerrCatalog URL is required")
    token = body.token.get_secret_value().strip() if body.token else ""
    if not token:
        # Never forward a stored key to a newly entered server address.
        result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
        gs = result.scalar_one_or_none()
        if not gs or (gs.seerrcatalog_url or "").rstrip("/") != url.rstrip("/"):
            raise HTTPException(422, "Enter the SeerrCatalog API key when testing a new server URL")
        token = gs.seerrcatalog_token
    if not token:
        raise HTTPException(422, "SeerrCatalog API key is required")
    return {"status": "ok", "users": await seerrcatalog.list_users(url, token)}


@router.post("/settings/test-seerr")
async def test_global_seerr(
    body: schemas.SeerrConnectionTestRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    from core import seerr

    response.headers["Cache-Control"] = "no-store"
    url = await validate_service_url(body.url.strip(), "Seerr URL")
    if not url:
        raise HTTPException(422, "Seerr URL is required")
    token = body.token.get_secret_value().strip() if body.token else ""
    if not token:
        # Never forward a stored key to a newly entered server address.
        result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
        gs = result.scalar_one_or_none()
        if not gs or (gs.seerr_url or "").rstrip("/") != url.rstrip("/"):
            raise HTTPException(422, "Enter the Seerr API key when testing a new server URL")
        token = gs.seerr_token
    if not token:
        raise HTTPException(422, "Seerr API key is required")
    return {"status": "ok", "users": await seerr.list_users(url, token)}


@router.patch("/settings", response_model=schemas.GlobalSettings)
async def update_global_settings(
    body: schemas.GlobalSettings,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    gs = await _get_or_create_global_settings(db)

    update_data = body.model_dump(exclude_unset=True)

    if "mdblist_api_key" in update_data and update_data["mdblist_api_key"]:
        from core import mdblist

        if not await mdblist.validate_api_key(update_data["mdblist_api_key"]):
            raise HTTPException(status_code=400, detail="Invalid MDBList API key")

    if "seerr_token" in body.model_fields_set:
        update_data["seerr_token"] = body.seerr_token.strip() if body.seerr_token else None
    if "seerrcatalog_token" in body.model_fields_set:
        update_data["seerrcatalog_token"] = body.seerrcatalog_token.strip() if body.seerrcatalog_token else None
    url_fields = {"seerrcatalog_url": "SeerrCatalog URL", "radarr_url": "Radarr URL", "sonarr_url": "Sonarr URL", "seerr_url": "Seerr URL"}
    for field, label in url_fields.items():
        if field in update_data and update_data[field]:
            update_data[field] = await validate_service_url(update_data[field], label)

    for provider in ("seerr", "seerrcatalog"):
        url_field, key_field = f"{provider}_url", f"{provider}_token"
        old_url = (getattr(gs, url_field, None) or "").rstrip("/")
        if url_field in update_data and update_data[url_field] and update_data[url_field].rstrip("/") != old_url and getattr(gs, key_field, None) and not update_data.get(key_field):
            raise HTTPException(422, "Enter the API key when changing the request service URL")

    # NULL/empty is meaningful here (it means aired order, the historical
    # behaviour), so only a value that is actually set gets validated. Stored
    # normalised so every reader compares order keys.
    if update_data.get("default_episode_order"):
        from core.episode_order import validate_default_episode_order

        try:
            order_key = validate_default_episode_order(update_data["default_episode_order"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        update_data["default_episode_order"] = order_key
        if order_key.startswith("tvdb:") and not (
            update_data.get("tvdb_api_key") or gs.tvdb_api_key
        ):
            raise HTTPException(status_code=400, detail="TVDB API key not configured")

    # Destinations are explicit: never silently switch a request provider.
    if update_data.get("seerr_enabled", getattr(gs, "seerr_enabled", False)) and update_data.get("seerrcatalog_enabled", getattr(gs, "seerrcatalog_enabled", False)):
        raise HTTPException(422, "Disable Seerr before enabling SeerrCatalog, or disable SeerrCatalog before enabling Seerr")
    from core import seerrcatalog
    catalog_enabled = update_data.get("seerrcatalog_enabled", getattr(gs, "seerrcatalog_enabled", False))
    catalog_url = update_data.get("seerrcatalog_url", getattr(gs, "seerrcatalog_url", None))
    catalog_key = update_data.get("seerrcatalog_token", getattr(gs, "seerrcatalog_token", None))
    catalog_users = update_data.get("seerrcatalog_users", getattr(gs, "seerrcatalog_users", None)) or {}
    if any(not key.isdecimal() or int(key) <= 0 or str(int(key)) != key or value <= 0 for key, value in catalog_users.items()) or len(set(catalog_users.values())) != len(catalog_users):
        raise HTTPException(422, "Each Scrob user must have a distinct valid SeerrCatalog account")
    if catalog_enabled and not (catalog_url and catalog_key):
        raise HTTPException(422, "SeerrCatalog URL and API key are required")
    if catalog_enabled and any(key.startswith("seerrcatalog_") for key in update_data):
        remote_ids = {user["id"] for user in await seerrcatalog.list_users(catalog_url, catalog_key)}
        for local_id, remote_id in catalog_users.items():
            result = await db.execute(select(User).where(User.id == int(local_id)))
            if remote_id not in remote_ids or result.scalar_one_or_none() is None:
                raise HTTPException(422, "Unknown account in SeerrCatalog mapping")

    from core import seerr
    enabled = update_data.get("seerr_enabled", getattr(gs, "seerr_enabled", False))
    seerr_url = update_data.get("seerr_url", getattr(gs, "seerr_url", None))
    seerr_token = update_data.get("seerr_token", getattr(gs, "seerr_token", None))
    mapping = update_data.get("seerr_users", getattr(gs, "seerr_users", None)) or {}
    if any(not key.isdecimal() or int(key) <= 0 or str(int(key)) != key or value <= 0 for key, value in mapping.items()):
        raise HTTPException(422, "Invalid Seerr user mapping")
    if len(set(mapping.values())) != len(mapping):
        raise HTTPException(422, "Each Scrob user must have a distinct Seerr account")
    if enabled and not (seerr_url and seerr_token):
        raise HTTPException(422, "Seerr URL and API key are required")
    if enabled and any(k in update_data for k in ("seerr_enabled", "seerr_url", "seerr_token", "seerr_users")):
        for local_id, remote_id in mapping.items():
            user_result = await db.execute(select(User).where(User.id == int(local_id)))
            if user_result.scalar_one_or_none() is None:
                raise HTTPException(422, "Unknown Scrob user in Seerr mapping")
            await seerr.check_user(seerr_url, seerr_token, remote_id)

    for field, value in update_data.items():
        if hasattr(gs, field):
            setattr(gs, field, value)

    await db.commit()
    await db.refresh(gs)
    return gs


@router.get("/users", response_model=list[schemas.AdminUser])
async def list_users(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    result = await db.execute(
        select(User, UserProfileData)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .order_by(User.created_at.asc())
    )
    return [
        schemas.AdminUser(
            id=u.id,
            username=u.username,
            email=u.email,
            is_admin=u.is_admin,
            api_key=u.api_key,
            created_at=u.created_at,
            avatar_url=f"/profile/avatar/{u.id}" if (p and p.avatar_path) else None,
            totp_enabled=u.totp_enabled,
        )
        for u, p in result.all()
    ]


@router.post("/users", response_model=schemas.AdminUser, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: schemas.AdminUserCreate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Manually provision a user. Unlike self-registration this ignores the
    ENABLE_REGISTRATIONS gate and marks the email confirmed - the admin is
    vouching for the account - so the user can sign in right away."""
    from core.security import get_password_hash
    from models.base import UserRole
    from routers.auth import _generate_api_key

    username = body.username.strip()
    email = body.email.strip().lower()

    existing = await db.execute(
        select(User).where((User.email == email) | (User.username == username))
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email or username already exists",
        )

    user = User(
        username=username,
        email=email,
        password_hash=get_password_hash(body.password),
        api_key=_generate_api_key(),
        role=UserRole.admin if body.is_admin else UserRole.user,
        is_admin=body.is_admin,
        email_confirmed=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    return schemas.AdminUser(
        id=user.id,
        username=user.username,
        email=user.email,
        is_admin=user.is_admin,
        api_key=user.api_key,
        created_at=user.created_at,
        avatar_url=None,
    )


@router.patch("/users/{user_id}/toggle-admin", response_model=schemas.AdminUser)
async def toggle_admin(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    # Prevent removing your own admin if you're the only one
    if target.id == current_user.id and target.is_admin:
        count_result = await db.execute(
            select(func.count()).select_from(User).where(User.is_admin.is_(True))
        )
        if count_result.scalar_one() <= 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You are the sole admin. Promote another user before removing your own admin rights.",
            )

    target.is_admin = not target.is_admin
    await db.commit()
    await db.refresh(target)
    return target


@router.post("/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: int,
    body: schemas.AdminPasswordReset,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Set a new password for any user - for instances without SMTP, where the
    self-service forgot-password email flow isn't available (#445)."""
    from core.security import get_password_hash
    from models.password_reset import PasswordResetToken

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    target.password_hash = get_password_hash(body.password)
    # Any emailed reset link issued before this is now moot.
    await db.execute(delete(PasswordResetToken).where(PasswordResetToken.user_id == user_id))
    await db.commit()
    return {"status": "password reset"}


@router.post("/users/{user_id}/disable-2fa")
async def disable_user_2fa(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Turn off two-factor auth for a user who lost their authenticator and
    backup codes. The user can set it up again from their own settings."""
    from models.users import TotpBackupCode

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if not target.totp_enabled:
        raise HTTPException(status_code=400, detail="2FA is not enabled for this user")

    target.totp_enabled = False
    target.totp_secret = None
    await db.execute(delete(TotpBackupCode).where(TotpBackupCode.user_id == user_id))
    await db.commit()
    return {"status": "2FA disabled"}


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if user_id == current_user.id:
        count_result = await db.execute(select(func.count()).select_from(User))
        if count_result.scalar_one() > 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You cannot delete your own account while other users exist.",
            )

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()
    return {"status": "deleted"}


@router.get("/backup")
async def backup_database(_: User = Depends(require_admin)):
    conn = await asyncpg_conn()
    try:
        rows = await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename != 'alembic_version'"
        )
        tables = [r["tablename"] for r in rows]

        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            header = json.dumps({"version": 1, "tables": tables}).encode()
            gz.write(struct.pack(">I", len(header)))
            gz.write(header)
            for table in tables:
                data_buf = io.BytesIO()
                await conn.copy_from_table(table, output=data_buf, format="binary")
                data = data_buf.getvalue()
                name_bytes = table.encode()
                gz.write(struct.pack(">H", len(name_bytes)))
                gz.write(name_bytes)
                gz.write(struct.pack(">Q", len(data)))
                gz.write(data)

        payload = buf.getvalue()
        timestamp = utcnow().strftime("%Y%m%d_%H%M%S")
        filename = f"scrob_backup_{timestamp}.bak"
        return Response(
            content=payload,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(payload)),
            },
        )
    finally:
        await conn.close()


@router.get("/maintenance/cache-stats")
async def get_cache_stats(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    from models.image_cache import ImageCache
    total_size = (await db.execute(select(func.sum(ImageCache.file_size)))).scalar() or 0
    count = (await db.execute(select(func.count(ImageCache.id)))).scalar() or 0
    gs = (await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))).scalar_one_or_none()
    return {
        "total_size_bytes": total_size,
        "entry_count": count,
        "limit_gb": gs.image_cache_limit_gb if gs else None,
    }


@router.post("/maintenance/clear-cache")
async def admin_clear_cache(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Delete all cached TMDB images on disk and clear their database records."""
    from core.image_cache import clear_image_cache
    await clear_image_cache(db)
    return {"status": "success", "message": "Image cache cleared successfully"}


@router.post("/maintenance/heal")
async def admin_heal_metadata(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Re-enrich all collection items server-wide that are missing poster/date metadata."""
    # TMDB metadata isn't user-specific, so resolve the key the same way every
    # other TMDB path does: this admin's own key, then the global one (#336).
    from routers.sync import _get_effective_tmdb_key

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    effective_key = await _get_effective_tmdb_key(db, settings)
    if not effective_key:
        raise HTTPException(
            status_code=400,
            detail="No TMDB Read Access Token is configured. Set one in Admin settings or in your account Settings.",
        )
    job = SyncJob(user_id=current_user.id, source=CollectionSource.tmdb, job_type="heal", status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)
    background_tasks.add_task(run_admin_heal, effective_key, current_user.id, job.id)
    return {"status": "started", "message": "Server-wide metadata heal is running in the background"}


async def run_admin_heal(api_key: str, user_id: int | None = None, job_id: int | None = None):
    from models.show import Show
    from routers.sync import batch_enrich_items
    from core.enrichment import is_unmapped_tvdb_episode
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        async def _update_job(**kwargs):
            if job_id is None:
                return
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(updated_at=func.now(), **kwargs))
            await db.commit()

        try:
            await _update_job(status=SyncStatus.running)

            coll_q = await db.execute(
                select(Media)
                .where(
                    Media.poster_path.is_(None),
                    Media.id.in_(select(Collection.media_id).distinct()),
                )
            )
            items = coll_q.scalars().all()

            movies = [m for m in items if m.media_type == MediaType.movie and m.tmdb_id]
            # Episodes enriched from TVDB (see #101) have no real TMDB
            # counterpart to re-fetch — retrying would just 404 every time.
            episodes = [
                m for m in items
                if m.media_type == MediaType.episode and m.show_id and m.season_number is not None
                and m.episode_number is not None and not is_unmapped_tvdb_episode(m)
            ]

            if not movies and not episodes:
                print("Admin heal: nothing to fix server-wide")
                await _update_job(status=SyncStatus.completed, total_items=0, stats={"healed": True})
                return

            print(f"Admin heal: {len(movies)} movies, {len(episodes)} episodes to re-enrich")

            show_ids = list({m.show_id for m in episodes})
            show_tmdb_map: dict[int, int] = {}
            if show_ids:
                shows_q = await db.execute(select(Show).where(Show.id.in_(show_ids)))
                for s in shows_q.scalars().all():
                    if s.tmdb_id:
                        show_tmdb_map[s.id] = s.tmdb_id

            to_enrich = [(m, None) for m in movies] + [
                (m, show_tmdb_map[m.show_id]) for m in episodes if m.show_id in show_tmdb_map
            ]

            await _update_job(total_items=len(to_enrich), processed_items=0)
            await batch_enrich_items(db, to_enrich, api_key=api_key, user_id=user_id)
            await db.commit()
            await _update_job(processed_items=len(to_enrich), status=SyncStatus.completed, stats={"healed": True})
            print(f"Admin heal complete: processed {len(to_enrich)} items")
        except Exception as e:
            print(f"Admin heal failed: {e}")
            import traceback
            traceback.print_exc()
            await _update_job(status=SyncStatus.failed, error_message=str(e)[:900])


@router.post("/restore")
async def restore_database(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    if not (file.filename or "").endswith(".bak"):
        raise HTTPException(status_code=400, detail="Only .bak backup files are accepted.")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    # Release the SQLAlchemy session's open transaction before the raw asyncpg
    # TRUNCATE. get_current_user (via require_admin) holds ACCESS SHARE on `users`
    # for the duration of the transaction; TRUNCATE needs ACCESS EXCLUSIVE on all
    # tables and would deadlock waiting for that lock to be released.
    await db.rollback()

    try:
        await restore_backup(content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {"status": "restored"}


# ── Media requests (approval queue) ──────────────────────────────────────────

@router.get("/requests/pending-count")
async def pending_requests_count(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    result = await db.execute(
        select(func.count()).select_from(MediaRequest).where(MediaRequest.status == RequestStatus.pending)
    )
    return {"pending": result.scalar_one()}


@router.get("/requests")
async def list_requests(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    result = await db.execute(
        select(MediaRequest, User)
        .join(User, User.id == MediaRequest.user_id)
        .order_by(MediaRequest.updated_at.desc())
    )
    rows = result.all()
    return [
        {
            "id":          req.id,
            "tmdb_id":     req.tmdb_id,
            "media_type":  req.media_type,
            "title":       req.title,
            "poster_path": req.poster_path,
            "status":      req.status.value,
            "reviewed_by": req.reviewed_by,
            "created_at":  req.created_at,
            "updated_at":  req.updated_at,
            "user": {
                "id":           user.id,
                "username":     user.username,
                "display_name": user.username,
            },
        }
        for req, user in rows
    ]


@router.post("/requests/{request_id}/approve")
async def approve_request(
    request_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    req_q = await db.execute(select(MediaRequest).where(MediaRequest.id == request_id))
    req = req_q.scalar_one_or_none()
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")

    gs = await _get_or_create_global_settings(db)
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == req.user_id))
    settings = settings_q.scalar_one_or_none()

    if req.media_type == "movie":
        from routers.media import _effective_radarr
        from core import radarr as radarr_core
        radarr_cfg = _effective_radarr(settings, gs)
        if not radarr_cfg:
            raise HTTPException(status_code=400, detail="Radarr not configured")
        try:
            await radarr_core.add_movie(
                url=radarr_cfg.radarr_url,
                token=radarr_cfg.radarr_token,
                tmdb_id=req.tmdb_id,
                title=req.title or "",
                root_folder=radarr_cfg.radarr_root_folder,
                quality_profile_id=radarr_cfg.radarr_quality_profile,
                tags=radarr_cfg.radarr_tags,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Radarr error: {e}")

    elif req.media_type == "series":
        from routers.media import _effective_sonarr, get_user_tmdb_key
        from core import sonarr as sonarr_core, tmdb as tmdb_core
        sonarr_cfg = _effective_sonarr(settings, gs)
        if not sonarr_cfg:
            raise HTTPException(status_code=400, detail="Sonarr not configured")
        try:
            tmdb_key = await get_user_tmdb_key(db, current_user.id)
            ext_ids = await tmdb_core.get_external_ids(req.tmdb_id, "tv", api_key=tmdb_key)
            tvdb_id = ext_ids.get("tvdb_id")
            if not tvdb_id:
                raise HTTPException(status_code=400, detail="Could not find TVDB ID")
            await sonarr_core.add_series(
                url=sonarr_cfg.sonarr_url,
                token=sonarr_cfg.sonarr_token,
                tvdb_id=tvdb_id,
                root_folder=sonarr_cfg.sonarr_root_folder,
                quality_profile_id=sonarr_cfg.sonarr_quality_profile,
                tags=sonarr_cfg.sonarr_tags,
                season_folder=sonarr_cfg.sonarr_season_folder if sonarr_cfg.sonarr_season_folder is not None else True,
            )
        except Exception as e:
            if isinstance(e, HTTPException): raise e
            raise HTTPException(status_code=500, detail=f"Sonarr error: {e}")

    req.status = RequestStatus.approved
    req.reviewed_by = current_user.id
    req.updated_at = func.now()
    await db.commit()
    return {"status": "approved"}


@router.post("/requests/{request_id}/reject")
async def reject_request(
    request_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    req_q = await db.execute(select(MediaRequest).where(MediaRequest.id == request_id))
    req = req_q.scalar_one_or_none()
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")

    req.status = RequestStatus.rejected
    req.reviewed_by = current_user.id
    req.updated_at = func.now()
    await db.commit()
    return {"status": "rejected"}
