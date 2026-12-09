"""Test chung của App_Control (bản gốc Shared-Control). Chạy trên adapter thật của app với DB test.

Dữ liệu riêng của từng app kiểm trong App_Control/test_adapter.py.
"""
import json
import time

from django.core.cache import cache
from django.test import TestCase, override_settings

from . import KIT_VERSION, signing
from .base import get_adapter

SECRET = "test-secret-0123456789abcdef"
BASE = "/internal/control/v1/"


def signed_get(client, path, secret=SECRET, **sign_kwargs):
    headers = signing.sign(secret, "GET", path, b"", **sign_kwargs)
    return client.get(path, headers=headers)


@override_settings(CONTROL_HMAC_SECRET=SECRET)
class ControlAuthTests(TestCase):
    def setUp(self):
        cache.clear()

    @override_settings(CONTROL_HMAC_SECRET="")
    def test_disabled_without_secret(self):
        self.assertEqual(signed_get(self.client, BASE + "health").status_code, 404)

    def test_missing_headers(self):
        response = self.client.get(BASE + "health")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "missing_headers")

    def test_bad_signature(self):
        response = signed_get(self.client, BASE + "health", secret="other-secret")
        self.assertEqual(response.json()["error"], "bad_signature")

    def test_signature_bound_to_query(self):
        headers = signing.sign(SECRET, "GET", BASE + "tenants?page=1")
        response = self.client.get(BASE + "tenants?page=2", headers=headers)
        self.assertEqual(response.status_code, 401)

    def test_stale_timestamp(self):
        response = signed_get(self.client, BASE + "health", timestamp=time.time() - 120)
        self.assertEqual(response.json()["error"], "stale_timestamp")

    def test_replayed_nonce(self):
        headers = signing.sign(SECRET, "GET", BASE + "health")
        self.assertEqual(self.client.get(BASE + "health", headers=headers).status_code, 200)
        response = self.client.get(BASE + "health", headers=headers)
        self.assertEqual(response.json()["error"], "replayed_nonce")

    def test_post_not_allowed(self):
        headers = signing.sign(SECRET, "POST", BASE + "health")
        self.assertEqual(self.client.post(BASE + "health", headers=headers).status_code, 405)

    @override_settings(CONTROL_HMAC_SECRET="new-secret-0123456789, " + SECRET)
    def test_key_rotation_accepts_old_and_new(self):
        self.assertEqual(signed_get(self.client, BASE + "health").status_code, 200)
        self.assertEqual(signed_get(self.client, BASE + "health", secret="new-secret-0123456789").status_code, 200)


@override_settings(CONTROL_HMAC_SECRET=SECRET)
class ControlEndpointShapeTests(TestCase):
    def setUp(self):
        cache.clear()

    def get_ok(self, path):
        response = signed_get(self.client, BASE + path)
        self.assertEqual(response.status_code, 200, response.content[:500])
        body = response.json()
        self.assertTrue(body["ok"])
        return body

    def test_health(self):
        data = self.get_ok("health")["data"]
        self.assertTrue(data["app"])
        self.assertIn("kit_version", data)

    def test_stats(self):
        body = self.get_ok("stats?from=2026-01-01&to=2026-01-31")
        self.assertEqual(body["from"], "2026-01-01")
        for key in ("tenants_total", "tenants_paying", "users_total", "plan_distribution", "revenue_vnd"):
            self.assertIn(key, body["data"])

    def test_stats_rejects_bad_range(self):
        response = signed_get(self.client, BASE + "stats?from=2026-02-01&to=2026-01-01")
        self.assertEqual(response.status_code, 400)

    def test_lists_paginate(self):
        for path in ("tenants?page=1&page_size=5", "users?page_size=5"):
            body = self.get_ok(path)
            self.assertEqual(body["page_size"], 5)
            self.assertIn("total", body)
            self.assertIsInstance(body["data"], list)

    def test_plans_schema(self):
        body = self.get_ok("plans")
        names = {item["name"] for item in body["schema"]}
        if get_adapter().plan_model is None:  # app không bán gói (vd. eapp.vn)
            self.assertEqual(body, {"ok": True, "schema": [], "data": []})
            return
        self.assertTrue(names)
        for item in body["schema"]:
            self.assertIn(item["group"], {"info", "price", "limit", "feature", "status"})
        for plan in body["data"]:
            self.assertEqual(set(plan["values"]), names)

    def test_payments(self):
        self.assertIsInstance(self.get_ok("payments")["data"], list)

    def test_contacts_optional(self):
        response = signed_get(self.client, BASE + "contacts?page_size=5")
        if response.status_code == 404:
            self.assertEqual(response.json()["error"], "not_supported")
            return
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["page_size"], 5)
        self.assertIsInstance(body["data"], list)
        for contact in body["data"]:
            for key in ("id", "created_at", "source", "name", "phone", "email", "interest", "message", "page"):
                self.assertIn(key, contact)

    def test_unknown_tenant(self):
        self.assertEqual(signed_get(self.client, BASE + "tenants/999999999").status_code, 404)

    def test_selfcheck(self):
        data = self.get_ok("selfcheck")["data"]
        self.assertEqual(data["kit_version"], KIT_VERSION)
        for key in ("python", "django", "commit", "debug", "pending_migrations"):
            self.assertIn(key, data["runtime"])
        for key in ("sentry", "smtp", "email_activation", "password_reset", "google_login", "demo_mode", "demo_reset",
                    "sepay", "pwa", "web_push"):
            self.assertIn(key, data["checks"])
        for value in data["checks"].values():
            self.assertIn(value["ok"], (True, False, None))
            self.assertIsInstance(value["detail"], str)

    @override_settings(SENTRY_DSN="https://public@sentry.example/1", SEPAY_WEBHOOK_HMAC_SECRET="sepay-secret-xyz",
                       SEPAY_BANK_ACCOUNT="123456789", EMAIL_HOST_PASSWORD="smtp-password-xyz")
    def test_selfcheck_never_returns_secret_values(self):
        raw = signed_get(self.client, BASE + "selfcheck").content.decode()
        for secret in ("public@sentry.example", "sepay-secret-xyz", "123456789", "smtp-password-xyz", SECRET):
            self.assertNotIn(secret, raw)
        checks = json.loads(raw)["data"]["checks"]
        self.assertTrue(checks["sepay"]["ok"])
