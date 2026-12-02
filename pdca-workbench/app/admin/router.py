# -*- coding: utf-8 -*-
"""管理员 API：用户管理、门店管理、月度目标、审计日志、系统操作。"""
from __future__ import annotations

import re
import asyncio
import secrets
import traceback
import httpx
from urllib.parse import urlsplit
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.audit import log_action
from app.auth.deps import require_role
from app.auth.models import ROLE_LEVELS, User
from app.auth.security import decode_token, request_access_token
from app.auth.vps_password import MAX_VPS_USER_ID
from app.config import get_settings
from app.database import check_db_connection, get_db_mode, get_session
from app.legacy import bridge
from app.models.audit_log import AuditLog
from app.models.dealer_store import DealerStore
from app.models.monthly_target import MonthlyTarget
from app.models.sync import run_full_sync, sync_dealer_sales_from_vps
from app.scheduler.jobs import backup_database, daily_sync_job
from app.validation import require_iso_date, require_iso_month
from app.runtime_health import runtime_status
from app.vertu.client import vertu_health

router = APIRouter(prefix="/api/admin", tags=["admin"])


async def _upstream_probe(url: str, path: str) -> dict:
    if not url:
        return {"ok": False, "state": "not_configured"}
    try:
        async with httpx.AsyncClient(timeout=4.0, follow_redirects=False) as client:
            response = await client.get(f"{url.rstrip('/')}{path}")
        login_redirect = (
            path == "/orders" and response.status_code in (301, 302, 303)
            and urlsplit(response.headers.get("location", "")).path == "/login"
            and not urlsplit(response.headers.get("location", "")).netloc
        )
        return {"ok": response.status_code == 200 or login_redirect,
                "http_status": response.status_code,
                "state": "login_required" if login_redirect else "reachable" if response.status_code == 200 else "failed"}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": type(exc).__name__}


async def _public_knowledge_scope_probe(token: str | None) -> dict:
    """Check the actual Caddy route, not only the internal knowledge service."""
    if not token:
        return {"ok": False, "state": "no_user_token"}
    try:
        async with httpx.AsyncClient(timeout=4.0, follow_redirects=False) as client:
            response = await client.get(
                "https://pdca-workbench-teams.vertu.cn/api/knowledge/scope",
                headers={"Authorization": f"Bearer {token}"},
            )
        payload = response.json() if response.status_code == 200 else {}
        enabled = payload.get("enabled") is True if isinstance(payload, dict) else False
        return {"ok": response.status_code == 200 and enabled,
                "http_status": response.status_code, "enabled": enabled}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "error": type(exc).__name__}


# ── 部署自检 ───────────────────────────────────────────────────────────────────

