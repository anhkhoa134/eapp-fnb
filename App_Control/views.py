"""API nội bộ /internal/control/v1/ cho eapp-hub. v1 chỉ đọc (GET). selfcheck từ kit 1.2.0.

- Tắt hẳn (404) khi CONTROL_HMAC_SECRET trống. Nhiều khoá cách nhau dấu phẩy để đổi khoá.
- Mỗi request phải ký HMAC (signing.py), lệch giờ ≤ 60 giây, nonce không dùng lại (cache).
"""
import functools
import logging
from datetime import date, timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.paginator import EmptyPage, Paginator
from django.http import Http404, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import KIT_VERSION, selfcheck as selfcheck_module, signing
from .base import NotSupported, get_adapter, jsonable
from .schema import plan_schema, plan_values

logger = logging.getLogger("App_Control")
MAX_PAGE_SIZE = 100
MAX_RANGE_DAYS = 400


def _secrets():
    raw = getattr(settings, "CONTROL_HMAC_SECRET", "") or ""
    return [s.strip() for s in raw.split(",") if s.strip()]


def _error(code, status):
    return JsonResponse({"ok": False, "error": code}, status=status)


def control_view(view):
    @csrf_exempt
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        secrets_list = _secrets()
        if not secrets_list:
            raise Http404
        if request.method != "GET":
            return _error("method_not_allowed", 405)
        meta = request.headers
        nonce = meta.get(signing.HEADER_NONCE, "")
        problem = signing.verify(
            secrets_list,
            request.method,
            request.get_full_path(),
            request.body,
            meta.get(signing.HEADER_TIMESTAMP),
            nonce,
            meta.get(signing.HEADER_SIGNATURE),
        )
        if problem:
            logger.warning("App_Control rejected %s %s: %s", request.method, request.path, problem)
            return _error(problem, 401)
        if not cache.add(f"app_control:nonce:{nonce}", 1, signing.MAX_SKEW_SECONDS * 2 + 5):
            return _error("replayed_nonce", 401)
        request.hub_actor = meta.get(signing.HEADER_ACTOR, "")[:254]
        try:
            return JsonResponse({"ok": True, **view(request, get_adapter(), *args, **kwargs)})
        except (ValueError, ValidationError) as exc:
            return JsonResponse({"ok": False, "error": "bad_request", "detail": str(exc)}, status=400)
        except ObjectDoesNotExist:
            return _error("not_found", 404)
        except NotSupported:
            return _error("not_supported", 404)

    return wrapper


def _date_range(request):
    today = timezone.localdate()
    date_to = date.fromisoformat(request.GET["to"]) if request.GET.get("to") else today
    date_from = date.fromisoformat(request.GET["from"]) if request.GET.get("from") else date_to - timedelta(days=29)
    if date_from > date_to:
        raise ValueError("from > to")
    if (date_to - date_from).days > MAX_RANGE_DAYS:
        raise ValueError(f"date range is limited to {MAX_RANGE_DAYS} days")
    return date_from, date_to


def _paginate(request, queryset, serialize):
    try:
        page_size = min(max(int(request.GET.get("page_size", 50)), 1), MAX_PAGE_SIZE)
        page_number = max(int(request.GET.get("page", 1)), 1)
    except ValueError:
        raise ValueError("page and page_size must be integers")
    paginator = Paginator(queryset, page_size)
    try:
        page = paginator.page(page_number)
    except EmptyPage:
        return {"data": [], "page": page_number, "page_size": page_size, "total": paginator.count}
    return {
        "data": [jsonable(serialize(obj)) for obj in page.object_list],
        "page": page_number,
        "page_size": page_size,
        "total": paginator.count,
    }


@control_view
def health(request, adapter):
    return {
        "data": {
            "app": adapter.app_code,
            "name": adapter.app_name,
            "kit_version": KIT_VERSION,
            "server_time": timezone.now().isoformat(),
            **jsonable(adapter.extra_health()),
        }
    }


@control_view
def stats(request, adapter):
    date_from, date_to = _date_range(request)
    return {"data": jsonable(adapter.stats(date_from, date_to)), "from": date_from.isoformat(), "to": date_to.isoformat()}


@control_view
def tenants(request, adapter):
    qs = adapter.tenants_queryset(
        q=request.GET.get("q", "").strip(),
        plan=request.GET.get("plan", "").strip(),
        status=request.GET.get("status", "").strip(),
    )
    return _paginate(request, qs, adapter.serialize_tenant)


@control_view
def tenant_detail(request, adapter, tenant_id):
    return {"data": jsonable(adapter.serialize_tenant(adapter.get_tenant(tenant_id), detail=True))}


@control_view
def users(request, adapter):
    qs = adapter.users_queryset(q=request.GET.get("q", "").strip(), tenant_id=request.GET.get("tenant", "").strip())
    return _paginate(request, qs, adapter.serialize_user)


@control_view
def plans(request, adapter):
    return {
        "schema": plan_schema(adapter),
        "data": [
            {"id": plan.pk, "key": adapter.plan_key(plan), "values": plan_values(adapter, plan)}
            for plan in adapter.plans_queryset()
        ],
    }


@control_view
def contacts(request, adapter):
    date_from, date_to = _date_range(request)
    qs = adapter.contacts_queryset(q=request.GET.get("q", "").strip(), date_from=date_from, date_to=date_to)
    return {**_paginate(request, qs, adapter.serialize_contact), "from": date_from.isoformat(), "to": date_to.isoformat()}


@control_view
def payments(request, adapter):
    date_from, date_to = _date_range(request)
    return {"data": jsonable(adapter.payments(date_from, date_to)), "from": date_from.isoformat(), "to": date_to.isoformat()}


@control_view
def selfcheck(request, adapter):
    return {"data": jsonable({"app": adapter.app_code, "kit_version": KIT_VERSION, **selfcheck_module.run(adapter)})}
