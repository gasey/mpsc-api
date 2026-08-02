import os
import time
import bcrypt
import jwt
from fastapi import Depends, Header, HTTPException

from db import get_conn, dict_cursor

JWT_SECRET = os.environ.get("MPSC_JWT_SECRET")
if not JWT_SECRET:
    raise RuntimeError("MPSC_JWT_SECRET is not set")
JWT_ALGO = "HS256"
TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days — personal/closed tool, long-lived session is fine


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def create_token(user: dict) -> str:
    now = int(time.time())
    payload = {
        "sub": str(user["id"]),
        "username": user["username"],
        "role": user["role"],
        "iat": now,
        "exp": now + TOKEN_TTL_SECONDS,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


def get_current_user(authorization: str = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization[len("Bearer "):]
    payload = decode_token(token)

    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT id, username, role, display_name FROM users WHERE id = %s", (int(payload["sub"]),))
        user = cur.fetchone()
        if not user:
            raise HTTPException(status_code=401, detail="User no longer exists")
        return dict(user)
    finally:
        conn.close()


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user