@router.get("/diagnostics")
async def diagnostics(request: Request, _user: Annotated[User, Depends(require_role("admin"))] = None):
    """一次性自检：MVP 模块目录 / 数据库连通性 / 关键配置，方便远程排障无需登服务器。"""
    settings = get_settings()

    module_dirs = {
        "home_dashboard": settings.home_dashboard_dir,
        "walkin_cockpit": settings.walkin_cockpit_dir,
        "meeting_center": settings.meeting_center_dir,
        "logistics_center": settings.logistics_center_dir,
        "onboarding_center": settings.onboarding_center_dir,
        "signalseller_center": settings.signalseller_center_dir,
    }
    modules = {
        name: {
            "path": str(path),
            "dir_exists": path.is_dir(),
            "index_html_exists": (path / "index.html").is_file(),
        }
        for name, path in module_dirs.items()
    }

    scripts_candidates = {
        "mvp_scripts_dir": settings.scripts_dir,
        "repo_scripts_dir": settings.repo_root / "scripts",
    }
    legacy_scripts = {
        name: {
            "path": str(path),
            "dir_exists": path.is_dir(),
            "pdca_workbench_py_exists": (path / "pdca_workbench.py").is_file(),
        }
        for name, path in scripts_candidates.items()
    }

    # 直接探测遗留 pdca_workbench.py 能否加载（不走 bridge.today_text() 的兜底逻辑），
    # 捕获真实异常堆栈——这是 /walkin-cockpit、/logistics-center 等模块报错的根因来源。
    legacy_bridge_probe: dict = {"ok": False, "error": None, "traceback": None}
    try:
        wb_module = bridge.wb()
        legacy_bridge_probe = {"ok": True, "today_text": wb_module.today_text()}
    except Exception as exc:  # noqa: BLE001
        legacy_bridge_probe = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(limit=6),
        }

    knowledge_probe, logistics_probe, public_scope_probe, runtime, cli_probe = await asyncio.gather(
        _upstream_probe(settings.knowledge_hub_url if settings.knowledge_hub_enabled else "", "/health"),
        _upstream_probe(settings.logistics_admin_upstream, "/orders"),
        _public_knowledge_scope_probe(request_access_token(request)),
        asyncio.to_thread(runtime_status),
        vertu_health(),
    )

    return {
        "mvp_root": str(settings.mvp_root),
        "mvp_root_exists": settings.mvp_root.is_dir(),
        "repo_root": str(settings.repo_root),
        "repo_root_exists": settings.repo_root.is_dir(),
        "modules": modules,
        "legacy_scripts": legacy_scripts,
        "legacy_bridge_probe": legacy_bridge_probe,
        "knowledge_hub_probe": knowledge_probe,
        "knowledge_public_scope_probe": public_scope_probe,
        "logistics_admin_probe": logistics_probe,
        "runtime": runtime,
        "vertu_cli_probe": cli_probe,
        "database": {
            "mode": get_db_mode(),
            "connected": check_db_connection(),
            "pg_host": settings.pg_host,
            "pg_database": settings.pg_database,
        },
        "auth_mode": settings.auth_mode,
        "cors_origins": settings.cors_origins,
        "secure_cookies": settings.secure_cookies,
        "trust_proxy_headers": settings.trust_proxy_headers,
        "vps_login_url": settings.vps_login_url,
    }


# ── 系统操作 ───────────────────────────────────────────────────────────────────

@router.post("/sync")
async def trigger_sync(
    date: str | None = None,
    _user: Annotated[User, Depends(require_role("manager"))] = None,
):
    return await asyncio.to_thread(
        run_full_sync, require_iso_date(date or bridge.today_text())
    )


@router.post("/sync-vps-sellout")
async def trigger_vps_sellout_sync(
    date: str | None = None,
    _user: Annotated[User, Depends(require_role("manager"))] = None,
):
    """手动触发 VPS 经销商进货（Sell-in）+ 激活率同步。

    端点名 sync-vps-sellout 为历史遗留，实际写入的是 dealer_sales.sell_in_wan。
    """
    date_text = require_iso_date(date or bridge.today_text())
    try:
        count = await asyncio.to_thread(sync_dealer_sales_from_vps, date_text)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="销售同步失败，原快照已保留；请检查上游数据与服务日志") from exc
    return {"ok": True, "date": date_text, "synced": count}


@router.post("/backup")
async def trigger_backup(_user: Annotated[User, Depends(require_role("admin"))] = None):
    path = backup_database()
    return {"ok": bool(path), "path": path}


@router.post("/run-daily-job")
async def run_daily(_user: Annotated[User, Depends(require_role("admin"))] = None):
    await asyncio.to_thread(daily_sync_job)
    return {"ok": True}


# ── 用户管理 ───────────────────────────────────────────────────────────────────

class UserCreateBody(BaseModel):
    username: str
    password: str
    role: str = "sales"
    display_name: str = ""
    sales_name: str = ""
    dealer_id: str = ""       # dealer角色专用：绑定的门店store_id
    owner_key: str = ""
    team_key: str = ""
    data_scope: str = ""
    knowledge_read_all: bool = False


class UserUpdateBody(BaseModel):
    display_name: str | None = None
    sales_name: str | None = None
    role: str | None = None
    is_active: bool | None = None
    dealer_id: str | None = None  # dealer角色绑定门店
    owner_key: str | None = None
    team_key: str | None = None
    data_scope: str | None = None
    knowledge_read_all: bool | None = None
    vps_user_id: int | None = Field(default=None, strict=True, ge=1, le=MAX_VPS_USER_ID)


class ResetPasswordBody(BaseModel):
    new_password: str


