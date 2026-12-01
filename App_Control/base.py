"""Lớp adapter: mỗi app viết App_Control/adapter.py kế thừa BaseAdapter, ánh xạ sang model của app."""
from datetime import date, datetime
from decimal import Decimal
from importlib import import_module

from django.conf import settings
from django.utils import timezone


class BaseAdapter:
    app_code = ""  # "erp", "pos"...
    app_name = ""

    # ---- Gói ----
    plan_model = None
    # [(tên trường, nhóm, {ghi đè mô tả})]; nhóm: info | price | limit | feature | status
    plan_fields = []

    def plans_queryset(self):
        return self.plan_model.objects.all()

    def plan_key(self, plan):
        return getattr(plan, "slug", None) or getattr(plan, "code", None) or str(plan.pk)

    # ---- Tenant ----
    def tenants_queryset(self, q="", plan="", status=""):
        raise NotImplementedError

    def serialize_tenant(self, tenant, detail=False):
        raise NotImplementedError

    def get_tenant(self, tenant_id):
        return self.tenants_queryset().get(pk=tenant_id)

    # ---- User ----
    def users_queryset(self, q="", tenant_id=""):
        raise NotImplementedError

    def serialize_user(self, user):
        raise NotImplementedError

    # ---- Số liệu, thanh toán ----
    def stats(self, date_from, date_to):
        raise NotImplementedError

    def payments(self, date_from, date_to):
        raise NotImplementedError

    def extra_health(self):
        return {}


def get_adapter():
    path = getattr(settings, "CONTROL_ADAPTER", "App_Control.adapter.Adapter")
    module_name, class_name = path.rsplit(".", 1)
    return getattr(import_module(module_name), class_name)()


def jsonable(value):
    """Chuyển giá trị model sang JSON: Decimal nguyên → int, ngày → ISO."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else str(value)
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            return value.isoformat()
        return timezone.localtime(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    return value
