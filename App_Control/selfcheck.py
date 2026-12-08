"""Endpoint selfcheck (kit 1.2.0): app tự báo cấu hình của chính nó cho eapp-hub, để trang Checklist tự tính cột.

Chỉ trả có / không và vài chi tiết không bí mật (tên máy SMTP, địa chỉ gửi, ngày chạy). Không bao giờ trả giá trị
khoá, DSN, mật khẩu. Mỗi mục: {"ok": True | False | None, "detail": str}; None = không biết (app không có cách đo).

Mục chung (khoá cố định, hub dựa vào tên này):
  sentry            SENTRY_DSN có / sentry_sdk đang bật
  smtp              EMAIL_BACKEND là SMTP và có EMAIL_HOST + tài khoản
  email_activation  SIGNUP_REQUIRE_EMAIL_VERIFICATION, hoặc ACCOUNT_EMAIL_VERIFICATION của allauth
  password_reset    có URL quên mật khẩu (tên URL thường gặp)
  google_login      allauth Google trong INSTALLED_APPS và có SocialApp Google (hoặc APP trong settings)
  demo_mode         DEMO_MODE
  demo_reset        lần reset demo gần nhất ≤ 4 ngày (adapter.demo_reset_at())
  sepay             SEPAY_WEBHOOK_HMAC_SECRET + SEPAY_BANK_ACCOUNT
  pwa               có static eapp-pwa/eapp-pwa.js (chi tiết: 12 ký tự đầu sha256 để so bản)
  web_push          VAPID_PUBLIC_KEY + VAPID_PRIVATE_KEY (hoặc WEBPUSH_SETTINGS)
Adapter thêm / ghi đè mục bằng extra_checks(). Thông báo viết ASCII (xem README, kiểm tra i18n của ERP).
"""
import hashlib
import os
import platform
from datetime import timedelta

import django
from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

DEMO_RESET_MAX_AGE = timedelta(days=4)  # reset-demo chạy mỗi ngày với --older-than-days 2.5 → mốc cũ tới ~3 ngày là bình thường
SMTP_BACKENDS = {"django.core.mail.backends.smtp.EmailBackend", "djcelery_email.backends.CeleryEmailBackend"}
PASSWORD_RESET_URLS = ("password_reset", "account_reset_password", "accounts:password_reset", "App_Accounts:password_reset",
                       "App_Account:password_reset", "auth:password_reset", "users:password_reset",
                       "password-reset-request", "App_home:password-reset-request")


def item(ok, detail=""):
    return {"ok": ok, "detail": str(detail)[:200]}


def _setting(name, default=None):
    value = getattr(settings, name, None)
    return os.environ.get(name, default) if value is None else value