class VpsUserCreateBody(BaseModel):
    vps_user_id: int = Field(strict=True, ge=1, le=MAX_VPS_USER_ID)
    display_name: str = Field(min_length=1, max_length=100)


_ROLE_SCOPE_DEFAULTS = {"viewer": "none", "dealer": "self", "sales": "self", "manager": "team", "admin": "all"}


def _validate_identity_binding(session: Session, role: str, dealer_id: str, owner_key: str, team_key: str) -> None:
    if role == "dealer":
        store = session.exec(select(DealerStore).where(DealerStore.store_id == dealer_id.strip())).first()
        if not store or not store.is_active:
            raise HTTPException(status_code=422, detail="经销商账号必须绑定一个有效门店")
    if role == "sales" and not owner_key.strip():
        raise HTTPException(status_code=422, detail="销售账号必须配置负责人标识 owner_key")
    if role == "manager" and not team_key.strip():
        raise HTTPException(status_code=422, detail="主管账号必须配置团队标识 team_key")


def _ensure_unique_scope_mapping(
    session: Session,
    *,
    owner_key: str = "",
    sales_name: str = "",
    exclude_username: str = "",
) -> None:
    owner_norm = owner_key.strip().casefold()
    sales_norm = sales_name.strip().casefold()
    if not owner_norm and not sales_norm:
        return
    for row in session.exec(select(User).where(User.is_active == True)).all():  # noqa: E712
        if row.username == exclude_username:
            continue
        if owner_norm and (getattr(row, "owner_key", "") or "").strip().casefold() == owner_norm:
            raise HTTPException(status_code=409, detail="负责人标识已绑定其他账号")
        if sales_norm and (getattr(row, "sales_name", "") or "").strip().casefold() == sales_norm:
            raise HTTPException(status_code=409, detail="销售数据名称已绑定其他账号")


@router.get("/users")
async def list_users(
    _user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
):
    users = session.exec(select(User).order_by(User.id)).all()
    return [
        {
            "id": u.id,
            "username": u.username,
            "vps_user_id": u.vps_user_id,
            "role": u.role,
            "display_name": u.display_name,
            "sales_name": u.sales_name,
            "dealer_id": getattr(u, "dealer_id", "") or "",
            "owner_key": getattr(u, "owner_key", "") or "",
            "team_key": getattr(u, "team_key", "") or "",
            "data_scope": getattr(u, "data_scope", "") or "",
            "knowledge_read_all": bool(getattr(u, "knowledge_read_all", False)),
            "is_active": u.is_active,
            "must_change_password": getattr(u, "must_change_password", False),
            "created_at": u.created_at.isoformat() if u.created_at else None,
        }
        for u in users
    ]


@router.get("/users/{username}/effective-permissions")
async def effective_permissions(
    username: str,
    _user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
):
    """Return the authoritative row-level scope used by business APIs."""
    from app.auth.scope import resolve_data_scope

    target = session.exec(select(User).where(User.username == username)).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    scope = resolve_data_scope(target, session)
    warnings: list[str] = []
    if not target.is_active:
        warnings.append("账号已停用，当前无法登录")
    if getattr(target, "must_change_password", False):
        warnings.append("账号必须先修改密码，业务访问暂时锁定")
    if target.role == "sales" and not (target.owner_key or "").strip():
        warnings.append("销售账号未绑定负责人")
    if target.role == "sales" and not (target.sales_name or "").strip():
        warnings.append("销售账号未配置物流来源名称，物流仅可查看")
    if target.role == "manager" and not (target.team_key or "").strip():
        warnings.append("主管账号未绑定团队")
    if target.role == "dealer" and not (target.dealer_id or "").strip():
        warnings.append("经销商账号未绑定门店")
    if scope.mode in {"self", "team"} and not scope.store_ids:
        warnings.append("当前配置未匹配到任何有效门店")

    access = "all" if scope.unrestricted else "none" if scope.mode == "none" else "scoped"
    modules = {
        "workbench": access,
        "customers": access,
        "logistics": access,
        "meetings": access,
        "tasks": access,
        "walkin": access,
        "admin": "all" if target.role == "admin" else "none",
    }
    if target.role == "dealer":
        modules.update({key: "none" for key in ("workbench", "customers", "logistics", "meetings", "tasks")})
    if target.role == "sales" and not (target.sales_name or "").strip():
        modules["logistics"] = "read-only"
    if not target.is_active or getattr(target, "must_change_password", False):
        modules = {key: "none" for key in modules}
    return {
        "username": target.username,
        "role": target.role,
        "is_active": target.is_active,
        "scope": {
            "mode": scope.mode,
            "team_key": scope.team_key,
            "store_ids": list(scope.store_ids),
            "dealer_names": list(scope.dealer_names),
            "owner_keys": list(scope.owner_keys),
        },
        "modules": modules,
        "warnings": warnings,
    }


