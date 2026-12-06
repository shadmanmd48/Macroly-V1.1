"""
Unit Tests for Macroly Backend Features and Security
Covers:
1. Multi-user height and weight change (isolation & persistence)
2. Meal deletion via chat and direct API
3. Category prompting (Breakfast, Lunch, Snacks, Cheat Meal, Dinner) and cancellation
4. IST Midnight rollover, Day Transition status, and Daily History archival
5. Heuristic nutrition lookup fallback without network
6. Demo auth backdoor rejection when disabled
"""

import os
import sys
import unittest
import tempfile

# Guarantee test mode before any backend modules are imported
os.environ["TESTING"] = "true"
os.environ["DATABASE_URL"] = ""

# Ensure repository root is on sys.path
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from backend.models import UpdateVitalsRequest, MealLog, FoodItem
from backend.database import DataStore, get_ist_today_str, get_ist_now
from backend.ai_interpreter import AIInterpreter, VALID_MEAL_TYPES
from backend.nutrition_service import NutritionService


class TestMacrolyFeatures(unittest.TestCase):
    def setUp(self):
        # Create a unique temporary SQLite database for clean test isolation
        self.temp_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.test_db_path = self.temp_file.name
        self.temp_file.close()

        self.store = DataStore(db_path=self.test_db_path)
        self.ai = AIInterpreter()
        self.ai.pending_food_logs.clear()

        # Create two test users to verify multi-user isolation
        self.user_a = "user_alpha_1"
        self.user_b = "user_beta_2"

        self.store.get_or_create_user(
            user_id=self.user_a,
            email="alpha@test.com",
            display_name="Alpha User"
        )
        self.store.get_or_create_user(
            user_id=self.user_b,
            email="beta@test.com",
            display_name="Beta User"
        )

    def tearDown(self):
        self.store.close()
        if os.path.exists(self.test_db_path):
            try:
                os.remove(self.test_db_path)
            except OSError:
                pass

    # =========================================================================
    # 1. Multiuser Height & Weight Change Option
    # =========================================================================
    def test_multiuser_vitals_update_and_isolation(self):
        """User A and User B should be able to update height and weight independently without interference."""
        vitals_a = self.store.update_vitals(
            user_id=self.user_a,
            weight_kg=75.5,
            height_cm=180.0,
            target_weight_kg=70.0
        )
        self.assertEqual(vitals_a.weight_kg, 75.5)
        self.assertEqual(vitals_a.height_cm, 180.0)
        self.assertEqual(vitals_a.target_weight_kg, 70.0)

        vitals_b = self.store.update_vitals(
            user_id=self.user_b,
            weight_kg=55.0,
            height_cm=160.0,
            target_weight_kg=52.0
        )
        self.assertEqual(vitals_b.weight_kg, 55.0)
        self.assertEqual(vitals_b.height_cm, 160.0)
        self.assertEqual(vitals_b.target_weight_kg, 52.0)

        dash_a = self.store.get_dashboard(self.user_a)
        self.assertEqual(dash_a.vitals.weight_kg, 75.5)
        self.assertEqual(dash_a.vitals.height_cm, 180.0)
        self.assertEqual(dash_a.vitals.target_weight_kg, 70.0)

        dash_b = self.store.get_dashboard(self.user_b)
        self.assertEqual(dash_b.vitals.weight_kg, 55.0)
        self.assertEqual(dash_b.vitals.height_cm, 160.0)
        self.assertEqual(dash_b.vitals.target_weight_kg, 52.0)

    # =========================================================================
    # 2. Meal Deletion via Chat & Database
    # =========================================================================
    def test_meal_deletion_via_chat_and_db(self):
        """User asking 'remove this meal' or 'delete lunch' should remove meal from DB and dashboard."""
        today_str = get_ist_today_str()

        lunch = MealLog(
            id="meal_lunch_101",
            title="Grilled Chicken Rice",
            meal_type="Lunch",
            total_calories=550,
            protein=45.0,
            carbs=60.0,
            fats=12.0,
            timestamp="1:30 PM",
            date_str=today_str,
            items=[FoodItem(name="Grilled Chicken", quantity=1.0, unit="plate", calories=550, protein=45.0, carbs=60.0, fats=12.0)]
        )
        self.store.add_meal(lunch, user_id=self.user_a)

        dash_before = self.store.get_dashboard(self.user_a)
        self.assertEqual(len(dash_before.meals), 1)
        self.assertEqual(dash_before.calories_consumed, 550)

        current_meals = [m.model_dump() for m in dash_before.meals]
        chat_res = self.ai.process_message(
            "remove this meal please",
            current_meals=current_meals,
            user_id=self.user_a
        )

        self.assertEqual(chat_res.get("type"), "meal_deleted")
        deleted_id = chat_res.get("deleted_meal_id")
        self.assertEqual(deleted_id, lunch.id)

        delete_success = self.store.delete_meal(deleted_id, user_id=self.user_a)
        self.assertTrue(delete_success)

        dash_after = self.store.get_dashboard(self.user_a)
        self.assertEqual(len(dash_after.meals), 0)
        self.assertEqual(dash_after.calories_consumed, 0)

    # =========================================================================
    # 3. AI Category Prompting & Confirmation
    # =========================================================================
    def test_ai_category_prompting_and_confirmation(self):
        """When user logs food without a category, AI prompts for meal category, then logs under chosen meal."""
        msg_1 = self.ai.process_message(
            "I ate 2 whole wheat rotis and paneer butter masala",
            current_meals=[],
            user_id=self.user_a
        )

        self.assertTrue(msg_1.get("meal_prompt"), "AI should return meal_prompt: True")
        self.assertIn("options", msg_1)
        for expected_cat in ["Breakfast", "Lunch", "Snacks", "Cheat Meal", "Dinner"]:
            self.assertIn(expected_cat, msg_1["options"])

        self.assertIn(self.user_a, self.ai.pending_food_logs)
        self.assertNotIn(self.user_b, self.ai.pending_food_logs)

        msg_2 = self.ai.process_message(
            "Cheat Meal",
            current_meals=[],
            user_id=self.user_a
        )

        self.assertIn("meal", msg_2)
        meal = msg_2["meal"]
        self.assertEqual(meal.meal_type, "Cheat Meal")
        self.assertGreater(meal.total_calories, 0)
        self.assertNotIn(self.user_a, self.ai.pending_food_logs)

    def test_ai_category_prompt_cancellation(self):
        """User should be able to cancel pending food log by saying cancel or nevermind."""
        self.ai.process_message("I had a slice of chocolate cake", current_meals=[], user_id=self.user_a)
        self.assertIn(self.user_a, self.ai.pending_food_logs)

        cancel_res = self.ai.process_message("never mind, cancel that", current_meals=[], user_id=self.user_a)
        self.assertNotIn(self.user_a, self.ai.pending_food_logs)
        self.assertIn("cancelled", cancel_res["reply_text"].lower())

    # =========================================================================
    # 4. Day Transition (IST Midnight Rollover) & Daily History
    # =========================================================================
    def test_day_transition_and_history_archival(self):
        """Verify rollover detection following IST and clean daily reset with history archival."""
        yesterday_str = "2026-10-22"
        conn = self.store.get_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET last_active_date = ? WHERE id = ?", (yesterday_str, self.user_a))
        conn.commit()
        conn.close()

        m1 = MealLog(
            id="meal_yesterday_1",
            title="Oatmeal & Berries",
            meal_type="Breakfast",
            total_calories=350,
            protein=15.0,
            carbs=55.0,
            fats=6.0,
            timestamp="8:00 AM",
            date_str=yesterday_str,
            items=[]
        )
        self.store.add_meal(m1, user_id=self.user_a)

        m2 = MealLog(
            id="meal_yesterday_2",
            title="Salmon Salad",
            meal_type="Dinner",
            total_calories=500,
            protein=40.0,
            carbs=20.0,
            fats=22.0,
            timestamp="8:30 PM",
            date_str=yesterday_str,
            items=[]
        )
        self.store.add_meal(m2, user_id=self.user_a)

        conn = self.store.get_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET last_active_date = ? WHERE id = ?", (yesterday_str, self.user_a))
        conn.commit()
        conn.close()

        status = self.store.check_day_transition(self.user_a)
        self.assertTrue(status["show_transition"], "Should show transition when today != last_active_date")
        self.assertIsNotNone(status.get("yesterday_summary"))
        summary = status["yesterday_summary"]
        self.assertEqual(summary["date_str"], yesterday_str)
        self.assertEqual(summary["calories"], 850)
        self.assertEqual(summary["protein"], 55.0)
        self.assertEqual(summary["carbs"], 75.0)
        self.assertEqual(summary["fats"], 28.0)
        self.assertEqual(summary["meals_count"], 2)

        fresh_dash = self.store.start_new_day(self.user_a)
        self.assertEqual(fresh_dash.calories_consumed, 0)

        status_after = self.store.check_day_transition(self.user_a)
        self.assertFalse(status_after["show_transition"])

        dash_today = self.store.get_dashboard(self.user_a)
        self.assertEqual(dash_today.calories_consumed, 0)
        self.assertEqual(len(dash_today.meals), 0)

        history = self.store.get_user_history(self.user_a)
        self.assertGreaterEqual(len(history), 1)
        archived_item = next((item for item in history if item["date_str"] == yesterday_str), None)
        self.assertIsNotNone(archived_item)
        self.assertEqual(archived_item["calories"], 850)
        self.assertEqual(archived_item["protein"], 55.0)
        self.assertEqual(archived_item["meals_count"], 2)

    # =========================================================================
    # 5. Heuristic Nutrition Service Fallback (Offline Resilience)
    # =========================================================================
    def test_heuristic_nutrition_fallback(self):
        """NutritionService should provide accurate heuristic nutritional approximations when offline."""
        svc = NutritionService()
        salad = svc._resolve_heuristic_or_estimate("caesar salad", quantity=1.0, unit="bowl")
        self.assertIsNotNone(salad)
        self.assertEqual(salad["calories"], 150)
        self.assertEqual(salad["protein"], 4.0)

        egg = svc._resolve_heuristic_or_estimate("boiled egg", quantity=2.0, unit="egg")
        self.assertIsNotNone(egg)
        self.assertEqual(egg["calories"], 150)
        self.assertEqual(egg["protein"], 12.6)

    # =========================================================================
    # 6. Security: Demo Token Backdoor Guard & Validation Hardening
    # =========================================================================
    def test_demo_token_disabled_by_default(self):
        """Verify that demo token is rejected when ENABLE_DEMO_AUTH is disabled."""
        from backend.auth import verify_supabase_token
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            verify_supabase_token("elena-demo-token")
        self.assertEqual(ctx.exception.status_code, 401)

    def test_security_input_validation_bounds(self):
        """Ensure boundary validation prevents payload exhaustion and invalid vitals/goals."""
        from backend.models import ChatRequest, UpdateVitalsRequest
        from pydantic import ValidationError

        # Excessively long chat message should raise ValidationError
        with self.assertRaises(ValidationError):
            ChatRequest(message="a" * 5000)

        # Empty chat message should raise ValidationError
        with self.assertRaises(ValidationError):
            ChatRequest(message="")

        # Absurd weight or height should raise ValidationError
        with self.assertRaises(ValidationError):
            UpdateVitalsRequest(weight_kg=-5.0)

        with self.assertRaises(ValidationError):
            UpdateVitalsRequest(weight_kg=1200.0)

    def test_security_token_cache_bounded(self):
        """Ensure token cache is bounded and prunes expired entries to prevent memory exhaustion."""
        import time
        from backend.auth import _TOKEN_CACHE, _prune_token_cache, MAX_CACHE_ENTRIES
        from backend.models import UserProfile

        now = time.time()
        dummy_user = UserProfile(id="test-user", email="test@test.com")

        # Fill cache beyond max
        for i in range(MAX_CACHE_ENTRIES + 20):
            _TOKEN_CACHE[f"fake_token_{i}"] = (dummy_user, now - 10)  # already expired

        _prune_token_cache(now)
        self.assertLessEqual(len(_TOKEN_CACHE), MAX_CACHE_ENTRIES)

    # =========================================================================
    # 7. Phase 3: Cache, Database Bounds & Heuristic Integrity
    # =========================================================================
    def test_compound_heuristic_not_shadowed(self):
        """Ensure specific compound foods like 'corn pizza' are not shadowed by generic 'pizza'."""
        svc = NutritionService()
        corn_pizza = svc._resolve_heuristic_or_estimate("corn pizza", quantity=1.0, unit="slice")
        self.assertEqual(corn_pizza["calories"], 260, "Corn pizza should resolve to 260 kcal, not generic pizza 285 kcal")

    def test_negative_quantity_clamping(self):
        """Ensure negative quantity lookups are clamped to 0 and do not return negative calories."""
        from backend.smart_cache import smart_cache
        res = smart_cache.lookup("whole wheat roti", quantity=-3.0, unit="roti")
        self.assertIsNotNone(res)
        self.assertEqual(res["calories"], 0)
        self.assertEqual(res["protein"], 0.0)

    def test_postgres_safe_integer_bounds(self):
        """Ensure extremely large total_calories are safely clamped and do not cause 32-bit integer overflow."""
        huge_meal = MealLog(
            id="meal_huge_overflow",
            user_id=self.user_a,
            title="Massive Feast",
            meal_type="Dinner",
            timestamp="8:00 PM",
            total_calories=1_500_000_000,
            items=[]
        )
        self.store.add_meal(huge_meal, user_id=self.user_a)
        saved = self.store.get_meal_by_id("meal_huge_overflow", user_id=self.user_a)
        self.assertIsNotNone(saved)
        self.assertLessEqual(saved.total_calories, 2_000_000_000)

    # =========================================================================
    # 8. Security Hardening Regression Checks (SEC-02+)
    # =========================================================================
    def test_sec02_android_cleartext_traffic_disabled(self):
        """SEC-02: AndroidManifest must disallow cleartext HTTP traffic."""
        manifest_path = os.path.join(REPO_ROOT, "android", "app", "src", "main", "AndroidManifest.xml")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest_xml = fh.read()
        self.assertIn('android:usesCleartextTraffic="false"', manifest_xml)
        self.assertNotIn('android:usesCleartextTraffic="true"', manifest_xml)

    def test_sec03_chat_rate_limit_enforced(self):
        """SEC-03: /api/chat must enforce per-user and per-IP rate limits with HTTP 429."""
        from fastapi.testclient import TestClient
        import backend.main as main_mod
        from backend.auth import get_current_user
        from backend.models import UserProfile

        test_user = UserProfile(id="rate_limit_test_user", email="rl@test.com", display_name="RateUser")
        main_mod.app.dependency_overrides[get_current_user] = lambda: test_user
        orig_user_limit = main_mod.CHAT_RATE_LIMIT_USER
        orig_ip_limit = main_mod.CHAT_RATE_LIMIT_IP
        try:
            main_mod._chat_rate_buckets.clear()
            main_mod.CHAT_RATE_LIMIT_USER = 2
            main_mod.CHAT_RATE_LIMIT_IP = 5
            client = TestClient(main_mod.app)

            r1 = client.post("/api/chat", json={"message": "1 boiled egg for breakfast"})
            r2 = client.post("/api/chat", json={"message": "1 apple for snack"})
            r3 = client.post("/api/chat", json={"message": "1 banana for snack"})

            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r3.status_code, 429)
            self.assertIn("Retry-After", r3.headers)

            # Verify per-IP limit across distinct users
            main_mod._chat_rate_buckets.clear()
            main_mod.CHAT_RATE_LIMIT_USER = 10
            main_mod.CHAT_RATE_LIMIT_IP = 2
            user_idx = {"n": 0}
            main_mod.app.dependency_overrides[get_current_user] = lambda: (
                user_idx.__setitem__("n", user_idx["n"] + 1)
                or UserProfile(id=f"rl_user_{user_idx['n']}", email="rl@test.com", display_name="RL")
            )
            self.assertEqual(client.post("/api/chat", json={"message": "hello"}).status_code, 200)
            self.assertEqual(client.post("/api/chat", json={"message": "hello"}).status_code, 200)
            self.assertEqual(client.post("/api/chat", json={"message": "hello"}).status_code, 429)
        finally:
            main_mod.CHAT_RATE_LIMIT_USER = orig_user_limit
            main_mod.CHAT_RATE_LIMIT_IP = orig_ip_limit
            main_mod._chat_rate_buckets.clear()
            main_mod.app.dependency_overrides.clear()

    def test_sec04_cors_blocks_arbitrary_onrender_origins(self):
        """SEC-04: CORS must allow exact Render/Capacitor origins and reject arbitrary *.onrender.com subdomains."""
        from fastapi.testclient import TestClient
        import backend.main as main_mod

        client = TestClient(main_mod.app)

        allowed_resp = client.get("/api/health", headers={"Origin": "https://macroly-v1-1.onrender.com"})
        self.assertEqual(allowed_resp.headers.get("access-control-allow-origin"), "https://macroly-v1-1.onrender.com")

        cap_resp = client.get("/api/health", headers={"Origin": "capacitor://localhost"})
        self.assertEqual(cap_resp.headers.get("access-control-allow-origin"), "capacitor://localhost")

        evil_resp = client.get("/api/health", headers={"Origin": "https://attacker.onrender.com"})
        self.assertIsNone(evil_resp.headers.get("access-control-allow-origin"))

    def test_sec05_health_check_no_db_disclosure(self):
        """SEC-05: /api/health must not disclose database engine, host, or port."""
        from fastapi.testclient import TestClient
        import backend.main as main_mod

        client = TestClient(main_mod.app)
        resp = client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body.get("status"), "healthy")
        self.assertNotIn("database", body)
        self.assertNotIn("target", body)

    def test_sec06_security_headers_present(self):
        """SEC-06: Responses must include HSTS, X-Frame-Options, X-Content-Type-Options, and CSP."""
        from fastapi.testclient import TestClient
        import backend.main as main_mod

        client = TestClient(main_mod.app)
        for path in ("/api/health", "/"):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(resp.headers.get("x-frame-options"), "DENY")
            self.assertIn("max-age=31536000", resp.headers.get("strict-transport-security", ""))
            csp = resp.headers.get("content-security-policy", "")
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("object-src 'none'", csp)

    def test_sec07_docs_disabled_in_production(self):
        """SEC-07: /docs, /redoc, and /openapi.json must return 404 in production mode."""
        import importlib
        from fastapi.testclient import TestClient
        import backend.main as main_mod

        orig_env = os.environ.get("ENVIRONMENT")
        try:
            os.environ["ENVIRONMENT"] = "production"
            importlib.reload(main_mod)
            prod_client = TestClient(main_mod.app)
            self.assertEqual(prod_client.get("/docs").status_code, 404)
            self.assertEqual(prod_client.get("/redoc").status_code, 404)
            self.assertEqual(prod_client.get("/openapi.json").status_code, 404)
        finally:
            if orig_env is None:
                os.environ.pop("ENVIRONMENT", None)
            else:
                os.environ["ENVIRONMENT"] = orig_env
            importlib.reload(main_mod)

    def test_sec08_android_backup_disabled(self):
        """SEC-08: AndroidManifest must disable ADB app backup."""
        manifest_path = os.path.join(REPO_ROOT, "android", "app", "src", "main", "AndroidManifest.xml")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest_xml = fh.read()
        self.assertIn('android:allowBackup="false"', manifest_xml)
        self.assertNotIn('android:allowBackup="true"', manifest_xml)

    def test_sec09_requirements_pinned(self):
        """SEC-09: All dependencies in requirements.txt must use exact == version pinning."""
        req_path = os.path.join(REPO_ROOT, "requirements.txt")
        with open(req_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip() and not ln.strip().startswith("#")]
        self.assertGreater(len(lines), 0)
        for line in lines:
            self.assertIn("==", line, f"Dependency '{line}' is not exact-pinned with ==")
            self.assertNotIn(">=", line)
            self.assertNotIn("~=", line)

    def test_sec10_landing_cdn_sri_hashes(self):
        """SEC-10: External CDN scripts on landing page must include SRI integrity and crossorigin attributes."""
        landing_path = os.path.join(REPO_ROOT, "macroly-landing", "index.html")
        with open(landing_path, "r", encoding="utf-8") as fh:
            html_src = fh.read()
        self.assertIn("sha384-g4NTh/Iv5PPU4xPyhEWqPcwtNXOvdaDI8LLnyYfyNZOjKJeYQyjzQ9X5275eBjpt", html_src)
        self.assertIn("sha384-Z3REaz79l2IaAZqJsSABtTbhjgOUYyV3p90XNnAPCSHg3EMTz1fouunq9WZRtj3d", html_src)
        self.assertIn('crossorigin="anonymous"', html_src)

    def test_sec11_groq_payload_nan_inf_negative_clamping(self):
        """SEC-11: Groq parser output must safely reject/clamp NaN, Inf, negative, and oversized values."""
        import math
        payload = {
            "meal_type": "DROP TABLE users",
            "items": [
                {"name": "boiled egg", "quantity": float("nan"), "unit": "egg"},
                {"name": "apple", "quantity": "Infinity", "unit": "apple"},
                {"name": "banana", "quantity": -10, "unit": "banana"},
                {"name": "toast", "quantity": 999999, "unit": "slice"},
                "not_a_dict_entry",
            ],
        }
        res = self.ai._validate_and_resolve_groq_payload(payload, "had breakfast")
        self.assertIsNotNone(res)
        self.assertIn(res["meal_type"], VALID_MEAL_TYPES)
        self.assertEqual(len(res["items"]), 4)
        for item in res["items"]:
            self.assertTrue(math.isfinite(item.quantity))
            self.assertGreater(item.quantity, 0.0)
            self.assertLessEqual(item.quantity, 1000.0)
            self.assertGreaterEqual(item.calories, 0)
            self.assertLessEqual(item.calories, 20000)
            self.assertGreaterEqual(item.protein, 0.0)
            self.assertGreaterEqual(item.carbs, 0.0)
            self.assertGreaterEqual(item.fats, 0.0)

    def test_sec12_privacy_export_delete_and_policy(self):
        """SEC-12: Users can export/delete strictly their own data and view a Privacy Policy."""
        from fastapi.testclient import TestClient
        import backend.main as main_mod
        from backend.auth import get_current_user, _TOKEN_CACHE

        self.store.add_meal(
            MealLog(
                id="meal_export_a",
                title="Alpha Oats",
                meal_type="Breakfast",
                timestamp="8:00 AM",
                total_calories=300,
                items=[],
            ),
            user_id=self.user_a,
        )
        self.store.add_meal(
            MealLog(
                id="meal_export_b",
                title="Beta Steak",
                meal_type="Dinner",
                timestamp="8:00 PM",
                total_calories=650,
                items=[],
            ),
            user_id=self.user_b,
        )

        client = TestClient(main_mod.app)
        self.assertEqual(client.get("/api/user/export").status_code, 401)
        self.assertEqual(client.delete("/api/user/account").status_code, 401)

        privacy_resp = client.get("/privacy")
        self.assertEqual(privacy_resp.status_code, 200)
        self.assertIn("Privacy Policy", privacy_resp.text)

        orig_store = main_mod.data_store
        user_a_prof = self.store.get_user(self.user_a)
        _TOKEN_CACHE["sec12_tok_a"] = (user_a_prof, 9999999999.0)
        try:
            main_mod.data_store = self.store
            main_mod.app.dependency_overrides[get_current_user] = lambda: user_a_prof

            exp_resp = client.get("/api/user/export")
            self.assertEqual(exp_resp.status_code, 200)
            exp_data = exp_resp.json()
            self.assertEqual(exp_data["profile"]["id"], self.user_a)
            meal_ids = [m["id"] for m in exp_data["meals"]]
            self.assertIn("meal_export_a", meal_ids)
            self.assertNotIn("meal_export_b", meal_ids)

            del_resp = client.delete("/api/user/account")
            self.assertEqual(del_resp.status_code, 200)
            self.assertEqual(del_resp.json()["status"], "deleted")
            self.assertNotIn("sec12_tok_a", _TOKEN_CACHE)
            self.assertIsNone(self.store.get_user(self.user_a))
            self.assertEqual(len(self.store.get_all_meals(self.user_a)), 0)

            # User B must remain completely untouched
            self.assertIsNotNone(self.store.get_user(self.user_b))
            self.assertEqual(len(self.store.get_all_meals(self.user_b)), 1)
        finally:
            main_mod.data_store = orig_store
            main_mod.app.dependency_overrides.clear()
            _TOKEN_CACHE.pop("sec12_tok_a", None)

        landing_privacy = os.path.join(REPO_ROOT, "macroly-landing", "privacy.html")
        self.assertTrue(os.path.exists(landing_privacy))

    def test_aud010_android_deeplink_and_pkce_hardening(self):
        """AUD-010: Deep-link intent filter must specify host and app.js must validate callbacks and enforce PKCE."""
        manifest_path = os.path.join(REPO_ROOT, "android", "app", "src", "main", "AndroidManifest.xml")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest_xml = fh.read()
        self.assertIn('android:scheme="com.macroly.app"', manifest_xml)
        self.assertIn('android:host="auth-callback"', manifest_xml)

        app_js_path = os.path.join(REPO_ROOT, "frontend", "js", "app.js")
        with open(app_js_path, "r", encoding="utf-8") as fh:
            app_js = fh.read()
        self.assertIn('flowType: "pkce"', app_js)
        self.assertIn("isValidAuthCallbackUrl", app_js)
        self.assertNotIn('console.warn("setSession error:", err);', app_js)

    def test_aud002_elena_email_prefix_no_takeover(self):
        """AUD-002: Registering with an elena* email must not hijack ELENA_USER_ID."""
        from backend.database import ELENA_USER_ID
        self.store.get_or_create_user(ELENA_USER_ID, "elena@macroly.test", "Elena")
        other = self.store.get_or_create_user("attacker-uuid-123", "elena.attacker@gmail.com", "Attacker")
        self.assertEqual(other.id, "attacker-uuid-123")
        self.assertNotEqual(other.id, ELENA_USER_ID)

    def test_aud003_food_cache_poisoning_blocked(self):
        """AUD-003: Zero-qty rule parse and heuristic fallback must not poison shared food_cache."""
        from unittest.mock import patch
        from backend import smart_cache as sc_mod
        from backend.nutrition_service import nutrition_service

        with patch.object(self.ai, "_parse_with_groq", return_value=None), patch.object(
            nutrition_service, "_fetch_calorieninjas", return_value=None
        ):
            item = self.ai._parse_single_item("0 unlisted_audit_drink")
        self.assertIsNotNone(item)
        self.assertGreater(item.quantity, 0.0)
        # Heuristic fallback must not be saved to food_cache
        self.assertIsNone(sc_mod.smart_cache.lookup("unlisted_audit_drink"))

    def test_aud004_client_ip_extraction_and_endpoint_limits(self):
        """AUD-004: _extract_client_ip must skip trusted proxy hop instead of returning proxy IP."""
        from types import SimpleNamespace
        from fastapi.testclient import TestClient
        import backend.main as main_mod
        from backend.auth import get_current_user

        req_two_hops = SimpleNamespace(headers={"x-forwarded-for": "203.0.113.5, 10.0.0.1"}, client=SimpleNamespace(host="127.0.0.1"))
        self.assertEqual(main_mod._extract_client_ip(req_two_hops), "203.0.113.5")

        req_spoofed = SimpleNamespace(headers={"x-forwarded-for": "1.1.1.1, 203.0.113.5, 10.0.0.1"}, client=SimpleNamespace(host="127.0.0.1"))
        self.assertEqual(main_mod._extract_client_ip(req_spoofed), "203.0.113.5")

        client = TestClient(main_mod.app)
        user_prof = self.store.get_user(self.user_a)
        orig_store = main_mod.data_store
        orig_mut_limit = main_mod.MUTATION_RATE_LIMIT_USER
        try:
            main_mod.data_store = self.store
            main_mod._chat_rate_buckets.clear()
            main_mod.app.dependency_overrides[get_current_user] = lambda: user_prof
            for _ in range(10):
                self.assertEqual(client.get("/api/user/export").status_code, 200)
            self.assertEqual(client.get("/api/user/export").status_code, 429)
        finally:
            main_mod.MUTATION_RATE_LIMIT_USER = orig_mut_limit
            main_mod._chat_rate_buckets.clear()
            main_mod.data_store = orig_store
            main_mod.app.dependency_overrides.clear()

    def test_aud005_supabase_cdn_pinned_with_sri_and_strict_csp(self):
        """AUD-005: App index.html must pin exact Supabase JS version with SRI and CSP must omit unsafe-inline in script-src."""
        from fastapi.testclient import TestClient
        import backend.main as main_mod

        index_path = os.path.join(REPO_ROOT, "frontend", "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html_src = fh.read()
        self.assertIn("@supabase/supabase-js@2.120.0/dist/umd/supabase.min.js", html_src)
        self.assertIn("integrity=\"sha384-", html_src)
        self.assertNotIn("HealthKit", html_src)

        csp = TestClient(main_mod.app).get("/").headers.get("content-security-policy", "")
        script_src = [d.strip() for d in csp.split(";") if d.strip().startswith("script-src")][0]
        self.assertNotIn("'unsafe-inline'", script_src)

    def test_aud006_workout_clamped(self):
        """AUD-006: Rule-based workout logging must clamp huge durations and calories."""
        res = self.ai._handle_workout("ran for 999999999999 mins")
        self.assertLessEqual(res["duration_mins"], 1440)
        self.assertLessEqual(res["calories_burned"], 20000)

    def test_aud007_override_meal_returns_200_and_validates(self):
        """AUD-007/012: POST /api/meal/override must return 200 after update and reject invalid meal_type."""
        from fastapi.testclient import TestClient
        import backend.main as main_mod
        from backend.auth import get_current_user

        self.store.add_meal(
            MealLog(id="meal_ov_1", title="Plain Egg", meal_type="Breakfast", timestamp="8:00 AM", total_calories=72, items=[]),
            user_id=self.user_a,
        )
        orig_store = main_mod.data_store
        user_a_prof = self.store.get_user(self.user_a)
        user_b_prof = self.store.get_user(self.user_b)
        client = TestClient(main_mod.app)
        try:
            main_mod.data_store = self.store
            main_mod._chat_rate_buckets.clear()
            main_mod.app.dependency_overrides[get_current_user] = lambda: user_a_prof

            ok_resp = client.post("/api/meal/override", json={"meal_id": "meal_ov_1", "total_calories": 150, "meal_type": "Lunch"})
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.json()["meal"]["total_calories"], 150)

            bad_type = client.post("/api/meal/override", json={"meal_id": "meal_ov_1", "meal_type": "DROP TABLE"})
            self.assertEqual(bad_type.status_code, 422)

            main_mod.app.dependency_overrides[get_current_user] = lambda: user_b_prof
            idor_resp = client.post("/api/meal/override", json={"meal_id": "meal_ov_1", "total_calories": 1})
            self.assertEqual(idor_resp.status_code, 404)
        finally:
            main_mod._chat_rate_buckets.clear()
            main_mod.data_store = orig_store
            main_mod.app.dependency_overrides.clear()

    def test_aud008_account_deletion_blocks_resurrection(self):
        """AUD-008: Deleted user cannot silently resurrect profile via /api/dashboard or stale token."""
        from fastapi.testclient import TestClient
        import backend.main as main_mod
        import backend.database as db_mod
        from backend.auth import get_current_user, verify_supabase_token, _TOKEN_CACHE

        orig_main_store = main_mod.data_store
        orig_db_store = db_mod.data_store
        user_b_prof = self.store.get_user(self.user_b)
        client = TestClient(main_mod.app)
        try:
            main_mod.data_store = self.store
            db_mod.data_store = self.store
            main_mod._chat_rate_buckets.clear()
            _TOKEN_CACHE["stale_tok_b"] = (user_b_prof, 9999999999.0)
            main_mod.app.dependency_overrides[get_current_user] = lambda: user_b_prof

            self.assertEqual(client.delete("/api/user/account").status_code, 200)
            self.assertEqual(client.get("/api/dashboard").status_code, 401)
            self.assertTrue(self.store.is_token_revoked(self.user_b, 1700000000))
            _TOKEN_CACHE["stale_tok_b"] = (user_b_prof, 9999999999.0)
            with self.assertRaises(Exception):
                verify_supabase_token("stale_tok_b")
        finally:
            _TOKEN_CACHE.pop("stale_tok_b", None)
            main_mod._chat_rate_buckets.clear()
            main_mod.data_store = orig_main_store
            db_mod.data_store = orig_db_store
            main_mod.app.dependency_overrides.clear()

    def test_aud009_avatar_url_scheme_and_base64_validation(self):
        """AUD-009: UpdateAvatarRequest rejects javascript:/svg and allows valid https:// or raster data URIs >1024."""
        from pydantic import ValidationError
        from backend.models import UpdateAvatarRequest

        with self.assertRaises(ValidationError):
            UpdateAvatarRequest(avatar_url="javascript:alert(1)")
        with self.assertRaises(ValidationError):
            UpdateAvatarRequest(avatar_url="data:image/svg+xml;base64,PHN2Zz4=")
        with self.assertRaises(ValidationError):
            UpdateAvatarRequest(avatar_url="http://insecure.example/a.png")

        b64_ok = UpdateAvatarRequest(avatar_url="data:image/png;base64," + ("A" * 2048))
        self.assertTrue(b64_ok.avatar_url.startswith("data:image/png;base64,"))
        https_ok = UpdateAvatarRequest(avatar_url="https://example.com/avatar.jpg")
        self.assertEqual(https_ok.avatar_url, "https://example.com/avatar.jpg")

    def test_aud015_seed_elena_sqlite_row_safe(self):
        """AUD-015: _seed_elena works with sqlite3.Row cursor when ENABLE_DEMO_AUTH=true."""
        orig_demo = os.environ.get("ENABLE_DEMO_AUTH")
        try:
            os.environ["ENABLE_DEMO_AUTH"] = "true"
            conn = self.store.get_connection()
            self.store._seed_elena(conn.cursor(), is_pg=False)
            conn.commit()
            conn.close()
            self.assertIsNotNone(self.store.get_user("86759b8f-d1fd-4f9a-9e3d-a93bf143c10b"))
        finally:
            if orig_demo is None:
                os.environ.pop("ENABLE_DEMO_AUTH", None)
            else:
                os.environ["ENABLE_DEMO_AUTH"] = orig_demo

if __name__ == "__main__":
    unittest.main()