def _truthy(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def check_sentry():
    try:
        import sentry_sdk

        client = sentry_sdk.get_client() if hasattr(sentry_sdk, "get_client") else sentry_sdk.Hub.current.client
        active = client.is_active() if hasattr(client, "is_active") else bool(getattr(client, "dsn", None))
        if client is not None and active:
            return item(True, "sentry_sdk active")
    except Exception:  # sentry_sdk không cài hoặc bản cũ: dựa vào setting
        pass
    return item(bool(_setting("SENTRY_DSN", "")), "SENTRY_DSN set" if _setting("SENTRY_DSN", "") else "no SENTRY_DSN")


def check_smtp():
    backend = getattr(settings, "EMAIL_BACKEND", "")
    host = getattr(settings, "EMAIL_HOST", "")
    if backend not in SMTP_BACKENDS:
        return item(False, "backend " + (".".join(backend.split(".")[-2:]) or "none"))
    if not host or host == "localhost" or not getattr(settings, "EMAIL_HOST_USER", ""):
        return item(False, "smtp without host/user")
    return item(True, f"{host}, from {getattr(settings, 'DEFAULT_FROM_EMAIL', '')}")


def check_email_activation():
    if hasattr(settings, "SIGNUP_REQUIRE_EMAIL_VERIFICATION"):
        on = _truthy(settings.SIGNUP_REQUIRE_EMAIL_VERIFICATION)
        return item(on, f"SIGNUP_REQUIRE_EMAIL_VERIFICATION={int(on)}")
    mode = getattr(settings, "ACCOUNT_EMAIL_VERIFICATION", None)
    if mode is not None:
        return item(mode in ("mandatory", "optional"), f"ACCOUNT_EMAIL_VERIFICATION={mode}")
    return item(None, "unknown")


def check_password_reset():
    for name in PASSWORD_RESET_URLS:
        try:
            return item(True, reverse(name))
        except NoReverseMatch:
            continue
    return item(None, "no known password reset url name")


def check_google_login():
    if "allauth.socialaccount.providers.google" not in settings.INSTALLED_APPS:
        return item(False, "google provider not installed")
    configured = (getattr(settings, "SOCIALACCOUNT_PROVIDERS", {}).get("google") or {}).get("APP")
    if configured and configured.get("client_id"):
        return item(True, "client_id in settings")
    try:
        from allauth.socialaccount.models import SocialApp

        exists = SocialApp.objects.filter(provider="google").exclude(client_id="").exists()
    except Exception as exc:
        return item(None, type(exc).__name__)
    return item(exists, "SocialApp google" if exists else "provider installed, no SocialApp")


def check_demo_reset(adapter):
    try:
        last = adapter.demo_reset_at()
    except Exception as exc:
        return item(None, type(exc).__name__)
    if last is None:
        return item(None, "adapter has no demo_reset_at")
    age = timezone.now() - last
    return {**item(age <= DEMO_RESET_MAX_AGE, f"last reset {timezone.localtime(last):%Y-%m-%d %H:%M}"), "at": last.isoformat()}


def check_sepay():
    secret, account = _setting("SEPAY_WEBHOOK_HMAC_SECRET", ""), _setting("SEPAY_BANK_ACCOUNT", "")
    if secret and account:
        return item(True, "webhook secret + bank account set")
    return item(False, "missing " + ", ".join(n for n, v in (("webhook secret", secret), ("bank account", account)) if not v))


def check_pwa():
    from django.contrib.staticfiles import finders

    path = finders.find("eapp-pwa/eapp-pwa.js")
    if not path:
        return item(False, "eapp-pwa/eapp-pwa.js not found")
    with open(path, "rb") as fh:
        return item(True, "sha256 " + hashlib.sha256(fh.read()).hexdigest()[:12])


def check_web_push():
    if _setting("VAPID_PUBLIC_KEY", "") and _setting("VAPID_PRIVATE_KEY", ""):
        return item(True, "VAPID keys set")
    if getattr(settings, "WEBPUSH_SETTINGS", None):
        return item(True, "WEBPUSH_SETTINGS")
    return item(False, "no VAPID keys")


CHECKS = {
    "sentry": check_sentry,
    "smtp": check_smtp,
    "email_activation": check_email_activation,
    "password_reset": check_password_reset,
    "google_login": check_google_login,
    "demo_mode": lambda: item(_truthy(_setting("DEMO_MODE", False)), "DEMO_MODE"),
    "sepay": check_sepay,
    "pwa": check_pwa,
    "web_push": check_web_push,
}


def pending_migrations():
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    return len(executor.migration_plan(executor.loader.graph.leaf_nodes()))


def run(adapter):
    """Kết quả selfcheck. Một mục lỗi không làm hỏng các mục khác (ok=None, detail = tên lỗi)."""
    checks = {}
    for key, func in CHECKS.items():
        try:
            checks[key] = func()
        except Exception as exc:
            checks[key] = item(None, type(exc).__name__)
    checks["demo_reset"] = check_demo_reset(adapter)
    for key, value in (adapter.extra_checks() or {}).items():
        checks[key] = value if isinstance(value, dict) else item(value)
    try:
        pending = pending_migrations()
    except Exception as exc:
        pending = None
        checks["migrations"] = item(None, type(exc).__name__)
    return {
        "runtime": {
            "python": platform.python_version(),
            "django": django.get_version(),
            "commit": (os.environ.get("SOURCE_COMMIT") or os.environ.get("GIT_COMMIT") or "")[:40],
            "debug": bool(settings.DEBUG),
            "pending_migrations": pending,
        },
        "checks": checks,
    }