@router.post("/users/vps", status_code=201)
async def provision_vps_user(
    body: VpsUserCreateBody,
    request: Request,
    current_user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
):
    token = request_access_token(request)
    if (
        current_user.vps_user_id not in {12564, 13365}
        or not token
        or (decode_token(token) or {}).get("auth_provider") != "vps"
    ):
        raise HTTPException(status_code=403, detail="请使用有开户权限的管理员 VPS 账号登录")

    display_name = body.display_name.strip()
    if not display_name:
        raise HTTPException(status_code=422, detail="请输入 VPS 员工姓名")
    if session.exec(select(User.id).where(User.vps_user_id == body.vps_user_id)).first() is not None:
        raise HTTPException(status_code=409, detail="此 VPS 用户已有业务账号，请编辑现有账号")

    from app.auth.security import hash_password

    username = f"vps-directory-{body.vps_user_id}"
    user = User(
        username=username,
        display_name=display_name,
        vps_user_id=body.vps_user_id,
        hashed_password=hash_password(secrets.token_urlsafe(32)),
        role="viewer",
        data_scope="none",
        is_active=True,
        must_change_password=False,
    )
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="VPS 用户或业务账号已存在，请刷新后核对") from None
    log_action(current_user.username, "provision_vps_user", resource=username)
    return {"ok": True, "username": username}


@router.post("/users", status_code=201)
async def create_user(
    body: UserCreateBody,
    current_user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
):
    from app.auth.security import hash_password as hp

    if body.role not in ROLE_LEVELS:
        raise HTTPException(status_code=400, detail=f"无效角色，可选：{list(ROLE_LEVELS)}")
    if body.data_scope and body.data_scope not in {"none", "self", "team", "all"}:
        raise HTTPException(status_code=400, detail="无效数据范围")
    if body.data_scope == "all" and body.role != "admin":
        raise HTTPException(status_code=400, detail="仅管理员可使用全局数据范围")
    effective_scope = body.data_scope.strip() or _ROLE_SCOPE_DEFAULTS[body.role]
    if body.knowledge_read_all and (body.role != "viewer" or effective_scope != "none"):
        raise HTTPException(status_code=400, detail="全库资料只读仅可授予无业务数据范围的 viewer")
    if len(body.password) < 12:
        raise HTTPException(status_code=400, detail="密码至少 12 位")
    if session.exec(select(User).where(User.username == body.username)).first():
        raise HTTPException(status_code=409, detail="用户名已存在")
    _validate_identity_binding(session, body.role, body.dealer_id, body.owner_key, body.team_key)
    _ensure_unique_scope_mapping(
        session,
        owner_key=body.owner_key,
        sales_name=body.sales_name,
    )
    new_user = User(
        username=body.username.strip(),
        hashed_password=hp(body.password),
        role=body.role,
        display_name=body.display_name.strip(),
        sales_name=body.sales_name.strip(),
        dealer_id=body.dealer_id.strip(),
        owner_key=body.owner_key.strip(),
        team_key=body.team_key.strip(),
        data_scope=body.data_scope.strip() or _ROLE_SCOPE_DEFAULTS[body.role],
        knowledge_read_all=body.knowledge_read_all,
        must_change_password=True,
        pwd_version=0,
    )
    session.add(new_user)
    session.commit()
    session.refresh(new_user)
    if new_user.role == "sales":
        from app.auth.scope import sync_user_dealer_assignments
        sync_user_dealer_assignments(new_user, session)
        session.commit()
    log_action(current_user.username, "create_user", resource=body.username)
    return {"ok": True, "id": new_user.id, "username": new_user.username}


