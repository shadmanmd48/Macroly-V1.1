import os
import time
import logging
import threading
from collections import deque
from typing import Dict, Any, List, Deque
from contextlib import asynccontextmanager
from dotenv import load_dotenv

# Ensure environment variables are loaded
load_dotenv(override=False)

from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from datetime import datetime
from backend.models import (
    ChatRequest, ChatMessage, DashboardSummary, ManualOverrideRequest,
    UserProfile, UpdateGoalsRequest, UpdateAvatarRequest,
    UpdateVitalsRequest, DayTransitionStatus
)
from backend.database import data_store
from backend.auth import (
    get_current_user,
    evict_user_tokens,
    delete_supabase_auth_user,
    SUPABASE_URL,
    SUPABASE_ANON_KEY,
)
from backend.ai_interpreter import ai_interpreter
from backend.smart_cache import get_database_info

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("macroly.server")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup diagnostics & database status check
    db_info = get_database_info()
    if db_info["is_postgres"]:
        logger.info("=" * 65)
        logger.info("🚀 MACROLY BACKEND STARTUP")
        logger.info("🔗 DATABASE_URL: PostgreSQL detected")
        logger.info("📍 Target Host:  %s", db_info['target'])
        logger.info("✅ Database connection: Connected to Postgres (Supabase)")
        logger.info("=" * 65)
    else:
        logger.warning("=" * 65)
        logger.warning("🚀 MACROLY BACKEND STARTUP")
        logger.warning("⚠️  DATABASE_URL is not configured for PostgreSQL.")
        logger.warning("📁 Local SQLite Fallback: %s", db_info['target'])
        logger.warning("=" * 65)
    yield

IS_PRODUCTION = (
    os.getenv("ENVIRONMENT", "").lower() == "production"
    or os.getenv("RENDER", "").lower() == "true"
)

app = FastAPI(
    title="Macroly AI Nutrition Tracker API",
    version="3.0.0",
    lifespan=lifespan,
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)

_PROD_ORIGINS = [
    "http://localhost",
    "https://localhost",
    "capacitor://localhost",
    "https://macroly-v1-1.onrender.com",
]
_DEV_ORIGINS = _PROD_ORIGINS + [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://localhost:8000",
    "http://127.0.0.1",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:8000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_PROD_ORIGINS if IS_PRODUCTION else _DEV_ORIGINS,
    allow_origin_regex=(
        r"^https?://localhost$|^capacitor://localhost$|^https://macroly-v1-1\.onrender\.com$"
        if IS_PRODUCTION
        else r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$|^capacitor://localhost$|^https://macroly-v1-1\.onrender\.com$"
    ),
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

_CONNECT_SRC_HOSTS = (
    "'self' https://*.supabase.co wss://*.supabase.co https://macroly-v1-1.onrender.com"
    if IS_PRODUCTION
    else "'self' https://*.supabase.co wss://*.supabase.co https://macroly-v1-1.onrender.com http://localhost:* http://127.0.0.1:*"
)

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data: blob: https:; "
    f"connect-src {_CONNECT_SRC_HOSTS}; "
    "frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"
)


