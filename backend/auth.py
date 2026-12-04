import os
import time
import json
import logging
import urllib.request
import urllib.error
from typing import Optional, Dict, Tuple
from fastapi import Header, HTTPException, status
from dotenv import load_dotenv
from backend.models import UserProfile
from backend.database import data_store, ELENA_USER_ID

load_dotenv(override=True)

logger = logging.getLogger("macroly.auth")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "").strip()

# Demo authentication backdoor guard: Disabled by default, strictly forbidden in production
ENABLE_DEMO_AUTH = (
    os.getenv("ENABLE_DEMO_AUTH", "false").lower() == "true"
    and os.getenv("ENVIRONMENT", "").lower() != "production"
    and os.getenv("RENDER", "").lower() != "true"
)

# In-memory token validation cache: token -> (UserProfile, expiry_timestamp)
_TOKEN_CACHE: Dict[str, Tuple[UserProfile, float]] = {}
CACHE_TTL_SECONDS = 60
MAX_CACHE_ENTRIES = 500

def _prune_token_cache(now: float) -> None:
    """Evicts expired tokens and bounds cache size to prevent memory exhaustion (DoS mitigation)."""
    if len(_TOKEN_CACHE) >= MAX_CACHE_ENTRIES:
        expired = [t for t, (_, exp) in _TOKEN_CACHE.items() if exp <= now]
        for t in expired:
            _TOKEN_CACHE.pop(t, None)
        if len(_TOKEN_CACHE) >= MAX_CACHE_ENTRIES:
            sorted_by_expiry = sorted(_TOKEN_CACHE.items(), key=lambda item: item[1][1])
            excess = (len(_TOKEN_CACHE) - MAX_CACHE_ENTRIES) + 50
            for t, _ in sorted_by_expiry[:excess]:
                _TOKEN_CACHE.pop(t, None)


def evict_user_tokens(user_id: str) -> None:
    """Remove all cached verification entries belonging to the given user_id."""
    tokens_to_remove = [t for t, (profile, _) in _TOKEN_CACHE.items() if profile.id == user_id]
    for t in tokens_to_remove:
        _TOKEN_CACHE.pop(t, None)

def verify_supabase_token(token: str) -> UserProfile:
    """Verifies a Supabase Auth JWT token using the Supabase Auth API."""
    now = time.time()
    if token in _TOKEN_CACHE:
        cached_user, expiry = _TOKEN_CACHE[token]
        if now < expiry:
            return cached_user
        else:
            del _TOKEN_CACHE[token]

    _prune_token_cache(now)

    # Special demo token: only allowed if explicitly enabled in non-production environments
    if token == "elena-demo-token":
        if not ENABLE_DEMO_AUTH:
            logger.warning("Rejected demo token attempt: ENABLE_DEMO_AUTH is disabled")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Demo authentication token is disabled"
            )
        elena_user = data_store.get_user(ELENA_USER_ID)
        if not elena_user:
            elena_user = data_store.get_or_create_user(ELENA_USER_ID, "elena@macroly.test", "Elena")
        _TOKEN_CACHE[token] = (elena_user, now + CACHE_TTL_SECONDS)
        return elena_user

    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        logger.error("SUPABASE_URL or SUPABASE_ANON_KEY is not configured")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Supabase Auth is not configured on the server"
        )

    verify_url = f"{SUPABASE_URL}/auth/v1/user"
    req = urllib.request.Request(
        verify_url,
        headers={
            "Authorization": f"Bearer {token}",
            "apikey": SUPABASE_ANON_KEY
        }
    )

    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            if response.status != 200:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired session token"
                )
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as e:
        logger.warning("Supabase Auth token verification failed with HTTP %s", e.code)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session token"
        )
    except Exception as e:
        logger.error("Error communicating with Supabase Auth: %s", e)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication verification failed"
        )

    user_id = payload.get("id")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user payload from authentication provider"
        )

    email = payload.get("email", "")
    metadata = payload.get("user_metadata") or {}
    display_name = metadata.get("name") or metadata.get("full_name")
    avatar_url = metadata.get("avatar_url") or metadata.get("picture")
    if not display_name and email:
        display_name = email.split("@")[0].capitalize()
    if not display_name:
        display_name = "User"

    # Fetch or create user in Macroly's database
    user_profile = data_store.get_or_create_user(user_id=user_id, email=email, display_name=display_name, avatar_url=avatar_url)
    _TOKEN_CACHE[token] = (user_profile, now + CACHE_TTL_SECONDS)
    return user_profile

def get_current_user(authorization: Optional[str] = Header(None)) -> UserProfile:
    """FastAPI dependency to extract and verify the Supabase session token."""
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
            headers={"WWW-Authenticate": "Bearer"}
        )

    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format. Expected 'Bearer <token>'",
            headers={"WWW-Authenticate": "Bearer"}
        )

    token = parts[1].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Bearer token cannot be empty",
            headers={"WWW-Authenticate": "Bearer"}
        )

    return verify_supabase_token(token)