@router.patch("/users/{username}")
async def update_user(
    username: str,
    body: UserUpdateBody,
    current_user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
):
    query = select(User).where(User.username == username)
    if "vps_user_id" in body.model_fields_set:
        # Serialize changes to the same binding and its session version on PostgreSQL.
        query = query.with_for_update().execution_options(populate_existing=True)
    target = session.exec(query).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    if target.username == current_user.username:
        if body.is_active is False:
            raise HTTPException(status_code=400, detail="不能停用当前登录账号")
        if body.role is not None and body.role != "admin":
            raise HTTPException(status_code=400, detail="不能降低当前登录管理员的角色")
        if body.data_scope is not None and body.data_scope.strip() not in {"", "all"}:
            raise HTTPException(status_code=400, detail="不能降低当前登录管理员的数据范围")
    next_role = body.role if body.role is not None else target.role
    next_dealer_id = body.dealer_id if body.dealer_id is not None else target.dealer_id
    next_owner_key = body.owner_key if body.owner_key is not None else getattr(target, "owner_key", "")
    next_team_key = body.team_key if body.team_key is not None else getattr(target, "team_key", "")
    next_is_active = body.is_active if body.is_active is not None else target.is_active
    if next_role not in ROLE_LEVELS:
        raise HTTPException(status_code=400, detail="无效角色")
    next_scope = (
        body.data_scope.strip() if body.data_scope is not None else target.data_scope
    ) or _ROLE_SCOPE_DEFAULTS[next_role]
    next_knowledge_read_all = (
        body.knowledge_read_all
        if body.knowledge_read_all is not None
        else bool(getattr(target, "knowledge_read_all", False))
    )
    if next_knowledge_read_all and (next_role != "viewer" or next_scope != "none"):
        raise HTTPException(status_code=400, detail="全库资料只读仅可授予无业务数据范围的 viewer")
    # Deactivation is a containment action and must still work when the old
    # store/team binding has already been disabled.
    if next_is_active:
        _validate_identity_binding(session, next_role, next_dealer_id, next_owner_key, next_team_key)
    _ensure_unique_scope_mapping(
        session,
        owner_key=body.owner_key if body.owner_key is not None else getattr(target, "owner_key", ""),
        sales_name=body.sales_name if body.sales_name is not None else target.sales_name,
        exclude_username=target.username,
    )
    if body.role is not None:
        if body.role not in ROLE_LEVELS:
            raise HTTPException(status_code=400, detail=f"无效角色")
        target.role = body.role
        if body.data_scope is None:
            target.data_scope = _ROLE_SCOPE_DEFAULTS[body.role]
    if body.display_name is not None:
        target.display_name = body.display_name.strip()
    if body.sales_name is not None:
        target.sales_name = body.sales_name.strip()
    if body.is_active is not None:
        if target.is_active and not body.is_active:
            target.pwd_version = (target.pwd_version or 0) + 1
        target.is_active = body.is_active
    if body.dealer_id is not None:
        target.dealer_id = body.dealer_id.strip()
    if body.owner_key is not None:
        target.owner_key = body.owner_key.strip()
    if body.team_key is not None:
        target.team_key = body.team_key.strip()
    if body.data_scope is not None:
        value = body.data_scope.strip()
        if value and value not in {"none", "self", "team", "all"}:
            raise HTTPException(status_code=400, detail="无效数据范围")
        if value == "all" and target.role != "admin":
            raise HTTPException(status_code=400, detail="仅管理员可使用全局数据范围")
        target.data_scope = value
    if body.knowledge_read_all is not None:
        target.knowledge_read_all = body.knowledge_read_all
    binding_changed = "vps_user_id" in body.model_fields_set and target.vps_user_id != body.vps_user_id
    if binding_changed:
        if body.vps_user_id is not None and session.exec(
            select(User.id).where(User.vps_user_id == body.vps_user_id, User.id != target.id)
        ).first() is not None:
            raise HTTPException(status_code=409, detail="此 VPS 用户 ID 已绑定其他账号")
        target.vps_user_id = body.vps_user_id
        target.pwd_version = (target.pwd_version or 0) + 1
    session.add(target)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        if binding_changed and body.vps_user_id is not None and session.exec(
            select(User.id).where(User.vps_user_id == body.vps_user_id, User.id != target.id)
        ).first() is not None:
            raise HTTPException(status_code=409, detail="此 VPS 用户 ID 已绑定其他账号") from None
        raise
    if target.role == "sales":
        from app.auth.scope import sync_user_dealer_assignments
        sync_user_dealer_assignments(target, session)
        session.commit()
    log_action(current_user.username, "update_user", resource=username, detail=body.model_dump(exclude_unset=True))
    return {"ok": True}