@app.exception_handler(PermissionError)
async def permission_error_handler(request: Request, exc: PermissionError):
    """Map deleted/revoked account operations cleanly to HTTP 401."""
    return JSONResponse(status_code=401, content={"detail": str(exc) or "Unauthorized"})


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """Attach defensive browser security headers to every HTTP response."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(self), geolocation=()")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    return response

FRONTEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontend"))

# Per-user and per-IP sliding-window rate limiter
CHAT_RATE_LIMIT_USER = int(os.getenv("CHAT_RATE_LIMIT_USER", "20"))
CHAT_RATE_LIMIT_IP = int(os.getenv("CHAT_RATE_LIMIT_IP", "40"))
CHAT_RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("CHAT_RATE_LIMIT_WINDOW_SECONDS", "60"))
MUTATION_RATE_LIMIT_USER = int(os.getenv("MUTATION_RATE_LIMIT_USER", "30"))
MUTATION_RATE_LIMIT_IP = int(os.getenv("MUTATION_RATE_LIMIT_IP", "60"))
TRUSTED_PROXY_COUNT = max(0, int(os.getenv("TRUSTED_PROXY_COUNT", "1")))
MAX_RATE_LIMIT_KEYS = 5000
_chat_rate_buckets: Dict[str, Deque[float]] = {}
_chat_rate_lock = threading.Lock()


def _extract_client_ip(request: Request) -> str:
    """Resolve client IP from X-Forwarded-For by skipping TRUSTED_PROXY_COUNT trailing proxy hops."""
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if hops:
            client_idx = max(0, len(hops) - TRUSTED_PROXY_COUNT - 1)
            return hops[client_idx]
    return request.client.host if request.client and request.client.host else "unknown"


def _consume_rate_slot(key: str, limit: int, window: int, now: float) -> int:
    """Record a request timestamp for key or return seconds until retry if over limit."""
    bucket = _chat_rate_buckets.setdefault(key, deque())
    cutoff = now - window
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        return max(1, int(window - (now - bucket[0])) + 1)
    bucket.append(now)
    return 0


def _prune_rate_buckets(now: float, window: int) -> None:
    """Bound in-memory rate limit dictionary size to prevent memory exhaustion."""
    if len(_chat_rate_buckets) < MAX_RATE_LIMIT_KEYS:
        return
    cutoff = now - window
    stale = [k for k, dq in _chat_rate_buckets.items() if not dq or dq[-1] <= cutoff]
    for k in stale:
        _chat_rate_buckets.pop(k, None)
    if len(_chat_rate_buckets) >= MAX_RATE_LIMIT_KEYS:
        for k in list(_chat_rate_buckets.keys())[: len(_chat_rate_buckets) - MAX_RATE_LIMIT_KEYS + 100]:
            _chat_rate_buckets.pop(k, None)


def _enforce_rate_limit(
    request: Request,
    user_id: str,
    scope: str,
    user_limit: int,
    ip_limit: int,
    window: int = CHAT_RATE_LIMIT_WINDOW_SECONDS,
) -> None:
    """Enforce scoped per-user and per-IP sliding-window rate limits."""
    now = time.monotonic()
    client_ip = _extract_client_ip(request)
    with _chat_rate_lock:
        _prune_rate_buckets(now, window)
        user_retry = _consume_rate_slot(f"{scope}:user:{user_id}", user_limit, window, now)
        if user_retry:
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please wait a moment before trying again.",
                headers={"Retry-After": str(user_retry)},
            )
        ip_retry = _consume_rate_slot(f"{scope}:ip:{client_ip}", ip_limit, window, now)
        if ip_retry:
            raise HTTPException(
                status_code=429,
                detail="Too many requests from this network. Please slow down.",
                headers={"Retry-After": str(ip_retry)},
            )


def _enforce_chat_rate_limit(request: Request, user_id: str) -> None:
    """Enforce per-user and per-IP sliding-window limits on /api/chat."""
    _enforce_rate_limit(
        request,
        user_id,
        scope="chat",
        user_limit=CHAT_RATE_LIMIT_USER,
        ip_limit=CHAT_RATE_LIMIT_IP,
        window=CHAT_RATE_LIMIT_WINDOW_SECONDS,
    )

@app.get("/api/config")
def get_public_config() -> Dict[str, str]:
    """Provides public configuration needed for client-side Supabase Auth."""
    return {
        "supabase_url": SUPABASE_URL,
        "supabase_anon_key": SUPABASE_ANON_KEY
    }

@app.get("/api/health")
def health_check() -> Dict[str, Any]:
    """Minimal liveness probe without exposing database host, port, or engine details."""
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat()
    }

@app.get("/api/user/profile", response_model=UserProfile)
def get_profile(user: UserProfile = Depends(get_current_user)) -> UserProfile:
    """Fetch current user's profile and goal settings."""
    return user

