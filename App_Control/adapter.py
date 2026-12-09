"""Adapter App_Control cho eApp FnB (viết riêng, sync-control.py không ghi đè file này).

Tenant = App_Tenant.Tenant (mã = public_slug), gói = Tenant.subscription_plan (+ subscription_starts_on / subscription_ends_on);
giới hạn thực tế nằm trên Tenant (max_*), gói chỉ là giá trị gợi ý khi gán.
user = App_Accounts.User (FK tenant, role MANAGER/STAFF/KITCHEN); thanh toán = App_Billing.PaymentAttempt đã xác nhận.
Tenant demo (settings.DEMO_TENANT_SLUG) không tính vào số liệu.
"""
from collections import Counter, defaultdict
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from django.utils import timezone

from App_Billing.models import PaymentAttempt, SubscriptionRequest
from App_Control.base import BaseAdapter
from App_Tenant.models import SubscriptionPlan, Tenant

PLAN = "subscription_plan"
STARTS = "subscription_starts_on"
ENDS = "subscription_ends_on"
DEMO_TENANT_SLUG = getattr(settings, "DEMO_TENANT_SLUG", "demo")


def _paid_plan_q(prefix=f"{PLAN}__"):
    return Q(**{f"{prefix}price_monthly__gt": 0}) | Q(**{f"{prefix}price_yearly__gt": 0}) | Q(**{f"{prefix}is_contact_price": True})


def _monthly_price(plan):
    if plan.price_monthly:
        return int(plan.price_monthly)
    return round(int(plan.price_yearly or 0) / 12)