@router.post("/users/{username}/reset-password")
async def reset_password(
    username: str,
    body: ResetPasswordBody,
    current_user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
):
    from app.auth.security import hash_password as hp

    if len(body.new_password) < 12:
        raise HTTPException(status_code=400, detail="密码至少 12 位")
    target = session.exec(select(User).where(User.username == username)).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    target.hashed_password = hp(body.new_password)
    target.pwd_version = (getattr(target, "pwd_version", 0) or 0) + 1
    target.must_change_password = True
    session.add(target)
    session.commit()
    log_action(current_user.username, "reset_password", resource=username)
    return {"ok": True, "message": f"用户 {username} 密码已重置，下次登录须改密"}


@router.post("/users/{username}/require-password-change")
async def require_password_change(
    username: str,
    current_user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
):
    """将已知或疑似泄露的账号标记为下次登录强制改密。"""
    target = session.exec(select(User).where(User.username == username)).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    target.must_change_password = True
    target.pwd_version = (getattr(target, "pwd_version", 0) or 0) + 1
    session.add(target)
    session.commit()
    log_action(current_user.username, "require_password_change", resource=username)
    return {"ok": True, "message": f"用户 {username} 下次登录必须修改密码"}


@router.delete("/users/{username}")
async def deactivate_user(
    username: str,
    current_user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
):
    if username == current_user.username:
        raise HTTPException(status_code=400, detail="不能停用当前登录账号")
    target = session.exec(select(User).where(User.username == username)).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    if target.is_active:
        target.pwd_version = (target.pwd_version or 0) + 1
    target.is_active = False
    session.add(target)
    session.commit()
    log_action(current_user.username, "deactivate_user", resource=username)
    return {"ok": True}


# ── 门店管理 ───────────────────────────────────────────────────────────────────

class StoreCreateBody(BaseModel):
    store_id: str
    name: str
    region: str = ""
    country: str = ""
    dealer_level: str = "L1"
    sales_owner: str = ""
    team_key: str = "overseas"
    knowledge_dealer_id: str = ""


class StoreUpdateBody(BaseModel):
    name: str | None = None
    region: str | None = None
    country: str | None = None
    dealer_level: str | None = None
    sales_owner: str | None = None
    team_key: str | None = None
    knowledge_dealer_id: str | None = None
    is_active: bool | None = None
    sort_order: int | None = None


STORE_REGIONS = {"中东", "欧洲", "南亚", "东南亚", "中亚", "其他"}


def _knowledge_dealer_id(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="资料库经销商 ID 必须是 UUID") from exc


@router.get("/stores")
async def list_stores(
    user: Annotated[User, Depends(require_role("manager"))],
    session: Annotated[Session, Depends(get_session)],
    include_inactive: bool = Query(False),
):
    """列出所有门店（manager 及以上，含 sales_owner 等完整字段）。"""
    stmt = select(DealerStore).order_by(DealerStore.region, DealerStore.sort_order, DealerStore.store_id)
    from app.auth.scope import visible_store_ids
    allowed = visible_store_ids(user, session)
    if allowed is not None:
        if not allowed:
            return []
        stmt = stmt.where(DealerStore.store_id.in_(allowed))
    if not include_inactive:
        stmt = stmt.where(DealerStore.is_active == True)
    stores = session.exec(stmt).all()
    return [
        {
            "store_id": s.store_id,
            "name": s.name,
            "region": s.region,
            "country": s.country,
            "dealer_level": getattr(s, "dealer_level", "L1") or "L1",
            "sales_owner": getattr(s, "sales_owner", "") or "",
            "team_key": getattr(s, "team_key", "") or "",
            "knowledge_dealer_id": getattr(s, "knowledge_dealer_id", "") or "",
            "is_active": s.is_active,
            "sort_order": s.sort_order,
        }
        for s in stores
    ]