@app.post("/api/user/avatar")
def update_avatar(req: UpdateAvatarRequest, request: Request, user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Update authenticated user's profile picture."""
    _enforce_rate_limit(request, user.id, "mutation", MUTATION_RATE_LIMIT_USER, MUTATION_RATE_LIMIT_IP)
    if not req.avatar_url or not req.avatar_url.strip():
        raise HTTPException(status_code=400, detail="Avatar URL cannot be empty")
    updated = data_store.update_user_avatar(user.id, req.avatar_url.strip())
    if not updated:
        raise HTTPException(status_code=500, detail="Failed to update avatar")
    return {
        "status": "success",
        "user": updated
    }

@app.post("/api/user/vitals")
def update_vitals_endpoint(req: UpdateVitalsRequest, user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Update authenticated user's height, weight, and target weight."""
    updated = data_store.update_vitals(
        user_id=user.id,
        weight_kg=req.weight_kg,
        height_cm=req.height_cm,
        target_weight_kg=req.target_weight_kg
    )
    return {
        "status": "success",
        "vitals": updated,
        "dashboard": data_store.get_dashboard(user.id)
    }

@app.post("/api/user/goals")
def update_goals(req: UpdateGoalsRequest, user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Update user daily macro/calorie goals and mark onboarding as complete."""
    updated = data_store.update_user_goals(
        user_id=user.id,
        calorie_goal=req.calorie_goal,
        protein_goal=req.protein_goal,
        carb_goal=req.carb_goal,
        fat_goal=req.fat_goal,
        display_name=req.display_name,
        avatar_url=req.avatar_url
    )
    if not updated:
        raise HTTPException(status_code=500, detail="Failed to update goals")
    return {
        "status": "success",
        "user": updated,
        "dashboard": data_store.get_dashboard(user.id)
    }

@app.get("/api/dashboard", response_model=DashboardSummary)
def get_dashboard(user: UserProfile = Depends(get_current_user)) -> DashboardSummary:
    """Fetch user-scoped dashboard summary and rings."""
    return data_store.get_dashboard(user.id)

@app.get("/api/user/day-status", response_model=DayTransitionStatus)
def get_day_status(user: UserProfile = Depends(get_current_user)) -> DayTransitionStatus:
    """Check if the user is logging in on a new day in IST to show the previous day summary pop-up."""
    return data_store.check_day_transition(user.id)

@app.post("/api/user/start-new-day")
def start_new_day_endpoint(user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Archives previous day intake, clears active day values, and starts a fresh day."""
    fresh_dashboard = data_store.start_new_day(user.id)
    return {
        "status": "success",
        "dashboard": fresh_dashboard
    }

@app.get("/api/user/history")
def get_history_endpoint(user: UserProfile = Depends(get_current_user)) -> List[Dict[str, Any]]:
    """Fetches daily historical intake records (calories, protein, carbs, fats) for the user."""
    return data_store.get_user_history(user.id)

@app.post("/api/chat", response_model=ChatMessage)
def chat_endpoint(req: ChatRequest, request: Request, user: UserProfile = Depends(get_current_user)):
    """Process nutrition chat message strictly scoped to the authenticated user."""
    _enforce_chat_rate_limit(request, user.id)
    user_text = req.message.strip()
    if not user_text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    timestamp = datetime.now().strftime("%I:%M %p").lstrip("0")
    user_msg_id = f"msg_{int(datetime.now().timestamp()*1000)}_user"
    ai_msg_id = f"msg_{int(datetime.now().timestamp()*1000)}_ai"

    # Store user message in user-isolated history
    user_msg = ChatMessage(
        id=user_msg_id,
        sender="user",
        text=user_text,
        timestamp=timestamp
    )
    data_store.add_chat_message(user.id, user_msg)

    # Process through AI Interpreter with user's specific targets, profile, and pending context
    user_meals = data_store.get_all_meals(user.id)
    context = {
        "user_id": user.id,
        "selected_meal_type": req.selected_meal_type,
        "calorie_target": user.calorie_goal,
        "protein_target": user.protein_goal,
        "carbs_target": user.carb_goal,
        "fats_target": user.fat_goal,
        "user_name": user.display_name
    }
    result = ai_interpreter.process_message(user_text, user_meals, context=context)
    res_type = result.get("type") or result.get("intent")

    ai_reply_text = result.get("reply_text", "Logged!")
    meal_data = None
    is_update = False
    update_note = None
    delta_kcal = None
    deleted_meal_id = None
    meal_prompt = None

    if res_type in ["new_meal", "food_log"]:
        if result.get("meal"):
            meal_data = result["meal"]
            meal_data.user_id = user.id
            data_store.add_meal(meal_data, user_id=user.id)
    elif res_type == "meal_deleted":
        deleted_meal_id = result.get("deleted_meal_id")
        if deleted_meal_id:
            data_store.delete_meal(deleted_meal_id, user_id=user.id)
            is_update = True
            update_note = f"Deleted meal: {result.get('deleted_meal_title', '')}"
    elif res_type in ["update", "correction", "deletion"]:
        if result.get("meal"):
            is_update = True
            meal_data = result["meal"]
            meal_data.user_id = user.id
            update_note = result.get("note")
            delta_kcal = result.get("delta_kcal")
            data_store.update_meal(meal_data.id, meal_data.model_dump(), user_id=user.id)
    elif res_type == "ask_meal_type":
        meal_data = None
        meal_prompt = result.get("meal_prompt")
    elif res_type in ["workout", "workout_log"]:
        data_store.log_workout(user.id, result["duration_mins"], result["calories_burned"])
    elif res_type in ["water", "water_log", "hydration"]:
        liters = result.get("liters", 0.25)
        data_store.add_hydration(user.id, liters)
    elif res_type == "not_food_related":
        meal_data = None

    suggestions = result.get("suggestions", ["☕ Morning Coffee", "🍎 Snack", "🔲 Scan barcode"])
    options = result.get("options", [])

    ai_msg = ChatMessage(
        id=ai_msg_id,
        sender="ai",
        text=ai_reply_text,
        timestamp=timestamp,
        meal_data=meal_data,
        is_update=is_update,
        update_note=update_note,
        delta_kcal=delta_kcal,
        deleted_meal_id=deleted_meal_id,
        meal_prompt=meal_prompt,
        suggestions=suggestions,
        options=options
    )
    data_store.add_chat_message(user.id, ai_msg)

    return ai_msg

@app.get("/api/chat/history", response_model=List[ChatMessage])
def get_chat_history(user: UserProfile = Depends(get_current_user)) -> List[ChatMessage]:
    """Fetch chat history for the authenticated user."""
    return data_store.get_chat_history(user.id)

@app.post("/api/meal/override")
def override_meal(req: ManualOverrideRequest, request: Request, user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Manually update meal portions verifying ownership."""
    _enforce_rate_limit(request, user.id, "mutation", MUTATION_RATE_LIMIT_USER, MUTATION_RATE_LIMIT_IP)
    updated = data_store.update_meal(req.meal_id, req.model_dump(exclude_unset=True), user_id=user.id)
    if not updated:
        raise HTTPException(status_code=404, detail="Meal not found or unauthorized")
    return {"status": "success", "meal": updated, "dashboard": data_store.get_dashboard(user.id)}

@app.delete("/api/meal/{meal_id}")
def delete_meal(meal_id: str, user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Delete meal verifying user ownership."""
    success = data_store.delete_meal(meal_id, user_id=user.id)
    if not success:
        raise HTTPException(status_code=404, detail="Meal not found or unauthorized")
    return {"status": "success", "dashboard": data_store.get_dashboard(user.id)}

@app.post("/api/reset")
def reset_store(request: Request, user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Reset data for the authenticated user only."""
    _enforce_rate_limit(request, user.id, "mutation", MUTATION_RATE_LIMIT_USER, MUTATION_RATE_LIMIT_IP)
    data_store.reset_to_default(user.id)
    return {"status": "success", "dashboard": data_store.get_dashboard(user.id)}


@app.get("/api/user/export")
def export_user_data_endpoint(request: Request, user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Export all personal profile, vitals, meal logs, history, and chat data for the caller."""
    _enforce_rate_limit(request, user.id, "export", 10, 20)
    return data_store.export_user_data(user.id)


@app.delete("/api/user/account")
def delete_user_account_endpoint(request: Request, user: UserProfile = Depends(get_current_user)) -> Dict[str, Any]:
    """Permanently delete the authenticated user's profile and all nutrition records."""
    _enforce_rate_limit(request, user.id, "account_delete", 5, 10)
    deleted = data_store.delete_user_account(user.id)
    if not deleted:
        raise HTTPException(status_code=500, detail="Failed to delete account data")
    with ai_interpreter._pending_lock:
        ai_interpreter.pending_food_logs.pop(user.id, None)
    delete_supabase_auth_user(user.id)
    evict_user_tokens(user.id)
    return {
        "status": "deleted",
        "message": "Your Macroly profile and nutrition data have been permanently deleted."
    }

# Mount frontend files
if os.path.exists(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
    
    css_dir = os.path.join(FRONTEND_DIR, "css")
    if os.path.exists(css_dir):
        app.mount("/css", StaticFiles(directory=css_dir), name="css")
        
    js_dir = os.path.join(FRONTEND_DIR, "js")
    if os.path.exists(js_dir):
        app.mount("/js", StaticFiles(directory=js_dir), name="js")
        
    assets_dir = os.path.join(FRONTEND_DIR, "assets")
    if os.path.exists(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/")
    def serve_index() -> FileResponse:
        """Serve the frontend single-page application index."""
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))

    @app.get("/privacy")
    def serve_privacy() -> FileResponse:
        """Serve the Macroly Privacy Policy page."""
        return FileResponse(os.path.join(FRONTEND_DIR, "privacy.html"))

# Mount landing page files
LANDING_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "macroly-landing"))
if os.path.exists(LANDING_DIR):
    app.mount("/landing-assets", StaticFiles(directory=LANDING_DIR), name="landing-assets")
    app.mount("/landing-static", StaticFiles(directory=LANDING_DIR, html=True), name="landing-static")

    @app.get("/landing")
    def serve_landing() -> RedirectResponse:
        """Redirect /landing to the mounted landing static root so relative assets resolve."""
        return RedirectResponse(url="/landing-static/")


