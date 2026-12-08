"""Test riêng FnB cho App_Control (sync-control.py không ghi đè file này)."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from App_Billing.models import PaymentAttempt, SubscriptionRequest
from App_Tenant.models import SubscriptionPlan, Tenant

from .test_control_kit import BASE, SECRET, signed_get


@override_settings(CONTROL_HMAC_SECRET=SECRET)
class FnbAdapterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        today = timezone.localdate()
        User = get_user_model()
        cls.pro = SubscriptionPlan.objects.create(name="CTL Pro", slug="ctl-pro", price_monthly=199000, price_yearly=1990000, max_stores=3)
        cls.free = SubscriptionPlan.objects.create(name="CTL Free", slug="ctl-free")

        cls.paying = Tenant.objects.create(
            name="Shop Trả Phí", public_slug="ctl-paying", subscription_plan=cls.pro,
            subscription_starts_on=today - timedelta(days=10), subscription_ends_on=today + timedelta(days=5), max_stores=3,
        )
        owner = User.objects.create_user("ctl_owner", email="owner@ctl.test", password="x", role="MANAGER", tenant=cls.paying)
        owner.last_login = timezone.now()
        owner.save()
        User.objects.create_user("ctl_staff", password="x", role="STAFF", tenant=cls.paying)
        request = SubscriptionRequest.objects.create(
            account=cls.paying, requested_by=owner, reference="FNBCTL1", plan_key="ctl-pro", plan_name="CTL Pro",
            billing_cycle="month", kind="change", amount_vnd=199000, status="approved",
        )
        PaymentAttempt.objects.create(
            request=request, provider="sepay", provider_reference="T1", expected_amount_vnd=199000,
            received_amount_vnd=199000, status="succeeded", confirmed_at=timezone.now(),
        )

        cls.expired = Tenant.objects.create(
            name="Shop Hết Hạn", public_slug="ctl-expired", subscription_plan=cls.pro,
            subscription_starts_on=today - timedelta(days=60), subscription_ends_on=today - timedelta(days=1),
        )
        cls.free_tenant = Tenant.objects.create(name="Shop Miễn Phí", public_slug="ctl-freeshop", subscription_plan=cls.free)

    def setUp(self):
        cache.clear()

    def get(self, path):
        response = signed_get(self.client, BASE + path)
        self.assertEqual(response.status_code, 200, response.content[:500])
        return response.json()

    def test_health(self):
        self.assertEqual(self.get("health")["data"]["app"], "fnb")

    def test_stats_counts(self):
        data = self.get("stats")["data"]
        self.assertGreaterEqual(data["tenants_total"], 3)
        self.assertEqual(data["tenants_paying"], 1)
        self.assertEqual(data["tenants_expiring_7d"], 1)
        self.assertEqual(data["tenants_expired"], 1)
        self.assertEqual(data["mrr_vnd"], 199000)
        self.assertEqual(data["revenue_vnd"], 199000)
        self.assertEqual(data["payments_count"], 1)
        self.assertEqual(data["plan_distribution"]["ctl-pro"], 1)
        self.assertEqual(data["plan_distribution"]["(expired)"], 1)
        self.assertGreaterEqual(data["users_active_7d"], 1)

    def test_stats_excludes_demo_tenant(self):
        Tenant.objects.create(name="Demo", public_slug="demo", subscription_plan=self.pro)
        self.assertEqual(self.get("stats")["data"]["tenants_paying"], 1)

    def test_tenant_filters(self):
        codes = {t["code"] for t in self.get("tenants?status=paying")["data"]}
        self.assertEqual(codes, {"ctl-paying"})
        codes = {t["code"] for t in self.get("tenants?status=expired")["data"]}
        self.assertEqual(codes, {"ctl-expired"})
        codes = {t["code"] for t in self.get("tenants?q=owner@ctl")["data"]}
        self.assertEqual(codes, {"ctl-paying"})
        codes = {t["code"] for t in self.get("tenants?plan=ctl-free")["data"]}
        self.assertEqual(codes, {"ctl-freeshop"})
        self.assertEqual(signed_get(self.client, BASE + "tenants?status=bogus").status_code, 400)

    def test_tenant_detail(self):
        data = self.get(f"tenants/{self.paying.pk}")["data"]
        self.assertEqual(data["owner"]["email"], "owner@ctl.test")
        self.assertEqual(data["subscription"]["plan"], "ctl-pro")
        self.assertEqual(data["usage"]["staff_users"]["used"], 1)
        self.assertEqual(data["usage"]["stores"]["limit"], 3)
        self.assertEqual(data["payments"][0]["paid_amount_vnd"], 199000)
        self.assertEqual(len(data["members"]), 2)

    def test_users(self):
        body = self.get(f"users?tenant={self.paying.pk}")
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["data"][0]["tenants"][0]["code"], "ctl-paying")

    def test_plans_schema(self):
        body = self.get("plans")
        names = {f["name"] for f in body["schema"]}
        self.assertTrue({"price_monthly", "max_stores", "feature_qr_order"} <= names)
        pro = next(p for p in body["data"] if p["key"] == "ctl-pro")
        self.assertEqual(pro["values"]["price_monthly"], 199000)

    def test_payments(self):
        rows = self.get("payments")["data"]
        self.assertEqual([r["reference"] for r in rows], ["FNBCTL1"])
        self.assertEqual(rows[0]["tenant_code"], "ctl-paying")

    def test_demo_reset_at(self):
        from App_Control.adapter import Adapter

        from django.conf import settings

        self.assertIsNone(Adapter().demo_reset_at())
        demo = Tenant.objects.create(name="Demo", public_slug=settings.DEMO_TENANT_SLUG, subscription_plan=self.pro)
        self.assertEqual(Adapter().demo_reset_at(), demo.created_at)