@router.post("/stores", status_code=201)
async def create_store(
    body: StoreCreateBody,
    current_user: Annotated[User, Depends(require_role("manager"))],
    session: Annotated[Session, Depends(get_session)],
):
    if body.knowledge_dealer_id.strip() and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可配置资料库经销商映射")
    if not body.store_id.strip():
        raise HTTPException(status_code=422, detail="store_id 不能为空")
    if session.exec(select(DealerStore).where(DealerStore.store_id == body.store_id)).first():
        raise HTTPException(status_code=409, detail="门店 ID 已存在")
    if body.region.strip() not in STORE_REGIONS:
        raise HTTPException(status_code=422, detail=f"大区必须为：{sorted(STORE_REGIONS)}")
    from app.auth.scope import effective_team_key, resolve_data_scope
    scope = resolve_data_scope(current_user, session)
    requested_team = body.team_key.strip() or "overseas"
    if not scope.unrestricted and requested_team != effective_team_key(current_user):
        raise HTTPException(status_code=403, detail="只能在当前团队内创建门店")
    session.add(DealerStore(
        store_id=body.store_id.strip(),
        name=body.name.strip(),
        region=body.region.strip(),
        country=body.country.strip(),
        dealer_level=body.dealer_level.strip() or "L1",
        sales_owner=body.sales_owner.strip(),
        team_key=requested_team,
        knowledge_dealer_id=_knowledge_dealer_id(body.knowledge_dealer_id),
    ))
    session.commit()
    from app.auth.scope import rebuild_all_dealer_assignments
    rebuild_all_dealer_assignments(session)
    log_action(current_user.username, "create_store", resource=body.store_id)
    return {"ok": True}


@router.patch("/stores/{store_id}")
async def update_store(
    store_id: str,
    body: StoreUpdateBody,
    current_user: Annotated[User, Depends(require_role("manager"))],
    session: Annotated[Session, Depends(get_session)],
):
    if body.knowledge_dealer_id is not None and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可配置资料库经销商映射")
    store = session.exec(select(DealerStore).where(DealerStore.store_id == store_id)).first()
    if not store:
        raise HTTPException(status_code=404, detail="门店不存在")
    from app.auth.scope import effective_team_key, resolve_data_scope, visible_store_ids
    allowed = visible_store_ids(current_user, session)
    if allowed is not None and store_id not in allowed:
        raise HTTPException(status_code=403, detail="该门店不在当前团队权限范围内")
    if body.name is not None:
        store.name = body.name.strip()
    if body.region is not None:
        if body.region.strip() not in STORE_REGIONS:
            raise HTTPException(status_code=422, detail=f"大区必须为：{sorted(STORE_REGIONS)}")
        store.region = body.region.strip()
    if body.country is not None:
        store.country = body.country.strip()
    if body.dealer_level is not None:
        store.dealer_level = body.dealer_level.strip()
    if body.sales_owner is not None:
        store.sales_owner = body.sales_owner.strip()
    if body.team_key is not None:
        requested_team = body.team_key.strip()
        if not requested_team:
            raise HTTPException(status_code=422, detail="团队标识不能为空")
        if not resolve_data_scope(current_user, session).unrestricted and requested_team != effective_team_key(current_user):
            raise HTTPException(status_code=403, detail="只能在当前团队内更新门店")
        store.team_key = requested_team
    if body.knowledge_dealer_id is not None:
        store.knowledge_dealer_id = _knowledge_dealer_id(body.knowledge_dealer_id)
    if body.is_active is not None:
        store.is_active = body.is_active
    if body.sort_order is not None:
        store.sort_order = body.sort_order
    session.add(store)
    session.commit()
    from app.auth.scope import rebuild_all_dealer_assignments
    rebuild_all_dealer_assignments(session)
    log_action(current_user.username, "update_store", resource=store_id,
               detail=body.model_dump(exclude_none=True))
    return {"ok": True}


