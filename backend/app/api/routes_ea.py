"""EA bridge pairing + polling routes (free MT4/MT5 Expert Advisor bridge)."""
from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import AuditLog, EABridgeKey, User
from ..trading.gateways import MAGIC
from ..util import iso
from .deps import get_client_ip, get_current_user
from .schemas import EAPollRequest

router = APIRouter(prefix="/api/ea", tags=["ea-bridge"])


def _key_row(db: Session, user_id: int) -> EABridgeKey | None:
    return db.get(EABridgeKey, user_id)


@router.get("/info")
def ea_info(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    row = _key_row(db, user.id)
    snap = ctx.brokers.ea.snapshot(user.id)
    return {
        "has_key": row is not None,
        "key": row.api_key if row is not None else None,
        "created_at": iso(row.created_at) if row is not None else None,
        "server_url": str(request.base_url).rstrip("/"),
        "poll_path": "/api/ea/poll",
        "poll_hint_ms": 1000,
        "magic": MAGIC,
        "ea_version_expected": "1.0",
        "files": {"mt4": "/ea/IBotBridge.mq4", "mt5": "/ea/IBotBridge.mq5"},
        "connection": snap,
    }


@router.post("/key")
def ea_key_create(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    new_key = "ibt_" + secrets.token_urlsafe(24)
    row = _key_row(db, user.id)
    rotated = row is not None
    if row is None:
        row = EABridgeKey(user_id=user.id, api_key=new_key)
        db.add(row)
    else:
        row.api_key = new_key
    db.add(
        AuditLog(
            user_id=user.id,
            action="ea_key_created",
            detail="EA bridge key rotated; previous key and EA session invalidated" if rotated else "EA bridge key created",
            ip=get_client_ip(request),
        )
    )
    db.commit()
    ctx.brokers.ea.drop_user(user.id, "Bridge key was rotated; update InpBridgeKey in the EA")
    return {"ok": True, "key": new_key, "created_at": iso(row.created_at)}


@router.delete("/key")
def ea_key_delete(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    row = _key_row(db, user.id)
    if row is not None:
        db.delete(row)
    if row is not None:
        db.add(AuditLog(user_id=user.id, action="ea_key_revoked", detail="EA bridge key revoked; EA disconnected", ip=get_client_ip(request)))
        db.commit()
    ctx.brokers.ea.drop_user(user.id, "Bridge key was revoked")
    return {"ok": True}


@router.post("/poll")
def ea_poll(
    body: EAPollRequest,
    request: Request,
    x_bridge_key: str | None = Header(default=None, alias="X-Bridge-Key"),
    key: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    ctx = request.app.state.ctx
    api_key = (x_bridge_key or body.key or key or "").strip()
    if not api_key:
        raise HTTPException(status_code=401, detail="Missing EA bridge key")
    row = db.execute(select(EABridgeKey).where(EABridgeKey.api_key == api_key)).scalars().first()
    if row is None:
        raise HTTPException(status_code=401, detail="Invalid EA bridge key")
    resp = ctx.brokers.ea.handle_poll(row.user_id, body.model_dump())
    return resp