class Adapter(BaseAdapter):
    app_code = "fnb"
    app_name = "eApp FnB"

    plan_model = SubscriptionPlan
    plan_fields = [
        ("name", "info"),
        ("slug", "info"),
        ("tagline", "info"),
        ("highlight", "info"),
        ("sort_order", "info"),
        ("price_monthly", "price"),
        ("price_yearly", "price"),
        ("is_contact_price", "price"),
        ("max_stores", "limit"),
        ("max_staff_users", "limit"),
        ("max_dining_tables", "limit"),
        ("max_products", "limit"),
        ("feature_customer", "feature"),
        ("feature_promotion", "feature"),
        ("feature_qr_order", "feature"),
        ("feature_kitchen", "feature"),
        ("feature_shift", "feature"),
        ("feature_recipe", "feature"),
        ("is_default", "status"),
    ]

    def plans_queryset(self):
        return SubscriptionPlan.objects.order_by("sort_order", "price_yearly", "pk")

    # ---- Tenant ----
    @staticmethod
    def _paying_q(today):
        return (
            _paid_plan_q()
            & (Q(**{f"{STARTS}__isnull": True}) | Q(**{f"{STARTS}__lte": today}))
            & (Q(**{f"{ENDS}__isnull": True}) | Q(**{f"{ENDS}__gte": today}))
        )

    def tenants_queryset(self, q="", plan="", status=""):
        qs = (
            Tenant.objects.select_related(PLAN)
            .annotate(members_count=Count("users", filter=Q(users__is_active=True)))
            .order_by("-created_at", "-pk")
        )
        if q:
            qs = qs.filter(
                Q(name__icontains=q) | Q(public_slug__icontains=q) | Q(users__email__icontains=q) | Q(users__username__icontains=q)
            ).distinct()
        if plan:
            qs = qs.filter(**{f"{PLAN}__slug": plan})
        today = timezone.localdate()
        if status == "active":
            qs = qs.filter(is_active=True)
        elif status == "inactive":
            qs = qs.filter(is_active=False)
        elif status == "paying":
            qs = qs.filter(self._paying_q(today))
        elif status == "expired":
            qs = qs.filter(_paid_plan_q(), **{f"{ENDS}__lt": today})
        elif status == "demo":
            qs = qs.filter(public_slug=DEMO_TENANT_SLUG)
        elif status:
            raise ValueError("status must be one of: active, inactive, paying, expired, demo")
        return qs

    def _subscription(self, tenant):
        plan = getattr(tenant, PLAN)
        if plan is None:
            return None
        today = timezone.localdate()
        starts, ends = getattr(tenant, STARTS), getattr(tenant, ENDS)
        expired = ends is not None and ends < today
        return {
            "plan": plan.slug,
            "plan_name": plan.name,
            "is_paid_plan": bool(plan.price_monthly or plan.price_yearly or plan.is_contact_price),
            "status": "expired" if expired else ("scheduled" if starts and starts > today else "active"),
            "effective_status": "expired" if expired else "active",
            "starts_on": starts,
            "expires_on": ends,
        }

    def serialize_tenant(self, tenant, detail=False):
        User = get_user_model()
        owner = User.objects.filter(tenant=tenant, role=User.Role.MANAGER).first()
        data = {
            "id": tenant.pk,
            "code": tenant.public_slug,
            "name": tenant.name,
            "is_active": tenant.is_active,
            "is_demo": tenant.public_slug == DEMO_TENANT_SLUG,
            "created_at": tenant.created_at,
            "owner": {"id": owner.pk, "username": owner.username, "email": owner.email} if owner else None,
            "members_count": getattr(tenant, "members_count", None),
            "subscription": self._subscription(tenant),
        }
        if data["members_count"] is None:
            data["members_count"] = tenant.users.filter(is_active=True).count()
        if detail:
            from App_Catalog.models import Product

            members = list(tenant.users.order_by("pk"))
            data["members"] = [
                {
                    "user_id": u.pk,
                    "username": u.username,
                    "email": u.email,
                    "full_name": u.get_full_name(),
                    "role": u.role,
                    "is_active": u.is_active,
                    "last_login": u.last_login,
                }
                for u in members
            ]
            data["usage"] = {
                "stores": {"used": tenant.stores.filter(is_active=True).count(), "limit": tenant.max_stores},
                "staff_users": {
                    "used": sum(1 for u in members if u.is_active and u.role in User.EMPLOYEE_ROLES),
                    "limit": tenant.max_staff_users,
                },
                "dining_tables": {"used": tenant.dining_table_count(), "limit": tenant.max_dining_tables},
                "products": {"used": Product.objects.filter(tenant=tenant).count(), "limit": tenant.max_products},
            }
            data["payments"] = [
                self._serialize_request(r)
                for r in SubscriptionRequest.objects.filter(account=tenant).prefetch_related("payments").order_by("-created_at")[:20]
            ]
        return data

    # ---- User ----
    def users_queryset(self, q="", tenant_id=""):
        qs = get_user_model().objects.select_related("tenant").order_by("-date_joined", "-pk")
        if q:
            qs = qs.filter(
                Q(username__icontains=q) | Q(email__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q)
            )
        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        return qs

    def serialize_user(self, user):
        return {
            "id": user.pk,
            "username": user.username,
            "email": user.email,
            "full_name": user.get_full_name(),
            "is_active": user.is_active,
            "is_staff": user.is_staff,
            "date_joined": user.date_joined,
            "last_login": user.last_login,
            "tenants": [{"id": user.tenant_id, "code": user.tenant.public_slug, "role": user.role, "is_active": user.is_active}]
            if user.tenant_id
            else [],
        }

    # ---- Số liệu ----
    def stats(self, date_from, date_to):
        today = timezone.localdate()
        now = timezone.now()
        tenants = Tenant.objects.exclude(public_slug=DEMO_TENANT_SLUG)
        real_users = get_user_model().objects.filter(tenant__in=tenants)
        paying = tenants.filter(self._paying_q(today)).select_related(PLAN)
        paid = tenants.filter(_paid_plan_q())

        distribution = Counter()
        for tenant in tenants.select_related(PLAN):
            plan = getattr(tenant, PLAN)
            ends = getattr(tenant, ENDS)
            if plan is None:
                distribution["(no-plan)"] += 1
            elif ends is not None and ends < today:
                distribution["(expired)"] += 1  # hết hạn → app dùng gói mặc định
            else:
                distribution[plan.slug] += 1

        payments = self._paid_attempts(date_from, date_to).filter(request__account__in=tenants)
        by_day = defaultdict(int)
        revenue = 0
        for confirmed_at, amount in payments.values_list("confirmed_at", "received_amount_vnd"):
            by_day[timezone.localtime(confirmed_at).date().isoformat()] += amount or 0
            revenue += amount or 0

        return {
            "tenants_total": tenants.count(),
            "tenants_active": tenants.filter(is_active=True).count(),
            "tenants_new": tenants.filter(created_at__date__gte=date_from, created_at__date__lte=date_to).count(),
            "tenants_paying": paying.count(),
            "tenants_expiring_7d": paid.filter(**{f"{ENDS}__gte": today, f"{ENDS}__lte": today + timedelta(days=7)}).count(),
            "tenants_expired": paid.filter(**{f"{ENDS}__lt": today}).count(),
            "users_total": real_users.count(),
            "users_new": real_users.filter(date_joined__date__gte=date_from, date_joined__date__lte=date_to).count(),
            "users_active_7d": real_users.filter(last_login__gte=now - timedelta(days=7)).count(),
            "users_active_30d": real_users.filter(last_login__gte=now - timedelta(days=30)).count(),
            "plan_distribution": dict(distribution),
            "mrr_vnd": sum(_monthly_price(getattr(t, PLAN)) for t in paying),
            "revenue_vnd": revenue,
            "payments_count": payments.count(),
            "revenue_by_day": dict(sorted(by_day.items())),
            "extra": {
                "plan_requests_pending": SubscriptionRequest.objects.filter(account__in=tenants, status="pending").count(),
                "stores_active": tenants.aggregate(n=Count("stores", filter=Q(stores__is_active=True)))["n"] or 0,
            },
        }

    # ---- Thanh toán ----
    @staticmethod
    def _paid_attempts(date_from, date_to):
        return PaymentAttempt.objects.filter(
            status=PaymentAttempt.Status.SUCCEEDED,
            confirmed_at__isnull=False,
            confirmed_at__date__gte=date_from,
            confirmed_at__date__lte=date_to,
        )

    @staticmethod
    def _serialize_request(r):
        paid = next((p for p in r.payments.all() if p.status == PaymentAttempt.Status.SUCCEEDED), None)
        return {
            "id": str(r.pk),
            "reference": r.reference,
            "tenant_id": r.account_id,
            "plan": r.plan_key,
            "months": r.months,
            "status": r.status,
            "amount_vnd": r.amount_vnd,
            "paid_amount_vnd": paid.received_amount_vnd if paid else None,
            "provider": paid.provider if paid else None,
            "created_at": r.created_at,
            "paid_at": paid.confirmed_at if paid else None,
        }

    def payments(self, date_from, date_to):
        qs = (
            SubscriptionRequest.objects.select_related("account")
            .prefetch_related("payments")
            .filter(
                Q(created_at__date__gte=date_from, created_at__date__lte=date_to)
                | Q(payments__confirmed_at__date__gte=date_from, payments__confirmed_at__date__lte=date_to)
            )
            .exclude(account__public_slug=DEMO_TENANT_SLUG)
            .distinct()
            .order_by("-created_at")
        )
        return [{**self._serialize_request(r), "tenant_code": r.account.public_slug} for r in qs[:1000]]

    def demo_reset_at(self):
        # selfcheck (kit 1.2.0): the reset command recreates demo data, so Tenant(public_slug=DEMO_TENANT_SLUG).created_at
        # is the time of the last successful reset (same marker as --older-than-days).
        tenant = Tenant.objects.filter(public_slug=settings.DEMO_TENANT_SLUG).first()
        return tenant.created_at if tenant else None

    def extra_health(self):
        return {"tenants": Tenant.objects.count()}
