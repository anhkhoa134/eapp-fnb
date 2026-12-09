"""Lớp adapter: mỗi app viết App_Control/adapter.py kế thừa BaseAdapter, ánh xạ sang model của app."""
from datetime import date, datetime
from decimal import Decimal
from importlib import import_module

from django.conf import settings
from django.utils import timezone


class NotSupported(Exception):
    """App không có dữ liệu cho endpoint này (vd. không có form liên hệ, không có gói): trả 404 not_supported."""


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

    # ---- Tự kiểm cấu hình (selfcheck, từ kit 1.2.0) ----
    def demo_reset_at(self):
        """Lúc reset demo thành công gần nhất (datetime có múi giờ) hoặc None nếu app không đo được.

        Thường suy ra từ dữ liệu mà lệnh reset tạo lại, vd. date_joined của tài khoản demo hoặc created_at của tenant demo.
        """
        return None

    def extra_checks(self):
        """Mục selfcheck riêng của app hoặc ghi đè mục chung: {khoá: {"ok": True | False | None, "detail": str}}."""
        return {}

    # ---- Liên hệ từ form tư vấn / landing page (tuỳ chọn, từ kit 1.1.0) ----
    def contacts_queryset(self, q="", date_from=None, date_to=None):
        """Liên hệ mới nhất trước, lọc theo ngày gửi (date_from..date_to, gồm hai đầu) và từ khoá q."""
        raise NotSupported

    def serialize_contact(self, contact):
        """Dict gồm: id, created_at, source, name, phone, email, interest, message, page (chuỗi rỗng nếu không có)."""
        raise NotImplementedError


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
