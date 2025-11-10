import os
from fastapi import Depends, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials
import secrets


_basic = HTTPBasic(auto_error=False)


def require_docs_basic(credentials: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    user = os.getenv("DOCS_USER")
    pwd = os.getenv("DOCS_PASSWORD")
    if not user or not pwd:
        # Guard misconfigured; deny to be safe
        raise HTTPException(status_code=403, detail="Docs access disabled")
    if not credentials:
        raise HTTPException(status_code=401, detail="Authentication required")
    u_ok = secrets.compare_digest(credentials.username or "", user)
    p_ok = secrets.compare_digest(credentials.password or "", pwd)
    if not (u_ok and p_ok):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return None