# ── 月度目标 ───────────────────────────────────────────────────────────────────

class TargetUpsertBody(BaseModel):
    month: str                       # YYYY-MM
    dealer_id: str = ""              # 空 = 全局
    sell_out_target_yuan: float = Field(0.0, ge=0, allow_inf_nan=False)
    visit_target: int = Field(0, ge=0)
    deal_target: int = Field(0, ge=0)
    add_rate_target: float = Field(0.35, ge=0, le=1, allow_inf_nan=False)


@router.get("/targets")
async def list_targets(
    user: Annotated[User, Depends(require_role("viewer"))],
    session: Annotated[Session, Depends(get_session)],
    month: str = Query(""),
):
    stmt = select(MonthlyTarget)
    from app.auth.scope import visible_store_ids
    allowed = visible_store_ids(user, session)
    if allowed is not None:
        if not allowed:
            return []
        stmt = stmt.where(MonthlyTarget.dealer_id.in_(allowed))
    if month:
        require_iso_month(month)
        stmt = stmt.where(MonthlyTarget.month == month)
    rows = session.exec(stmt.order_by(MonthlyTarget.month.desc())).all()
    return [
        {
            "id": r.id,
            "month": r.month,
            "dealer_id": r.dealer_id,
            "sell_out_target_yuan": r.sell_out_target_yuan,
            "sell_out_target_wan": round(r.sell_out_target_yuan / 10000, 2),
            "visit_target": r.visit_target,
            "deal_target": r.deal_target,
            "add_rate_target": r.add_rate_target,
            "created_by": r.created_by,
        }
        for r in rows
    ]


@router.put("/targets")
async def upsert_target(
    body: TargetUpsertBody,
    current_user: Annotated[User, Depends(require_role("manager"))],
    session: Annotated[Session, Depends(get_session)],
):
    require_iso_month(body.month)
    from app.auth.scope import visible_store_ids
    allowed = visible_store_ids(current_user, session)
    if allowed is not None and (not body.dealer_id or body.dealer_id not in allowed):
        raise HTTPException(status_code=403, detail="只能设置当前团队门店的目标，不能设置全局目标")
    existing = session.exec(
        select(MonthlyTarget).where(
            MonthlyTarget.month == body.month,
            MonthlyTarget.dealer_id == body.dealer_id,
        )
    ).first()
    if existing:
        existing.sell_out_target_yuan = body.sell_out_target_yuan
        existing.visit_target = body.visit_target
        existing.deal_target = body.deal_target
        existing.add_rate_target = body.add_rate_target
        existing.updated_at = datetime.utcnow()
        existing.created_by = current_user.username
        session.add(existing)
    else:
        session.add(MonthlyTarget(
            month=body.month,
            dealer_id=body.dealer_id,
            sell_out_target_yuan=body.sell_out_target_yuan,
            visit_target=body.visit_target,
            deal_target=body.deal_target,
            add_rate_target=body.add_rate_target,
            created_by=current_user.username,
        ))
    session.commit()
    log_action(current_user.username, "upsert_target",
               resource=f"{body.month}:{body.dealer_id or 'global'}",
               detail={"sell_out_wan": round(body.sell_out_target_yuan / 10000, 2)})
    return {"ok": True}


# ── 审计日志 ───────────────────────────────────────────────────────────────────

@router.get("/audit-logs")
async def list_audit_logs(
    _user: Annotated[User, Depends(require_role("admin"))],
    session: Annotated[Session, Depends(get_session)],
    limit: int = Query(200, le=1000),
    username: str = Query(""),
    action: str = Query(""),
):
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
    if username:
        stmt = stmt.where(AuditLog.username == username)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    rows = session.exec(stmt).all()
    return [
        {
            "id": r.id,
            "username": r.username,
            "action": r.action,
            "resource": r.resource,
            "detail": r.detail,
            "ip": r.ip,
            "created_at": r.created_at.isoformat() if r.created_at else "",
        }
        for r in rows
    ]
