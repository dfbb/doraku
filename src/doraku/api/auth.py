from __future__ import annotations

import os
import secrets
from pathlib import Path

from fastapi import HTTPException, Request, status


def generate_session_token(state_dir: Path) -> str:
    state_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    token_path = state_dir / "session.token"
    token_path.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    return token


def extract_bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    q_token = request.query_params.get("token")
    if q_token:
        return q_token.strip()
    return None


def require_auth(request: Request) -> str:
    expected: str = getattr(request.app.state, "session_token", "")
    provided = extract_bearer_token(request)
    if not expected or not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return provided
