"""ルーター間で共有するシングルトン（レートリミッターなど）。"""
from __future__ import annotations

import os

from fastapi import HTTPException

from app import security

rate_limiter = security.RateLimiter(
    window_sec=int(os.environ.get("RATE_WINDOW_SEC", "60")),
    per_ip=int(os.environ.get("RATE_PER_IP", "10")),
    global_limit=int(os.environ.get("RATE_GLOBAL", "60")),
)

FIREBASE_PROJECT_ID: str = os.environ.get("FIREBASE_PROJECT_ID", "").strip()


def require_auth(authorization: str | None, project_id: str = FIREBASE_PROJECT_ID) -> str:
    """Firebase トークンを検証し uid を返す。複数のルーターから使うため
    stripe_routes.py 専用だったものをここへ移した（household.py も使う）。

    project_id は呼び出し元のモジュール変数を渡す。各ルーターが自分の
    FIREBASE_PROJECT_ID を import している（テストが `app.routes.xxx.FIREBASE_PROJECT_ID`
    を直接 monkeypatch できるようにするため）ので、ここでデフォルト値を
    キャプチャせず呼び出し元から明示的に受け取る。
    """
    uid = security.verify_firebase_token(authorization, project_id)
    if not uid:
        raise HTTPException(401, "認証が必要です。")
    return uid
