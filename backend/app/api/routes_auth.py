"""Authentication routes."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..models import AuditLog, RevokedToken, User
from ..services.security import create_access_token, decode_access_token, hash_password, validate_password_strength, verify_password
from ..trading.engine import ensure_account, ensure_settings, user_settings_dict
from .deps import bearer_scheme, get_client_ip, get_current_user
from .schemas import LoginRequest, RegisterRequest

router = APIRouter(prefix="/api/auth", tags=["auth"])
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _auth_payload(user: User, us) -> dict:
    token, exp = create_access_token(user.id, user.email)
    return {"access_token": token, "token_type": "bearer", "expires_at": exp, "user": {"id": user.id, "email": user.email, "created_at": user.created_at.isoformat()}, "settings": user_settings_dict(us)}


@router.post("/register")
def register(body: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    err = validate_password_strength(body.password)
    if err:
        raise HTTPException(status_code=400, detail=err)
    exists = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if exists is not None:
        db.add(AuditLog(user_id=None, action="register_failed", detail=f"email already registered: {email}", ip=get_client_ip(request)))
        db.commit()
        raise HTTPException(status_code=409, detail="An account with this email already exists.")
    user = User(email=email, password_hash=hash_password(body.password))
    db.add(user)
    db.flush()
    us = ensure_settings(db, user)
    ensure_account(db, user.id)
    db.add(AuditLog(user_id=user.id, action="register", detail=f"account created ({email})", ip=get_client_ip(request)))
    db.commit()
    return _auth_payload(user, us)


@router.post("/login")
def login(body: LoginRequest, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None or not verify_password(body.password, user.password_hash or ""):
        db.add(AuditLog(user_id=user.id if user else None, action="login_failed", detail=f"invalid credentials for {email}", ip=get_client_ip(request)))
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account is disabled.")
    us = ensure_settings(db, user)
    ensure_account(db, user.id)
    db.add(AuditLog(user_id=user.id, action="login", detail="login successful", ip=get_client_ip(request)))
    db.commit()
    return _auth_payload(user, us)


@router.get("/me")
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    us = ensure_settings(db, user)
    ensure_account(db, user.id)
    return {"user": {"id": user.id, "email": user.email, "created_at": user.created_at.isoformat()}, "settings": user_settings_dict(us)}


@router.post("/logout")
def logout(
    request: Request,
    user: User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
):
    if credentials is not None:
        try:
            payload = decode_access_token(credentials.credentials)
            jti = payload.get("jti")
            exp = int(payload.get("exp", 0))
            if jti:
                db.merge(RevokedToken(jti=str(jti), expires_at=exp))
        except Exception:
            pass
    db.add(AuditLog(user_id=user.id, action="logout", detail="signed out and revoked access token", ip=get_client_ip(request)))
    db.commit()
    return {"ok": True}
