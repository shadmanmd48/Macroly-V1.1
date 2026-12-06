import re
from urllib.parse import urlparse
from typing import List, Optional, Dict, Any, Union
from pydantic import BaseModel, Field, field_validator

ALLOWED_AVATAR_PATH_PREFIXES = ("/static/", "assets/")
_DATA_IMAGE_RE = re.compile(
    r"^data:image/(png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+$",
    re.IGNORECASE,
)
_VALID_OVERRIDE_MEAL_TYPES = {"Breakfast", "Lunch", "Snacks", "Cheat Meal", "Dinner"}


def _validate_avatar_url(value: Optional[str]) -> Optional[str]:
    """Validate avatar URLs to permit https://, safe static paths, or raster base64 data URIs."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Avatar URL cannot be empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("Avatar URL contains invalid control or whitespace characters")
    if cleaned.startswith("data:"):
        if len(cleaned) > 7_000_000:
            raise ValueError("Avatar image exceeds maximum allowed size")
        if not _DATA_IMAGE_RE.match(cleaned):
            raise ValueError("Only base64-encoded PNG, JPEG, WEBP, or GIF data URIs are allowed")
        return cleaned
    if len(cleaned) > 1024:
        raise ValueError("Avatar URL must be at most 1024 characters")
    if cleaned.startswith(ALLOWED_AVATAR_PATH_PREFIXES) and ".." not in cleaned:
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme == "https" and parsed.netloc:
        return cleaned
    raise ValueError("Avatar URL must use https://, an allowed static path, or a raster image data URI")

class FoodItem(BaseModel):
    name: str
    quantity: float = Field(default=1.0, ge=0.0, le=100000.0)
    unit: str = "serving"
    calories: int = Field(default=0, ge=0, le=2000000000)
    protein: float = Field(default=0.0, ge=0.0, le=1000000.0)
    carbs: float = Field(default=0.0, ge=0.0, le=1000000.0)
    fats: float = Field(default=0.0, ge=0.0, le=1000000.0)

class MealLog(BaseModel):
    id: str
    user_id: Optional[str] = None
    title: str
    meal_type: str  # Breakfast, Lunch, Snacks, Cheat Meal, Dinner
    timestamp: str
    date_str: Optional[str] = None
    items: List[FoodItem] = []
    total_calories: int = Field(default=0, ge=0, le=2000000000)
    protein: float = Field(default=0.0, ge=0.0, le=1000000.0)
    carbs: float = Field(default=0.0, ge=0.0, le=1000000.0)
    fats: float = Field(default=0.0, ge=0.0, le=1000000.0)
    subtitle: Optional[str] = ""
    image_url: Optional[str] = None
    recalculated: bool = False
    recalc_delta_kcal: Optional[int] = None
    entry_number: Optional[int] = None

class WorkoutLog(BaseModel):
    id: str
    activity: str
    duration_mins: int
    calories_burned: int
    timestamp: str

class Vitals(BaseModel):
    workout_kcal: int = 320
    workout_mins: int = 45
    hydration_liters: float = 2.1
    hydration_target: float = 3.0
    weight_kg: float = 64.2
    height_cm: float = 172.0
    target_weight_kg: float = 62.0

class UpdateVitalsRequest(BaseModel):
    weight_kg: Optional[float] = Field(default=None, ge=10.0, le=500.0)
    height_cm: Optional[float] = Field(default=None, ge=40.0, le=300.0)
    target_weight_kg: Optional[float] = Field(default=None, ge=10.0, le=500.0)

class ChatMessage(BaseModel):
    id: str
    sender: str  # "user" or "ai"
    text: str
    timestamp: str
    meal_data: Optional[MealLog] = None
    is_update: bool = False
    update_note: Optional[str] = None
    delta_kcal: Optional[int] = None
    suggestions: List[str] = []
    deleted_meal_id: Optional[str] = None
    meal_prompt: Optional[Union[Dict[str, Any], bool]] = None
    options: List[str] = []

class DashboardSummary(BaseModel):
    user_name: str = "User"
    greeting: str = "Good day, User 👋"
    date_str: str = ""
    calorie_target: int = 2000
    calories_consumed: int = 0
    calories_burned: int = 0
    calories_left: int = 2000
    protein_consumed: float = 0.0
    protein_target: float = 130.0
    carbs_consumed: float = 0.0
    carbs_target: float = 220.0
    fats_consumed: float = 0.0
    fats_target: float = 65.0
    vitals: Vitals
    meals: List[MealLog] = []

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    session_id: Optional[str] = Field(default="default", max_length=128)
    selected_meal_type: Optional[str] = Field(default=None, max_length=64)

class ManualOverrideRequest(BaseModel):
    meal_id: str = Field(..., min_length=1, max_length=128)
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    meal_type: Optional[str] = Field(default=None, max_length=64)
    items: Optional[List[FoodItem]] = Field(default=None, max_length=50)
    total_calories: Optional[int] = Field(default=None, ge=0, le=50000)
    protein: Optional[float] = Field(default=None, ge=0.0, le=5000.0, allow_inf_nan=False)
    carbs: Optional[float] = Field(default=None, ge=0.0, le=5000.0, allow_inf_nan=False)
    fats: Optional[float] = Field(default=None, ge=0.0, le=5000.0, allow_inf_nan=False)

    @field_validator("meal_type")
    @classmethod
    def _validate_meal_type(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if cleaned.lower() == "snack":
            return "Snacks"
        lookup = {mt.lower(): mt for mt in _VALID_OVERRIDE_MEAL_TYPES}
        if cleaned.lower() not in lookup:
            raise ValueError(f"Invalid meal_type. Expected one of: {', '.join(sorted(_VALID_OVERRIDE_MEAL_TYPES))}")
        return lookup[cleaned.lower()]

class UserProfile(BaseModel):
    id: str
    email: str
    display_name: str = "User"
    calorie_goal: int = 2000
    protein_goal: float = 130.0
    carb_goal: float = 220.0
    fat_goal: float = 65.0
    avatar_url: Optional[str] = None
    is_onboarded: bool = False

class UpdateGoalsRequest(BaseModel):
    calorie_goal: int = Field(default=2000, ge=500, le=20000)
    protein_goal: float = Field(default=130.0, ge=0.0, le=1000.0)
    carb_goal: float = Field(default=220.0, ge=0.0, le=1000.0)
    fat_goal: float = Field(default=65.0, ge=0.0, le=1000.0)
    display_name: Optional[str] = Field(default=None, max_length=100)
    avatar_url: Optional[str] = Field(default=None, max_length=7_000_000)

    @field_validator("avatar_url")
    @classmethod
    def _validate_goals_avatar(cls, v: Optional[str]) -> Optional[str]:
        return _validate_avatar_url(v)

class UpdateAvatarRequest(BaseModel):
    avatar_url: str = Field(..., min_length=1, max_length=7_000_000)

    @field_validator("avatar_url")
    @classmethod
    def _validate_avatar(cls, v: str) -> str:
        validated = _validate_avatar_url(v)
        assert validated is not None
        return validated

class DailyHistoryItem(BaseModel):
    id: str
    user_id: str
    date_str: str
    date_label: str
    calories: int = 0
    protein: float = 0.0
    carbs: float = 0.0
    fats: float = 0.0
    calorie_target: int = 2000
    protein_target: float = 130.0
    carb_target: float = 220.0
    fat_target: float = 65.0
    meals_count: int = 0
    meals: List[Dict[str, Any]] = []
    created_at: Optional[str] = None

class DayTransitionStatus(BaseModel):
    show_transition: bool = False
    today_date_str: str = ""
    previous_day: Optional[Dict[str, Any]] = None
    yesterday_summary: Optional[Dict[str, Any]] = None


