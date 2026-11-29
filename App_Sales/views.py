import json
import re
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Max, Prefetch, Q, Sum
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.templatetags.static import static
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from App_Accounts.permissions import kitchen_access_required, manager_required, staff_or_manager_required
from App_Core.audit import Action, log_action
from App_Core.templatetags.number_format import thousand_sep
from App_Sales import kitchen, pricing, qr_expiry, shifts
from App_Catalog.models import PLACEHOLDER_PRODUCT_IMAGE, Product, ProductTopping, ProductUnit
from App_Catalog.services import calc_toppings_total, parse_topping_ids, resolve_product_topping_links
from App_Sales.models import (
    Customer,
    DiningTable,
    KitchenTicket,
    KitchenTicketItem,
    Order,
    OrderItem,
    OrderItemTopping,
    Promotion,
    QROrder,
    QROrderItemTopping,
    Shift,
    TableCartItem,
    TableCartItemTopping,
)
from App_Sales.realtime import notify_qr_order_changed
from App_Sales.services import (
    MAX_ITEM_QUANTITY,
    MAX_MONEY_AMOUNT,
    calculate_order_totals,
    calculate_points_for_amount,
    calculate_promotion_discount,
    customer_search_q,
    get_customer_tier_setting,
    get_accessible_store_or_default,
    get_available_promotions,
    get_effective_unit_price,
    parse_item_quantity,
    recompute_customer_stats,
    resolve_customer_for_checkout,
    resolve_promotion_for_checkout,
    sum_net_revenue,
    validate_order_lines,
)
from App_Tenant.models import normalize_print_settings
from App_Tenant.services import get_user_accessible_stores


def _json_error(detail, status=400):
    return JsonResponse({'detail': detail}, status=status)


ORDERS_TODAY_PER_PAGE = 20


def _pos_product_image_url(request, product):
    raw = product.get_catalog_image_url()
    if not raw:
        return request.build_absolute_uri(static(PLACEHOLDER_PRODUCT_IMAGE))
    if raw.startswith('http'):
        return raw
    return request.build_absolute_uri(raw)


def _parse_json_request(request):
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _parse_decimal(raw_value, *, default='0', field='value'):
    try:
        value = Decimal(str(raw_value if raw_value is not None else default))
        if not value.is_finite():
            raise ValueError
        return value
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f'{field} không hợp lệ.')


def _has_requested_toppings(raw_topping_ids) -> bool:
    if raw_topping_ids in (None, '', []):
        return False
    try:
        return bool(parse_topping_ids(raw_topping_ids))
    except ValueError:
        return True


def _serialize_topping_rows(topping_rows):
    return [
        {
            'id': row.topping_id,
            'name': row.snapshot_topping_name,
            'price': float(row.snapshot_price),
        }
        for row in topping_rows
    ]


def _serialize_table_cart_item(item: TableCartItem):
    toppings = list(item.toppings.all().order_by('id'))
    return {
        'id': item.id,
        'cart_id': f'table-{item.id}',
        'table_item_id': item.id,
        'product_id': item.product_id,
        'unit_id': item.unit_id,
        'name': item.snapshot_product_name,
        'size': item.snapshot_unit_name,
        'price': float(item.unit_price_snapshot),
        'original_price': float(item.original_unit_price) if item.original_unit_price is not None else None,
        'price_override_reason': item.price_override_reason,
        'price_overridden_by': item.price_overridden_by_name,
        'price_override_token': pricing.sign_override(
            tenant_id=item.tenant_id, store_id=item.store_id, unit_id=item.unit_id,
            topping_ids=[row.topping_id for row in toppings if row.topping_id],
            price=item.unit_price_snapshot, metadata=pricing.snapshot(item),
        ),
        'qty': item.quantity,
        'note': item.note,
        'source': item.source,
        'line_total': float(item.unit_price_snapshot * item.quantity),
        'toppings': _serialize_topping_rows(toppings),
        'topping_ids': [row.topping_id for row in toppings if row.topping_id],
        'kitchen_sent_qty': item.kitchen_sent_quantity,
        'kitchen_done_qty': sum(
            row.quantity for row in item.kitchen_items.all() if row.status == KitchenTicketItem.Status.DONE
        ),
    }


def _table_cart_summary(table: DiningTable):
    summary = TableCartItem.objects.filter(table=table).aggregate(
        item_count=Coalesce(Sum('quantity'), 0),
        total_amount=Coalesce(
            Sum(
                ExpressionWrapper(
                    F('quantity') * F('unit_price_snapshot'),
                    output_field=DecimalField(max_digits=14, decimal_places=2),
                )
            ),
            Decimal('0'),
        ),
    )
    return {
        'item_count': int(summary['item_count'] or 0),
        'total_amount': float(summary['total_amount'] or Decimal('0')),
    }


def _get_accessible_table_or_403(user, table_id, *, lock=False):
    tables = DiningTable.objects.select_related('store', 'tenant').filter(tenant=user.tenant, is_active=True)
    if lock:
        tables = tables.select_for_update(of=('self',))
    table = get_object_or_404(
        tables,
        id=table_id,
    )
    if not get_user_accessible_stores(user).filter(id=table.store_id).exists():
        return None
    return table


def _resolve_product_unit_for_store(*, tenant, store, product_id, unit_id):
    try:
        unit = ProductUnit.objects.select_related('product').get(
            id=unit_id,
            product_id=product_id,
            product__tenant=tenant,
            product__is_active=True,
            is_active=True,
            product__store_links__store=store,
            product__store_links__is_available=True,
        )
    except ProductUnit.DoesNotExist:
        return None

    if unit.product.category_id:
        visible = unit.product.category.store_links.filter(store=store, is_visible=True).exists()
        if not visible:
            return None
    return unit


def _resolve_topping_links_for_unit(*, unit, raw_topping_ids):
    try:
        topping_ids = parse_topping_ids(raw_topping_ids)
    except ValueError as exc:
        raise ValueError(str(exc))
    if not topping_ids:
        return []
    try:
        return resolve_product_topping_links(product=unit.product, topping_ids=topping_ids)
    except ValueError as exc:
        raise ValueError(str(exc))


def _snapshot_rows_from_product_toppings(links):
    rows = []
    for link in sorted(links, key=lambda row: (row.display_order, row.id)):
        rows.append(
            {
                'topping_id': link.topping_id,
                'name': link.topping.name,
                'price': (getattr(link.topping, 'price', None) or link.price),
            }
        )
    return rows


def _serialize_customer(customer: Customer):
    tier_setting = get_customer_tier_setting(tenant=customer.tenant, tier=customer.tier)
    return {
        'id': customer.id,
        'name': customer.name,
        'phone': customer.phone,
        'email': customer.email,
        'note': customer.note,
        'tier': customer.tier,
        'tier_label': customer.get_tier_display(),
        'tier_min_total_spent': float(tier_setting.min_total_spent),
        'tier_discount_percent': float(tier_setting.discount_percent),
        'points_balance': customer.points_balance,
        'total_spent': float(customer.total_spent),
        'last_order_at': timezone.localtime(customer.last_order_at).strftime('%d/%m/%Y %H:%M') if customer.last_order_at else '',
    }


def _serialize_promotion(promotion: Promotion, *, subtotal: Decimal):
    discount_amount = calculate_promotion_discount(promotion=promotion, subtotal=subtotal)
    return {
        'id': promotion.id,
        'name': promotion.name,
        'code': promotion.code,
        'discount_type': promotion.discount_type,
        'discount_type_label': promotion.get_discount_type_display(),
        'discount_value': float(promotion.discount_value),
        'min_order_amount': float(promotion.min_order_amount),
        'max_discount_amount': float(promotion.max_discount_amount) if promotion.max_discount_amount is not None else None,
        'discount_amount': float(discount_amount),
    }


def _snapshot_promotion_fields(promotion: Promotion | None):
    if not promotion:
        return {
            'promotion_snapshot_name': '',
            'promotion_snapshot_type': '',
            'promotion_snapshot_value': Decimal('0'),
        }
    return {
        'promotion_snapshot_name': promotion.name,
        'promotion_snapshot_type': promotion.discount_type,
        'promotion_snapshot_value': promotion.discount_value,
    }


def _snapshot_tier_discount_fields(totals):
    return {
        'discount_source': totals['discount_source'],
        'tier_snapshot': totals.get('customer_tier') or '',
        'tier_discount_percent': totals.get('tier_discount_percent') or Decimal('0'),
        'tier_discount_amount': totals.get('tier_discount_amount') or Decimal('0'),
    }


def _snapshot_rows_from_qr_item_toppings(qr_item):
    rows = []
    for row in qr_item.toppings.all().order_by('id'):
        rows.append(
            {
                'topping_id': row.topping_id,
                'name': row.snapshot_topping_name,
                'price': row.snapshot_price,
            }
        )
    return rows


def _topping_signature(snapshot_rows):
    return tuple(sorted((row.get('topping_id') or 0, row['name'], str(row['price'])) for row in snapshot_rows))


def _table_item_topping_signature(table_item):
    return _topping_signature(
        [
            {
                'topping_id': row.topping_id,
                'name': row.snapshot_topping_name,
                'price': row.snapshot_price,
            }
            for row in table_item.toppings.all().order_by('id')
        ]
    )


def _replace_table_item_toppings(*, table_item, snapshot_rows):
    table_item.toppings.all().delete()
    TableCartItemTopping.objects.bulk_create(
        [
            TableCartItemTopping(
                table_cart_item=table_item,
                topping_id=row.get('topping_id'),
                snapshot_topping_name=row['name'],
                snapshot_price=row['price'],
            )
            for row in snapshot_rows
        ]
    )


def _upsert_table_cart_item(
    *,
    tenant,
    store,
    table,
    unit,
    quantity,
    base_unit_price,
    snapshot_toppings,
    note='',
    source=TableCartItem.Source.STAFF,
    qr_order=None,
    kitchen_sent_quantity=0,
    override_price=None,
    price_metadata=None,
):
    note = (note or '').strip()[:255]
    quantity = int(quantity)
    if quantity <= 0:
        raise ValueError('Số lượng phải lớn hơn 0.')

    topping_total = Decimal('0')
    for topping_row in snapshot_toppings:
        topping_total += topping_row['price']
    effective_unit_price = base_unit_price + topping_total
    if override_price is not None:
        effective_unit_price = override_price

    candidates = (
        TableCartItem.objects.filter(
            tenant=tenant,
            store=store,
            table=table,
            unit=unit,
            note=note,
            source=source,
            original_unit_price__isnull=True,
        )
        .prefetch_related('toppings')
        .order_by('id')
    )
    snapshot_signature = _topping_signature(snapshot_toppings)
    existing = None
    for candidate in candidates:
        if override_price is not None:
            break  # Keep differently priced lines and their editors separate.
        if _table_item_topping_signature(candidate) == snapshot_signature:
            existing = candidate
            break

    if existing:
        existing.quantity += quantity
        existing.kitchen_sent_quantity += kitchen_sent_quantity
        if qr_order and not existing.qr_order_id:
            existing.qr_order = qr_order
        existing.unit_price_snapshot = effective_unit_price
        existing.save(
            update_fields=['quantity', 'kitchen_sent_quantity', 'qr_order', 'unit_price_snapshot', 'updated_at']
        )
        return existing

    created = TableCartItem.objects.create(
        tenant=tenant,
        store=store,
        table=table,
        unit=unit,
        product=unit.product,
        snapshot_product_name=unit.product.name,
        snapshot_unit_name=unit.name,
        unit_price_snapshot=effective_unit_price,
        quantity=quantity,
        note=note,
        source=source,
        qr_order=qr_order,
        kitchen_sent_quantity=kitchen_sent_quantity,
        **(price_metadata or {}),
    )
    _replace_table_item_toppings(table_item=created, snapshot_rows=snapshot_toppings)
    return created


@login_required
@kitchen_access_required
def pos_page(request):
    if request.user.is_kitchen:
        # Tài khoản bếp đăng nhập xong vào thẳng màn hình bếp (POS không dành cho vai trò này).
        return redirect('App_Sales:kitchen')
    stores = list(get_user_accessible_stores(request.user))
    default_store = get_accessible_store_or_default(request.user)
    return render(
        request,
        'App_Sales/index.html',
        {
            'stores': stores,
            'default_store_id': default_store.id if default_store else None,
            'default_store_name': default_store.name if default_store else '',
            'pos_flash_messages': [
                {'text': str(message), 'tags': message.tags} for message in messages.get_messages(request)
            ],
        },
    )


@login_required
@staff_or_manager_required
@require_GET
def api_orders_today(request):
    """Đơn hàng trong ngày cho modal trên POS (trước đây là trang riêng /orders/today/)."""
    user = request.user
    stores_qs = get_user_accessible_stores(user)

    today = timezone.localdate()
    tz = timezone.get_current_timezone()
    start_dt = timezone.make_aware(datetime.combine(today, time.min), tz)
    end_dt = timezone.make_aware(datetime.combine(today, time.max), tz)

    orders = (
        Order.objects.filter(
            tenant=user.tenant,
            store__in=stores_qs,
            status__in=(Order.Status.COMPLETED, Order.Status.REFUNDED),
            created_at__gte=start_dt,
            created_at__lte=end_dt,
        )
        .select_related('store', 'cashier')
        .order_by('-created_at')
    )

    selected_store = None
    selected_store_id = (request.GET.get('store_id') or '').strip()
    if selected_store_id.isdigit():
        selected_store = stores_qs.filter(id=int(selected_store_id)).first()
        if selected_store:
            orders = orders.filter(store=selected_store)

    total_orders = orders.filter(status=Order.Status.COMPLETED).count()
    total_revenue = orders.aggregate(total=sum_net_revenue())['total'] or Decimal('0')
    avg_order = (total_revenue / total_orders) if total_orders else Decimal('0')
    page = Paginator(orders, ORDERS_TODAY_PER_PAGE).get_page(request.GET.get('page'))
    refund_base = reverse('App_Quanly:orders') if user.is_manager else ''

    return JsonResponse(
        {
            'date': today.strftime('%d/%m/%Y'),
            'store_id': selected_store.id if selected_store else None,
            'total_orders': total_orders,
            'total_revenue': float(total_revenue),
            'avg_order': float(avg_order),
            'page': page.number,
            'num_pages': page.paginator.num_pages,
            'total_count': page.paginator.count,
            'orders': [
                {
                    'id': order.id,
                    'order_code': order.order_code,
                    'store_name': order.store.name,
                    'cashier': order.cashier.username,
                    'table_name': order.table_name,
                    'sale_channel': order.sale_channel,
                    'payment_method': order.payment_method,
                    'total_amount': float(order.total_amount),
                    'refunded_amount': float(order.refunded_amount),
                    'is_refunded': order.status == Order.Status.REFUNDED,
                    'time': timezone.localtime(order.created_at).strftime('%H:%M'),
                    'receipt_url': reverse('App_Sales:order_receipt', args=[order.id]),
                    # Hoàn tiền làm ở Lịch sử đơn (chỉ quản lý).
                    'refund_url': (
                        f'{refund_base}?q={quote(order.order_code)}'
                        if refund_base and order.refundable_amount
                        else ''
                    ),
                }
                for order in page.object_list
            ],
        }
    )


@login_required
@staff_or_manager_required
@require_GET
def api_products(request):
    user = request.user
    if not user.tenant_id:
        return _json_error('Tài khoản chưa được gán doanh nghiệp.', 400)

    store = get_accessible_store_or_default(user, request.GET.get('store_id'))
    if not store:
        return _json_error('Store không hợp lệ hoặc không có quyền truy cập.', 403)

    queryset = (
        Product.objects.filter(
            tenant=user.tenant,
            is_active=True,
            store_links__store=store,
            store_links__is_available=True,
        )
        .select_related('category')
        .prefetch_related(
            Prefetch('units', queryset=ProductUnit.objects.filter(is_active=True).order_by('display_order', 'id')),
            Prefetch(
                'topping_links',
                queryset=ProductTopping.objects.select_related('topping').filter(
                    is_active=True,
                    topping__is_active=True,
                ).order_by('display_order', 'id'),
            ),
        )
        .distinct()
    )

    queryset = queryset.filter(
        Q(category__isnull=True)
        | Q(category__store_links__store=store, category__store_links__is_visible=True)
    )

    q = (request.GET.get('q') or '').strip()
    if q:
        queryset = queryset.filter(name__icontains=q)

    category_id = request.GET.get('category')
    if category_id and category_id.isdigit():
        queryset = queryset.filter(category_id=category_id)

    products = []
    categories = [{'id': '', 'name': 'Tất cả'}]
    category_seen = set()

    for product in queryset.order_by('name'):
        if product.category_id and product.category_id not in category_seen:
            category_seen.add(product.category_id)
            categories.append({'id': str(product.category_id), 'name': product.category.name})

        units_payload = []
        for unit in product.units.all():
            unit_price = get_effective_unit_price(unit=unit, store_id=store.id)
            units_payload.append(
                {
                    'id': unit.id,
                    'name': unit.name,
                    'price': float(unit_price),
                }
            )

        if not units_payload:
            continue

        toppings_payload = []
        if user.tenant.show_topping_feature:
            for topping_link in product.topping_links.all():
                toppings_payload.append(
                    {
                        'id': topping_link.topping_id,
                        'name': topping_link.topping.name,
                        'price': float((getattr(topping_link.topping, 'price', None) or topping_link.price)),
                    }
                )

        products.append(
            {
                'id': product.id,
                'name': product.name,
                'description': product.display_description,
                'category': product.category.name if product.category else 'Khác',
                'category_id': str(product.category_id or ''),
                'image': _pos_product_image_url(request, product),
                'units': units_payload,
                'base_price': units_payload[0]['price'],
                'toppings': toppings_payload,
            }
        )

    payment_qr_url = None
    if store.payment_qr:
        payment_qr_url = request.build_absolute_uri(store.payment_qr.url)

    return JsonResponse(
        {
            'store': {
                'id': store.id,
                'name': store.name,
                'payment_qr_url': payment_qr_url,
                'payment_bank_name': store.payment_bank_name or '',
                'payment_account_name': store.payment_account_name or '',
                'payment_account_number': store.payment_account_number or '',
            },
            'categories': categories,
            'products': products,
            'price_override_enabled': user.tenant.feature_price_override_enabled,
            'price_override_reason_required': user.tenant.price_override_reason_required,
        }
    )


@login_required
@staff_or_manager_required
@require_http_methods(['GET', 'POST'])
def api_customers(request):
    user = request.user
    if not user.tenant_id:
        return _json_error('Tài khoản chưa được gán doanh nghiệp.', 400)
    if not user.tenant.customer_feature_enabled:
        return _json_error('Tính năng khách hàng đang tắt.', 403)

    if request.method == 'GET':
        q = (request.GET.get('q') or '').strip()
        has_customers = Customer.objects.filter(tenant=user.tenant).exists()
        customers = Customer.objects.filter(tenant=user.tenant, is_active=True)
        if q:
            customers = customers.filter(customer_search_q(q))
        rows = [_serialize_customer(row) for row in customers.order_by(F('last_order_at').desc(nulls_last=True), '-created_at', 'id')[:30]]
        return JsonResponse({'customers': rows, 'has_customers': has_customers})

    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)

    name = (payload.get('name') or '').strip()
    phone = (payload.get('phone') or '').strip()
    if not name:
        return _json_error('Vui lòng nhập tên khách hàng.', 400)
    if not phone:
        return _json_error('Vui lòng nhập số điện thoại khách hàng.', 400)

    existing = Customer.objects.filter(tenant=user.tenant, phone=phone).first()
    if existing:
        if not existing.is_active:
            existing.is_active = True
            existing.save(update_fields=['is_active', 'updated_at'])
        return JsonResponse({'customer': _serialize_customer(existing), 'detail': 'Khách hàng đã tồn tại.'})

    customer = Customer(
        tenant=user.tenant,
        name=name,
        phone=phone,
        email=(payload.get('email') or '').strip(),
        note=(payload.get('note') or '').strip()[:500],
    )
    try:
        customer.save()
    except ValidationError as exc:
        return _json_error('; '.join(exc.messages), 400)
    return JsonResponse({'customer': _serialize_customer(customer)}, status=201)


@manager_required
@require_POST
def api_quick_create_promotion(request):
    from App_Quanly.forms import PromotionForm

    tenant = request.user.tenant
    if not tenant:
        return _json_error('Tài khoản chưa được gán doanh nghiệp.', 400)
    if not tenant.promotion_feature_enabled:
        return _json_error('Tính năng khuyến mãi đang tắt.', 403)
    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)
    store_id = payload.get('store_id')
    if store_id is not None and (isinstance(store_id, bool) or not str(store_id).isascii()
                                 or not str(store_id).isdigit() or len(str(store_id)) > 18):
        return _json_error('Cửa hàng không hợp lệ.', 400)
    store = get_accessible_store_or_default(request.user, store_id)
    if not store:
        return _json_error('Cửa hàng không hợp lệ hoặc không có quyền truy cập.', 403)
    fields = ('name', 'code', 'discount_type', 'discount_value', 'min_order_amount', 'max_discount_amount')
    data = {key: payload.get(key, '') for key in fields}
    if any(value is not None and not isinstance(value, (str, int, float)) or isinstance(value, bool) for value in data.values()):
        return _json_error('Dữ liệu khuyến mãi không hợp lệ.', 400)
    if data['discount_type'] == 'amount':
        data['discount_type'] = Promotion.DiscountType.FIXED
    data.update(is_active=True, store_ids=[store.pk])
    form = PromotionForm(data, tenant=tenant)
    form.fields['code'].required = True
    if not form.is_valid():
        return _json_error('; '.join(f'{form.fields[key].label if key in form.fields else "Khuyến mãi"}: {message}'
                                    for key, errors in form.errors.items() for message in errors), 400)
    try:
        with transaction.atomic():
            promotion = form.save(commit=False)
            promotion.tenant = tenant
            promotion.save()
            promotion.stores.set([store])
    except (IntegrityError, ValidationError):
        return _json_error('Mã khuyến mãi đã tồn tại hoặc dữ liệu không hợp lệ.', 400)
    return JsonResponse({'promotion': {'id': promotion.pk, 'code': promotion.code, 'name': promotion.name}}, status=201)


@login_required
@staff_or_manager_required
@require_GET
def api_promotions(request):
    user = request.user
    if not user.tenant_id:
        return _json_error('Tài khoản chưa được gán doanh nghiệp.', 400)
    if not user.tenant.promotion_feature_enabled:
        return _json_error('Tính năng khuyến mãi đang tắt.', 403)

    store = get_accessible_store_or_default(user, request.GET.get('store_id'))
    if not store:
        return _json_error('Store không hợp lệ hoặc không có quyền truy cập.', 403)

    try:
        subtotal = _parse_decimal(request.GET.get('subtotal', '0'), field='subtotal')
    except ValueError as exc:
        return _json_error(str(exc), 400)
    if subtotal < 0:
        return _json_error('subtotal không được âm.', 400)

    has_promotions = Promotion.objects.filter(tenant=user.tenant).exists()
    promotions = get_available_promotions(tenant=user.tenant, store=store, subtotal=subtotal)
    promotion_id = request.GET.get('promotion_id')
    if promotion_id:
        if not promotion_id.isdigit():
            return _json_error('Khuyến mãi không hợp lệ.')
        promotions = promotions.filter(pk=promotion_id)
    code = (request.GET.get('code') or '').strip().upper()
    query = (request.GET.get('q') or '').strip()
    if code:
        promotions = promotions.filter(code__iexact=code)
        if not promotions.exists():
            return _json_error('Mã khuyến mãi không hợp lệ, hết hạn hoặc chưa đủ điều kiện áp dụng.')
    elif query:
        promotions = promotions.filter(Q(name__icontains=query) | Q(code__icontains=query))
    promotions = promotions.annotate(last_used=Max('orders__created_at')).order_by(
        F('last_used').desc(nulls_last=True), '-created_at', 'id'
    )
    return JsonResponse(
        {
            'promotions': [_serialize_promotion(row, subtotal=subtotal) for row in promotions[:30]],
            'has_promotions': has_promotions,
        }
    )


CLIENT_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')


def _parse_client_request_id(payload):
    """Mã POS sinh cho mỗi lần bấm thanh toán; gửi lại cùng mã thì trả về đơn đã tạo thay vì tạo đơn mới."""
    raw = str(payload.get('client_request_id') or '').strip()
    return raw if CLIENT_REQUEST_ID_RE.match(raw) else None


def _find_replayed_order(tenant, request_id):
    if not request_id:
        return None
    return Order.objects.filter(tenant=tenant, client_request_id=request_id).select_related('customer').first()


def _parse_payment_fields(payload):
    """Trả về (payment_method, customer_paid, payment_reference). Thuế không nhận từ client: lấy theo cấu hình doanh nghiệp."""
    payment_method = payload.get('payment_method') or Order.PaymentMethod.CASH
    if payment_method not in {Order.PaymentMethod.CASH, Order.PaymentMethod.CARD}:
        raise ValueError('Phương thức thanh toán không hợp lệ.')
    customer_paid = _parse_decimal(payload.get('customer_paid', '0'), field='customer_paid')
    if customer_paid < 0 or customer_paid > MAX_MONEY_AMOUNT:
        raise ValueError('Số tiền khách đưa không hợp lệ.')
    payment_reference = ''
    if payment_method == Order.PaymentMethod.CARD:
        payment_reference = ' '.join(str(payload.get('payment_reference') or '').split())[:64]
    return payment_method, customer_paid, payment_reference


def _resolve_checkout_discounts(*, tenant, store, payload, subtotal):
    """Khách hàng + khuyến mãi của lần thanh toán; tính năng tắt (hoặc ngoài gói) thì không nhận."""
    customer_id = payload.get('customer_id')
    customer = None
    if customer_id:
        if not tenant.customer_feature_enabled:
            raise ValueError('Tính năng khách hàng đang tắt.')
        customer = resolve_customer_for_checkout(tenant=tenant, customer_id=customer_id)
        if not customer:
            raise ValueError('Khách hàng không hợp lệ hoặc đã ngưng hoạt động.')

    promotion_id = payload.get('promotion_id')
    promotion = None
    if promotion_id:
        if not tenant.promotion_feature_enabled:
            raise ValueError('Tính năng khuyến mãi đang tắt.')
        promotion = resolve_promotion_for_checkout(
            tenant=tenant, store=store, promotion_id=promotion_id, subtotal=subtotal
        )
        if not promotion:
            raise ValueError('Khuyến mãi không hợp lệ hoặc không đủ điều kiện áp dụng.')
    return customer, promotion


def _log_checkout(request, order):
    method = 'tiền mặt' if order.payment_method == Order.PaymentMethod.CASH else 'thẻ/QR'
    place = order.table_name or ('mang về' if order.sale_channel == Order.SaleChannel.TAKEAWAY else '')
    log_action(
        Action.ORDER_CHECKOUT,
        request=request,
        store_id=order.store_id,
        obj=order,
        object_type='Đơn bán',
        message=(
            f'Thanh toán đơn {order.order_code}{f" ({place})" if place else ""}: '
            f'{thousand_sep(order.total_amount)} đ, {method}'
        ),
        extra={'order_id': order.id, 'total_amount': str(order.total_amount), 'payment_method': order.payment_method},
    )


def _checkout_response(order, *, kitchen_ticket_id=None, status=200, replayed=False, extra=None):
    customer = order.customer
    if replayed:
        first_ticket = order.kitchen_tickets.order_by('id').first()
        kitchen_ticket_id = first_ticket.id if first_ticket else None
    payload = {
        'order_id': order.id,
        'order_code': order.order_code,
        'subtotal': float(order.subtotal),
        'discount_amount': float(order.discount_amount),
        'discount_source': order.discount_source,
        'tier_discount_amount': float(order.tier_discount_amount),
        'tier_discount_percent': float(order.tier_discount_percent),
        'tax_rate': float(order.tax_rate),
        'tax_amount': float(order.tax_amount),
        'total_amount': float(order.total_amount),
        'customer_paid': float(order.customer_paid),
        'change_amount': float(order.change_amount),
        'points_earned': calculate_points_for_amount(order.total_amount) if customer else 0,
        'customer_tier': customer.tier if customer else '',
        'kitchen_ticket_id': kitchen_ticket_id,
        'replayed': replayed,
        **(extra or {}),
    }
    return JsonResponse(payload, status=status)


def _kitchen_line_key(*, unit_id, topping_ids, note):
    return (unit_id, tuple(sorted(tid or 0 for tid in topping_ids)), (note or '').strip())


def _takeaway_extra_kitchen_rows(qr_order, prepared_items, kitchen_rows):
    """Đơn mang đi online đã báo bếp lúc duyệt: chỉ giữ phần món thu ngân thêm so với đơn khách đặt."""
    remaining = {}
    for qr_item in qr_order.items.prefetch_related('toppings'):
        key = _kitchen_line_key(
            unit_id=qr_item.unit_id,
            topping_ids=[row.topping_id for row in qr_item.toppings.all()],
            note=qr_item.note,
        )
        remaining[key] = remaining.get(key, 0) + qr_item.quantity

    extra_rows = []
    for item, row in zip(prepared_items, kitchen_rows):
        key = _kitchen_line_key(
            unit_id=item['unit'].id,
            topping_ids=[top.get('topping_id') for top in item['snapshot_toppings']],
            note=item['note'],
        )
        covered = min(item['quantity'], remaining.get(key, 0))
        remaining[key] = remaining.get(key, 0) - covered
        if item['quantity'] > covered:
            extra_rows.append({**row, 'quantity': item['quantity'] - covered})
    return extra_rows


@login_required
@staff_or_manager_required
@require_POST
@transaction.atomic
def api_cart_price(request):
    """Chứng thực và ghi nhật ký ngay khi chỉnh giá giỏ mang về, trước lúc thanh toán."""
    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.')
    store = get_accessible_store_or_default(request.user, payload.get('store_id'))
    if not store:
        return _json_error('Không có quyền truy cập cửa hàng.', 403)
    unit = _resolve_product_unit_for_store(
        tenant=request.user.tenant, store=store, product_id=payload.get('product_id'), unit_id=payload.get('unit_id'),
    )
    if not unit:
        return _json_error('Món hoặc đơn vị không hợp lệ.')
    try:
        if not request.user.tenant.show_topping_feature and _has_requested_toppings(payload.get('topping_ids')):
            raise ValueError('Tính năng topping đang tắt.')
        links = _resolve_topping_links_for_unit(unit=unit, raw_topping_ids=payload.get('topping_ids'))
        topping_ids = [link.topping_id for link in links]
        automatic = get_effective_unit_price(unit=unit, store_id=store.pk) + calc_toppings_total(links)
        previous, old_metadata = pricing.resolve_override(
            payload, tenant=request.user.tenant, store_id=store.pk, unit_id=unit.pk,
            topping_ids=topping_ids, check_enabled=False,
        ) if payload.get('price_override_token') else (None, {})
        restored = payload.get('override_price') is None
        if restored:
            price, metadata = automatic, pricing.clear_snapshot()
        else:
            price = pricing.parse_price(payload['override_price'])
            metadata = pricing.new_snapshot(
                tenant=request.user.tenant, user=request.user,
                original_price=automatic, reason=payload.get('price_override_reason', ''),
            )
    except ValueError as exc:
        return _json_error(str(exc), getattr(exc, 'status', 400))
    if not restored or previous is not None:
        pricing.log_price_change(
            request, store_id=store.pk, obj=unit, before=previous if previous is not None else automatic,
            after=price, metadata=old_metadata if restored else metadata, restored=restored,
            extra={'product_id': unit.product_id, 'unit_id': unit.pk, 'topping_ids': topping_ids, 'context': 'takeaway'},
        )
    return JsonResponse({
        'price': float(price), 'original_price': None if restored else float(automatic),
        'price_override_reason': metadata['price_override_reason'],
        'price_override_token': pricing.sign_override(
            tenant_id=request.user.tenant_id, store_id=store.pk, unit_id=unit.pk,
            topping_ids=topping_ids, price=price, metadata=metadata,
        ),
    })


@login_required
@staff_or_manager_required
@require_POST
def api_checkout(request):
    user = request.user
    if not user.tenant_id:
        return _json_error('Tài khoản chưa được gán doanh nghiệp.', 400)

    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)

    store = get_accessible_store_or_default(user, payload.get('store_id'))
    if not store:
        return _json_error('Store không hợp lệ hoặc không có quyền truy cập.', 403)

    request_id = _parse_client_request_id(payload)
    replayed = _find_replayed_order(user.tenant, request_id)
    if replayed:
        if replayed.store_id != store.id:
            return _json_error('Mã thanh toán đã được dùng cho giao dịch khác.', 400)
        return _checkout_response(replayed, replayed=True)

    items = payload.get('items') or []
    if not items:
        return _json_error('Giỏ hàng trống.', 400)
    try:
        validate_order_lines(items)
        payment_method, customer_paid, payment_reference = _parse_payment_fields(payload)
    except ValueError as exc:
        return _json_error(str(exc), 400)

    raw_qr_order_id = payload.get('qr_order_id')

    try:
        with transaction.atomic():
            takeaway_qr_order = None
            if raw_qr_order_id not in (None, ''):
                takeaway_qr_order = (
                    QROrder.objects.select_for_update()
                    .filter(
                        id=raw_qr_order_id if str(raw_qr_order_id).isdigit() else 0,
                        tenant=user.tenant,
                        store=store,
                        order_type=QROrder.OrderType.TAKEAWAY,
                        status=QROrder.Status.APPROVED,
                        sale_order__isnull=True,
                    )
                    .first()
                )
                if not takeaway_qr_order:
                    return _json_error('Đơn mang đi không hợp lệ hoặc đã được thu tiền.', 400)

            prepared_items = []
            subtotal = Decimal('0')

            for item in items:
                product_id = item.get('product_id')
                unit_id = item.get('unit_id')
                try:
                    quantity = parse_item_quantity(item.get('quantity', 0))
                except ValueError as exc:
                    return _json_error(str(exc), 400)
                note = (item.get('note') or '').strip()[:255]

                unit = _resolve_product_unit_for_store(
                    tenant=user.tenant,
                    store=store,
                    product_id=product_id,
                    unit_id=unit_id,
                )
                if not unit:
                    return _json_error(f'Sản phẩm hoặc đơn vị không hợp lệ: {product_id}/{unit_id}', 400)

                raw_topping_ids = item.get('topping_ids')
                if not user.tenant.show_topping_feature and _has_requested_toppings(raw_topping_ids):
                    return _json_error('Tính năng topping đang tắt.', 400)
                try:
                    topping_links = _resolve_topping_links_for_unit(
                        unit=unit,
                        raw_topping_ids=raw_topping_ids,
                    )
                except ValueError as exc:
                    return _json_error(str(exc), 400)

                base_price = get_effective_unit_price(unit=unit, store_id=store.id)
                topping_total = calc_toppings_total(topping_links)
                effective_unit_price = base_price + topping_total
                try:
                    override_price, price_metadata = pricing.resolve_override(
                        item, tenant=user.tenant, store_id=store.pk, unit_id=unit.pk,
                        topping_ids=[link.topping_id for link in topping_links],
                    )
                except pricing.PriceOverrideError as exc:
                    return _json_error(str(exc), exc.status)
                if override_price is not None:
                    effective_unit_price = override_price
                line_total = effective_unit_price * quantity
                subtotal += line_total
                if subtotal > MAX_MONEY_AMOUNT:
                    return _json_error('Tổng tiền vượt giới hạn cho phép.')
                prepared_items.append(
                    {
                        'product': unit.product,
                        'unit': unit,
                        'quantity': quantity,
                        'note': note,
                        'unit_price': effective_unit_price,
                        'price_metadata': price_metadata,
                        'line_total': line_total,
                        'snapshot_toppings': _snapshot_rows_from_product_toppings(topping_links),
                    }
                )

            try:
                customer, promotion = _resolve_checkout_discounts(
                    tenant=user.tenant, store=store, payload=payload, subtotal=subtotal
                )
            except ValueError as exc:
                return _json_error(str(exc), 400)

            totals = calculate_order_totals(
                subtotal=subtotal, tax_rate=user.tenant.tax_rate, promotion=promotion, customer=customer
            )
            total_amount = totals['total_amount']
            if total_amount > MAX_MONEY_AMOUNT:
                return _json_error('Tổng tiền sau thuế vượt giới hạn cho phép.')

            if payment_method == Order.PaymentMethod.CASH and customer_paid < total_amount:
                return _json_error('Khách đưa chưa đủ tiền.', 400)

            if payment_method == Order.PaymentMethod.CARD and customer_paid <= 0:
                customer_paid = total_amount

            order = Order.objects.create(
                tenant=user.tenant,
                store=store,
                cashier=user,
                customer=customer,
                promotion=promotion,
                payment_method=payment_method,
                sale_channel=Order.SaleChannel.TAKEAWAY,
                subtotal=subtotal,
                discount_amount=totals['discount_amount'],
                tax_rate=user.tenant.tax_rate,
                tax_amount=totals['tax_amount'],
                total_amount=total_amount,
                customer_paid=customer_paid,
                change_amount=customer_paid - total_amount,
                payment_reference=payment_reference,
                client_request_id=request_id,
                **_snapshot_promotion_fields(promotion),
                **_snapshot_tier_discount_fields(totals),
            )

            for item in prepared_items:
                order_item = OrderItem.objects.create(
                    order=order,
                    product=item['product'],
                    unit=item['unit'],
                    snapshot_product_name=item['product'].name,
                    snapshot_unit_name=item['unit'].name,
                    unit_price=item['unit_price'],
                    quantity=item['quantity'],
                    note=item['note'],
                    line_total=item['line_total'],
                    **item['price_metadata'],
                )
                OrderItemTopping.objects.bulk_create(
                    [
                        OrderItemTopping(
                            order_item=order_item,
                            topping_id=row.get('topping_id'),
                            snapshot_topping_name=row['name'],
                            snapshot_price=row['price'],
                        )
                        for row in item['snapshot_toppings']
                    ]
                )

            kitchen_rows = [
                {
                    'product_id': item['product'].id,
                    'name': item['product'].name,
                    'unit_name': item['unit'].name,
                    'toppings_text': kitchen.toppings_text(row['name'] for row in item['snapshot_toppings']),
                    'quantity': item['quantity'],
                    'note': item['note'],
                }
                for item in prepared_items
            ]
            if takeaway_qr_order:
                takeaway_qr_order.sale_order = order
                takeaway_qr_order.save(update_fields=['sale_order', 'updated_at'])
                if takeaway_qr_order.kitchen_tickets.exists():
                    # Món đã báo bếp lúc duyệt đơn: gắn phiếu cũ với hoá đơn, chỉ báo bếp phần thu ngân thêm.
                    takeaway_qr_order.kitchen_tickets.update(order=order)
                    kitchen_rows = _takeaway_extra_kitchen_rows(takeaway_qr_order, prepared_items, kitchen_rows)

            kitchen_ticket = None
            if kitchen.kitchen_enabled(user.tenant):
                kitchen_ticket = kitchen.create_kitchen_ticket(
                    tenant=user.tenant,
                    store=store,
                    source=KitchenTicket.Source.TAKEAWAY,
                    table_name=(
                        takeaway_qr_order.display_label if takeaway_qr_order else f'Mang về · {order.order_code}'
                    ),
                    order=order,
                    created_by=user,
                    rows=kitchen_rows,
                )

            if customer:
                recompute_customer_stats(customer)
    except IntegrityError:
        # Hai request cùng mã thanh toán chạy song song: trả về đơn của request đã ghi trước.
        replayed = _find_replayed_order(user.tenant, request_id)
        if replayed:
            if replayed.store_id != store.id:
                return _json_error('Mã thanh toán đã được dùng cho giao dịch khác.', 400)
            return _checkout_response(replayed, replayed=True)
        raise

    if takeaway_qr_order:
        notify_qr_order_changed(
            store_id=store.id,
            order_id=takeaway_qr_order.id,
            status=takeaway_qr_order.status,
            reason='paid',
        )

    order = Order.objects.select_related('customer').get(pk=order.pk)
    _log_checkout(request, order)
    return _checkout_response(order, kitchen_ticket_id=kitchen_ticket.id if kitchen_ticket else None, status=201)


@login_required
@staff_or_manager_required
@require_GET
def api_tables(request):
    user = request.user
    store = get_accessible_store_or_default(user, request.GET.get('store_id'))
    if not store:
        return _json_error('Store không hợp lệ hoặc không có quyền truy cập.', 403)

    tables_qs = DiningTable.objects.filter(tenant=user.tenant, store=store, is_active=True).order_by('display_order', 'id')

    cart_aggs = {
        row['table_id']: {
            'item_count': int(row['item_count'] or 0),
            'total_amount': row['total_amount'] or Decimal('0'),
        }
        for row in TableCartItem.objects.filter(table__in=tables_qs)
        .values('table_id')
        .annotate(
            item_count=Coalesce(Sum('quantity'), 0),
            total_amount=Coalesce(
                Sum(
                    ExpressionWrapper(
                        F('quantity') * F('unit_price_snapshot'),
                        output_field=DecimalField(max_digits=14, decimal_places=2),
                    )
                ),
                Decimal('0'),
            ),
        )
    }

    pending_aggs = {}
    if user.tenant.show_qr_order_feature:
        qr_expiry.expire_stale_qr_orders(table__in=tables_qs)
        pending_aggs = {
            row['table_id']: int(row['pending_count'])
            for row in QROrder.objects.filter(table__in=tables_qs, status=QROrder.Status.PENDING)
            .values('table_id')
            .annotate(pending_count=Count('id'))
        }

    tables = []
    for table in tables_qs:
        cart_info = cart_aggs.get(table.id, {'item_count': 0, 'total_amount': Decimal('0')})
        pending_count = pending_aggs.get(table.id, 0)
        item_count = int(cart_info['item_count'])
        total_amount = Decimal(cart_info['total_amount'])

        if pending_count > 0:
            status = 'pending'
        elif item_count > 0:
            status = 'occupied'
        else:
            status = 'empty'

        tables.append(
            {
                'id': table.id,
                'code': table.code,
                'name': table.name,
                'area': table.area,
                'status': status,
                'pending_count': pending_count,
                'item_count': item_count,
                'total_amount': float(total_amount),
            }
        )

    return JsonResponse({'store': {'id': store.id, 'name': store.name}, 'tables': tables})


@login_required
@staff_or_manager_required
@require_GET
def api_table_cart(request, table_id):
    user = request.user
    table = _get_accessible_table_or_403(user, table_id)
    if not table:
        return _json_error('Không có quyền truy cập bàn này.', 403)

    items = list(
        TableCartItem.objects.filter(table=table)
        .select_related('product', 'unit')
        .prefetch_related('toppings', 'kitchen_items')
        .order_by('created_at', 'id')
    )
    summary = _table_cart_summary(table)

    return JsonResponse(
        {
            'table': {'id': table.id, 'name': table.name, 'code': table.code},
            'items': [_serialize_table_cart_item(item) for item in items],
            'summary': summary,
        }
    )


@login_required
@staff_or_manager_required
@require_POST
@transaction.atomic
def api_table_cart_add(request, table_id):
    user = request.user
    table = _get_accessible_table_or_403(user, table_id, lock=True)
    if not table:
        return _json_error('Không có quyền truy cập bàn này.', 403)

    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)

    product_id = payload.get('product_id')
    unit_id = payload.get('unit_id')
    try:
        quantity = parse_item_quantity(payload.get('quantity', 0))
    except ValueError as exc:
        return _json_error(str(exc), 400)

    note = (payload.get('note') or '').strip()[:255]

    unit = _resolve_product_unit_for_store(
        tenant=user.tenant,
        store=table.store,
        product_id=product_id,
        unit_id=unit_id,
    )
    if not unit:
        return _json_error('Sản phẩm hoặc đơn vị không hợp lệ.', 400)

    raw_topping_ids = payload.get('topping_ids')
    if not user.tenant.show_topping_feature and _has_requested_toppings(raw_topping_ids):
        return _json_error('Tính năng topping đang tắt.', 400)
    try:
        topping_links = _resolve_topping_links_for_unit(
            unit=unit,
            raw_topping_ids=raw_topping_ids,
        )
    except ValueError as exc:
        return _json_error(str(exc), 400)

    base_unit_price = get_effective_unit_price(unit=unit, store_id=table.store.id)

    with transaction.atomic():
        item = _upsert_table_cart_item(
            tenant=user.tenant,
            store=table.store,
            table=table,
            unit=unit,
            quantity=quantity,
            base_unit_price=base_unit_price,
            snapshot_toppings=_snapshot_rows_from_product_toppings(topping_links),
            note=note,
            source=TableCartItem.Source.STAFF,
        )

    return JsonResponse(
        {
            'item': _serialize_table_cart_item(item),
            'summary': _table_cart_summary(table),
        },
        status=201,
    )


@login_required
@staff_or_manager_required
@require_POST
@transaction.atomic
def api_table_import_takeaway(request, table_id):
    user = request.user
    table = _get_accessible_table_or_403(user, table_id, lock=True)
    if not table:
        return _json_error('Không có quyền truy cập bàn này.', 403)

    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)

    raw_items = payload.get('items') or []
    if not raw_items:
        return _json_error('Không có món để lưu vào bàn.', 400)
    try:
        validate_order_lines(raw_items)
    except ValueError as exc:
        return _json_error(str(exc), 400)

    prepared_rows = []
    for row in raw_items:
        product_id = row.get('product_id')
        unit_id = row.get('unit_id')
        try:
            quantity = parse_item_quantity(row.get('quantity', 0))
        except ValueError as exc:
            return _json_error(str(exc), 400)
        note = (row.get('note') or '').strip()[:255]

        unit = _resolve_product_unit_for_store(
            tenant=user.tenant,
            store=table.store,
            product_id=product_id,
            unit_id=unit_id,
        )
        if not unit:
            return _json_error('Sản phẩm hoặc đơn vị không hợp lệ.', 400)
        raw_topping_ids = row.get('topping_ids')
        if not user.tenant.show_topping_feature and _has_requested_toppings(raw_topping_ids):
            return _json_error('Tính năng topping đang tắt.', 400)
        try:
            topping_links = _resolve_topping_links_for_unit(
                unit=unit,
                raw_topping_ids=raw_topping_ids,
            )
        except ValueError as exc:
            return _json_error(str(exc), 400)

        try:
            override_price, price_metadata = pricing.resolve_override(
                row, tenant=user.tenant, store_id=table.store_id, unit_id=unit.pk,
                topping_ids=[link.topping_id for link in topping_links],
            )
        except pricing.PriceOverrideError as exc:
            return _json_error(str(exc), exc.status)
        prepared_rows.append(
            {
                'unit': unit,
                'quantity': quantity,
                'note': note,
                'base_unit_price': get_effective_unit_price(unit=unit, store_id=table.store.id),
                'snapshot_toppings': _snapshot_rows_from_product_toppings(topping_links),
                'override_price': override_price,
                'price_metadata': price_metadata,
            }
        )

    with transaction.atomic():
        for row in prepared_rows:
            _upsert_table_cart_item(
                tenant=user.tenant,
                store=table.store,
                table=table,
                unit=row['unit'],
                quantity=row['quantity'],
                base_unit_price=row['base_unit_price'],
                snapshot_toppings=row['snapshot_toppings'],
                note=row['note'],
                source=TableCartItem.Source.STAFF,
                override_price=row['override_price'],
                price_metadata=row['price_metadata'],
            )

    return JsonResponse(
        {
            'detail': 'Đã lưu giỏ mang về vào bàn.',
            'summary': _table_cart_summary(table),
        },
        status=201,
    )


def _parse_selected_cart_items(payload, empty_message):
    """Món được chọn để tách bàn / chia hoá đơn: dict {id dòng: số lượng} (None = cả dòng), hoặc None nếu không chọn.

    Nhận `items=[{"id": .., "quantity": ..}]` (FNB-05: tách một phần số lượng) hoặc `item_ids=[..]` (cả dòng, kiểu cũ).
    """
    if payload.get('items') is not None:
        raw_items = payload.get('items')
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError(empty_message)
        selected = {}
        for row in raw_items:
            if not isinstance(row, dict):
                raise ValueError('Danh sách món không hợp lệ.')
            try:
                item_id = int(row.get('id'))
                quantity = row.get('quantity')
                quantity = None if quantity in (None, '') else int(quantity)
            except (TypeError, ValueError):
                raise ValueError('Danh sách món không hợp lệ.')
            if quantity is not None and quantity <= 0:
                raise ValueError('Số lượng tách phải lớn hơn 0.')
            if item_id in selected:
                raise ValueError('Danh sách món không hợp lệ.')
            selected[item_id] = quantity
        return selected
    if payload.get('item_ids') is not None:
        raw_ids = payload.get('item_ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ValueError(empty_message)
        try:
            return {int(raw_id): None for raw_id in raw_ids}
        except (TypeError, ValueError):
            raise ValueError('Danh sách món không hợp lệ.')
    return None


def _split_selected_cart_lines(table, selected):
    """Tách phần số lượng được chọn thành dòng riêng ở cùng bàn, trả về id các dòng cần xử lý.

    Gọi khi đã khoá bàn và đang trong transaction. Phần đã báo bếp đi theo phần tách trước
    (tối đa bằng số lượng tách) để phần chưa báo bếp vẫn được báo khi thanh toán.
    Liên kết phiếu bếp ở lại dòng gốc.
    """
    lines = {
        line.id: line
        for line in TableCartItem.objects.filter(table=table, id__in=list(selected)).prefetch_related('toppings')
    }
    if len(lines) != len(selected):
        raise ValueError('Có món đã chọn không còn trong giỏ bàn, vui lòng tải lại.')
    ids = []
    for line_id, quantity in selected.items():
        line = lines[line_id]
        if quantity is None or quantity == line.quantity:
            ids.append(line_id)
            continue
        if quantity > line.quantity:
            raise ValueError(f'Số lượng chọn vượt quá số lượng của món {line.snapshot_product_name}.')
        moved_sent = min(quantity, line.kitchen_sent_quantity)
        toppings = list(line.toppings.all().order_by('id'))
        part = TableCartItem.objects.get(pk=line.pk)
        line.quantity -= quantity
        line.kitchen_sent_quantity -= moved_sent
        line.save(update_fields=['quantity', 'kitchen_sent_quantity', 'updated_at'])
        part.pk = None
        part.id = None
        part._state.adding = True
        part.quantity = quantity
        part.kitchen_sent_quantity = moved_sent
        part.save()
        TableCartItemTopping.objects.bulk_create([
            TableCartItemTopping(
                table_cart_item=part,
                topping_id=row.topping_id,
                snapshot_topping_name=row.snapshot_topping_name,
                snapshot_price=row.snapshot_price,
            )
            for row in toppings
        ])
        ids.append(part.id)
    return ids


@login_required
@staff_or_manager_required
@require_POST
@transaction.atomic
def api_table_cart_move_to(request, table_id):
    user = request.user
    from_table = _get_accessible_table_or_403(user, table_id)
    if not from_table:
        return _json_error('Không có quyền truy cập bàn này.', 403)

    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)

    to_table_id = payload.get('to_table_id')
    try:
        to_table_id = int(to_table_id)
    except (TypeError, ValueError):
        return _json_error('to_table_id không hợp lệ.', 400)
    if to_table_id == from_table.id:
        return _json_error('Bàn đích phải khác bàn hiện tại.', 400)

    to_table = _get_accessible_table_or_403(user, to_table_id)
    if not to_table:
        return _json_error('Không có quyền truy cập bàn đích.', 403)
    if to_table.store_id != from_table.store_id:
        return _json_error('Không thể chuyển giỏ giữa hai cửa hàng khác nhau.', 400)

    # Tách bàn: chỉ chuyển các món được chọn (cả dòng hoặc một phần số lượng). Không chọn = chuyển cả bàn.
    try:
        selected = _parse_selected_cart_items(payload, 'Chọn ít nhất 1 món để tách sang bàn khác.')
    except ValueError as exc:
        return _json_error(str(exc), 400)

    # Lock both tables in a stable order before reading their carts, including
    # empty carts, so moving and checkout cannot lose or duplicate items.
    list(DiningTable.objects.select_for_update().filter(
        pk__in=[from_table.pk, to_table.pk],
    ).order_by('pk'))
    selected_ids = None
    if selected is not None:
        if TableCartItem.objects.filter(table=from_table, id__in=list(selected), unit__isnull=True).exists():
            return _json_error('Item không hợp lệ (thiếu unit).', 400)
        try:
            selected_ids = set(_split_selected_cart_lines(from_table, selected))
        except ValueError as exc:
            return _rollback_error(str(exc), 400)
    items_qs = TableCartItem.objects.filter(table=from_table)
    if selected_ids is not None:
        items_qs = items_qs.filter(id__in=selected_ids)
    items = list(items_qs.select_related('unit', 'product').prefetch_related('toppings').order_by('id'))
    if selected_ids is not None and len(items) != len(selected_ids):
        return _json_error('Có món đã chọn không còn trong giỏ bàn, vui lòng tải lại.', 400)
    partial = selected_ids is not None and TableCartItem.objects.filter(table=from_table).exclude(
        id__in=selected_ids
    ).exists()
    merging = TableCartItem.objects.filter(table=to_table).exists()
    if not items:
        return JsonResponse(
            {
                'detail': 'Giỏ bàn đang trống.',
                'from_table': {'id': from_table.id, 'name': from_table.name},
                'to_table': {'id': to_table.id, 'name': to_table.name},
                'summary': _table_cart_summary(to_table),
            }
        )

    if any(not item.unit_id for item in items):
        return _json_error('Item không hợp lệ (thiếu unit).', 400)

    with transaction.atomic():
        for item in items:
            snapshot_toppings = [
                {
                    'topping_id': row.topping_id,
                    'name': row.snapshot_topping_name,
                    'price': row.snapshot_price,
                }
                for row in item.toppings.all().order_by('id')
            ]
            base_unit_price = get_effective_unit_price(unit=item.unit, store_id=to_table.store_id)
            target_item = _upsert_table_cart_item(
                tenant=user.tenant,
                store=to_table.store,
                table=to_table,
                unit=item.unit,
                quantity=item.quantity,
                base_unit_price=base_unit_price,
                snapshot_toppings=snapshot_toppings,
                note=item.note,
                source=item.source,
                qr_order=item.qr_order if item.qr_order_id else None,
                kitchen_sent_quantity=item.kitchen_sent_quantity,
                override_price=item.unit_price_snapshot if item.original_unit_price is not None else None,
                price_metadata=pricing.snapshot(item),
            )
            kitchen.move_kitchen_links(source_item=item, target_item=target_item)

        if partial:
            # Phiếu bếp vẫn mang tên bàn cũ; từng món đã báo bếp đi theo dòng giỏ qua move_kitchen_links.
            TableCartItem.objects.filter(id__in=[item.id for item in items]).delete()
        else:
            kitchen.move_open_tickets_to_table(from_table=from_table, to_table=to_table)
            TableCartItem.objects.filter(table=from_table).delete()

    if partial:
        verb, detail = 'Tách', f'Đã tách {len(items)} món sang {to_table.name}.'
    elif merging:
        verb, detail = 'Gộp', f'Đã gộp {from_table.name} vào {to_table.name}.'
    else:
        verb, detail = 'Chuyển', 'Đã chuyển giỏ sang bàn khác.'
    log_action(
        Action.TABLE_MOVE,
        request=request,
        store_id=from_table.store_id,
        obj=from_table,
        message=f'{verb} {len(items)} món từ {from_table.name} sang {to_table.name}',
        extra={'from_table_id': from_table.id, 'to_table_id': to_table.id, 'partial': partial, 'merge': merging},
    )

    return JsonResponse(
        {
            'detail': detail,
            'partial': partial,
            'merged': merging,
            'from_table': {'id': from_table.id, 'name': from_table.name},
            'to_table': {'id': to_table.id, 'name': to_table.name},
            'summary': _table_cart_summary(to_table),
        }
    )


def _rollback_error(message, status=400):
    """Trả lỗi và huỷ mọi thay đổi trong transaction.atomic() hiện tại (VD dòng món vừa tách)."""
    transaction.set_rollback(True)
    return _json_error(message, status)


VOID_REASON_REQUIRED_MESSAGE = 'Món đã báo bếp: vui lòng nhập lý do huỷ.'


def _void_reason(payload) -> str:
    return str((payload or {}).get('reason') or '').strip()[:200]


def _void_reason_missing(item: TableCartItem, new_quantity: int, reason: str) -> bool:
    """Huỷ bớt phần đã báo bếp (bếp có thể đã nấu) thì phải có lý do để đối soát."""
    return item.kitchen_sent_quantity > max(new_quantity, 0) and not reason


def _log_cart_void(request, item: TableCartItem, removed_quantity: int, reason: str = ''):
    sent_note = ' (đã báo bếp)' if item.kitchen_sent_quantity > 0 else ''
    reason_note = f'. Lý do: {reason}' if reason else ''
    log_action(
        Action.CART_VOID,
        request=request,
        store_id=item.store_id,
        object_type='Món trong giỏ bàn',
        message=f'{item.table.name}: huỷ {item.snapshot_product_name} x{removed_quantity}{sent_note}{reason_note}',
        extra={
            'table_id': item.table_id,
            'product_id': item.product_id,
            'quantity': removed_quantity,
            'kitchen_sent_quantity': item.kitchen_sent_quantity,
            'unit_price': str(item.unit_price_snapshot),
            'reason': reason,
        },
    )


@login_required
@staff_or_manager_required
@require_http_methods(['PATCH', 'DELETE'])
@transaction.atomic
def api_table_cart_item(request, table_id, item_id):
    user = request.user
    table = _get_accessible_table_or_403(user, table_id, lock=True)
    if not table:
        return _json_error('Không có quyền truy cập bàn này.', 403)

    item = get_object_or_404(
        TableCartItem.objects.select_related('table', 'unit').prefetch_related('toppings'),
        id=item_id,
        table=table,
    )

    if request.method == 'DELETE':
        reason = _void_reason(_parse_json_request(request))
        if _void_reason_missing(item, 0, reason):
            return JsonResponse({'detail': VOID_REASON_REQUIRED_MESSAGE, 'code': 'reason_required'}, status=400)
        with transaction.atomic():
            _log_cart_void(request, item, item.quantity, reason)
            kitchen.sync_kitchen_on_quantity_decrease(item, 0)
            item.delete()
        return JsonResponse({'detail': 'Đã xóa item khỏi bàn.', 'summary': _table_cart_summary(table)})

    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)
    reason = _void_reason(payload)

    note = payload.get('note')
    quantity = payload.get('quantity')
    topping_ids = payload.get('topping_ids') if 'topping_ids' in payload else None

    # Kiểm tra hết đầu vào trước khi đụng tới phiếu bếp, để request lỗi không huỷ nhầm món đã báo bếp.
    if quantity is not None:
        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            return _json_error('Số lượng không hợp lệ.', 400)
        if quantity > MAX_ITEM_QUANTITY:
            return _json_error(f'Số lượng mỗi món tối đa {MAX_ITEM_QUANTITY}.', 400)
        if _void_reason_missing(item, quantity, reason):
            return JsonResponse({'detail': VOID_REASON_REQUIRED_MESSAGE, 'code': 'reason_required'}, status=400)

    new_topping_rows = None
    if topping_ids is not None:
        if not user.tenant.show_topping_feature:
            return _json_error('Tính năng topping đang tắt.', 400)
        if not item.unit_id:
            return _json_error('Không thể cập nhật topping cho item không có unit.', 400)
        try:
            topping_links = _resolve_topping_links_for_unit(
                unit=item.unit,
                raw_topping_ids=topping_ids,
            )
        except ValueError as exc:
            return _json_error(str(exc), 400)
        new_topping_rows = _snapshot_rows_from_product_toppings(topping_links)
        new_unit_price = get_effective_unit_price(unit=item.unit, store_id=table.store_id) + calc_toppings_total(
            topping_links
        )

    if quantity is not None and quantity <= 0:
        with transaction.atomic():
            _log_cart_void(request, item, item.quantity, reason)
            kitchen.sync_kitchen_on_quantity_decrease(item, 0)
            item.delete()
        return JsonResponse({'detail': 'Đã xóa item khỏi bàn.', 'summary': _table_cart_summary(table)})

    price_metadata = None
    before_price = item.unit_price_snapshot
    before_metadata = pricing.snapshot(item)
    if 'override_price' in payload:
        if not item.unit_id:
            return _json_error('Món đã xoá khỏi danh mục, không thể chỉnh giá.')
        automatic = (
            new_unit_price if new_topping_rows is not None else
            get_effective_unit_price(unit=item.unit, store_id=table.store_id) +
            sum((top.snapshot_price for top in item.toppings.all()), Decimal('0'))
        )
        try:
            if payload['override_price'] is None:
                next_price, price_metadata = automatic, pricing.clear_snapshot()
            else:
                next_price = pricing.parse_price(payload['override_price'])
                price_metadata = pricing.new_snapshot(
                    tenant=user.tenant, user=user, original_price=automatic,
                    reason=payload.get('price_override_reason', ''),
                )
            if next_price * (quantity if quantity is not None else item.quantity) > MAX_MONEY_AMOUNT:
                raise pricing.PriceOverrideError('Thành tiền của món vượt giới hạn cho phép.')
        except pricing.PriceOverrideError as exc:
            return _json_error(str(exc), exc.status)

    voided_quantity = 0
    with transaction.atomic():
        note_changed = False
        if note is not None:
            new_note = str(note).strip()[:255]
            note_changed = new_note != item.note
            item.note = new_note

        if quantity is not None:
            voided_quantity = max(item.quantity - quantity, 0)
            kitchen.sync_kitchen_on_quantity_decrease(item, quantity)
            item.quantity = quantity

        if note_changed:
            kitchen.sync_kitchen_on_item_modified(item)

        update_fields = ['note', 'quantity', 'kitchen_sent_quantity', 'updated_at']
        if price_metadata is not None:
            item.unit_price_snapshot = next_price
            for key, value in price_metadata.items():
                setattr(item, key, value)
            update_fields.extend(['unit_price_snapshot', *pricing.SNAPSHOT_FIELDS])
        if new_topping_rows is not None:
            if price_metadata is None:
                if item.original_unit_price is None:
                    item.unit_price_snapshot = new_unit_price
                    update_fields.append('unit_price_snapshot')
                else:
                    item.original_unit_price = new_unit_price
                    update_fields.append('original_unit_price')
            if _topping_signature(new_topping_rows) != _table_item_topping_signature(item):
                kitchen.sync_kitchen_on_item_modified(item)
            item.save(update_fields=update_fields)
            _replace_table_item_toppings(table_item=item, snapshot_rows=new_topping_rows)
            item.refresh_from_db()
        else:
            item.save(update_fields=update_fields)
        if voided_quantity:
            _log_cart_void(request, item, voided_quantity, reason)
        if price_metadata is not None and (payload['override_price'] is not None or before_metadata['original_unit_price'] is not None):
            pricing.log_price_change(
                request, store_id=table.store_id, obj=item, before=before_price, after=item.unit_price_snapshot,
                metadata=before_metadata if payload['override_price'] is None else price_metadata,
                restored=payload['override_price'] is None,
                extra={'table_id': table.pk, 'table_name': table.name, 'product': item.snapshot_product_name,
                       'unit': item.snapshot_unit_name, 'quantity': item.quantity},
            )
    return JsonResponse({'item': _serialize_table_cart_item(item), 'summary': _table_cart_summary(table)})


@login_required
@staff_or_manager_required
@require_POST
def api_table_checkout(request, table_id):
    user = request.user
    table = _get_accessible_table_or_403(user, table_id)
    if not table:
        return _json_error('Không có quyền truy cập bàn này.', 403)

    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)

    table_extra = {'detail': 'Thanh toán bàn thành công.', 'table_status': 'empty'}
    request_id = _parse_client_request_id(payload)
    replayed = _find_replayed_order(user.tenant, request_id)
    if replayed:
        if replayed.store_id != table.store_id:
            return _json_error('Mã thanh toán đã được dùng cho giao dịch khác.', 400)
        return _checkout_response(replayed, replayed=True, extra=table_extra)

    try:
        payment_method, customer_paid, payment_reference = _parse_payment_fields(payload)
    except ValueError as exc:
        return _json_error(str(exc), 400)

    # Chia hoá đơn: chỉ thanh toán các món được chọn (cả dòng hoặc một phần số lượng), phần còn lại ở lại bàn.
    try:
        selected = _parse_selected_cart_items(payload, 'Chọn ít nhất 1 món để thanh toán.')
    except ValueError as exc:
        return _json_error(str(exc), 400)
    selected_ids = None

    try:
        with transaction.atomic():
            # Khoá bàn: hai máy (hoặc bấm đúp) thanh toán cùng bàn thì request sau chờ, rồi thấy giỏ đã trống.
            DiningTable.objects.select_for_update().filter(pk=table.pk).first()
            if selected is not None:
                try:
                    selected_ids = set(_split_selected_cart_lines(table, selected))
                except ValueError as exc:
                    return _rollback_error(str(exc), 400)
            cart_qs = TableCartItem.objects.filter(table=table)
            if selected_ids is not None:
                cart_qs = cart_qs.filter(id__in=selected_ids)
            cart_items = list(cart_qs.select_related('product', 'unit').prefetch_related('toppings'))
            if not cart_items:
                return _rollback_error('Bàn này chưa có món để thanh toán.', 400)
            if selected_ids is not None and len(cart_items) != len(selected_ids):
                return _rollback_error('Có món đã chọn không còn trong giỏ bàn, vui lòng tải lại.', 400)
            paid_ids = [item.id for item in cart_items]
            partial = TableCartItem.objects.filter(table=table).exclude(id__in=paid_ids).exists()
            if partial:
                table_extra = {
                    'detail': f'Đã thanh toán {len(paid_ids)} món, bàn còn món chưa thanh toán.',
                    'table_status': 'occupied',
                    'partial': True,
                }

            subtotal = Decimal('0')
            for item in cart_items:
                if item.original_unit_price is not None and not user.tenant.feature_price_override_enabled:
                    return _rollback_error('Tính năng chỉnh giá đang tắt. Vui lòng khôi phục giá gốc trước khi thanh toán.', 403)
                subtotal += item.unit_price_snapshot * item.quantity
                if subtotal > MAX_MONEY_AMOUNT:
                    return _rollback_error('Tổng tiền vượt giới hạn cho phép.')

            try:
                customer, promotion = _resolve_checkout_discounts(
                    tenant=user.tenant, store=table.store, payload=payload, subtotal=subtotal
                )
            except ValueError as exc:
                return _rollback_error(str(exc), 400)

            totals = calculate_order_totals(
                subtotal=subtotal, tax_rate=user.tenant.tax_rate, promotion=promotion, customer=customer
            )
            total_amount = totals['total_amount']
            if total_amount > MAX_MONEY_AMOUNT:
                return _rollback_error('Tổng tiền sau thuế vượt giới hạn cho phép.')

            if payment_method == Order.PaymentMethod.CASH and customer_paid < total_amount:
                return _rollback_error('Khách đưa chưa đủ tiền.', 400)

            if payment_method == Order.PaymentMethod.CARD and customer_paid <= 0:
                customer_paid = total_amount

            order = Order.objects.create(
                tenant=user.tenant,
                store=table.store,
                cashier=user,
                customer=customer,
                promotion=promotion,
                payment_method=payment_method,
                sale_channel=Order.SaleChannel.DINE_IN,
                table_name=table.name[:120],
                subtotal=subtotal,
                discount_amount=totals['discount_amount'],
                tax_rate=user.tenant.tax_rate,
                tax_amount=totals['tax_amount'],
                total_amount=total_amount,
                customer_paid=customer_paid,
                change_amount=customer_paid - total_amount,
                payment_reference=payment_reference,
                client_request_id=request_id,
                **_snapshot_promotion_fields(promotion),
                **_snapshot_tier_discount_fields(totals),
            )

            for item in cart_items:
                order_item = OrderItem.objects.create(
                    order=order,
                    product=item.product,
                    unit=item.unit,
                    snapshot_product_name=item.snapshot_product_name,
                    snapshot_unit_name=item.snapshot_unit_name,
                    unit_price=item.unit_price_snapshot,
                    quantity=item.quantity,
                    note=item.note,
                    line_total=item.unit_price_snapshot * item.quantity,
                    **pricing.snapshot(item),
                )
                OrderItemTopping.objects.bulk_create(
                    [
                        OrderItemTopping(
                            order_item=order_item,
                            topping_id=topping.topping_id,
                            snapshot_topping_name=topping.snapshot_topping_name,
                            snapshot_price=topping.snapshot_price,
                        )
                        for topping in item.toppings.all().order_by('id')
                    ]
                )

            kitchen_ticket = None
            if kitchen.kitchen_enabled(user.tenant):
                # Món đã thanh toán mà chưa báo bếp thì tự báo để bếp không bỏ sót.
                kitchen_ticket = kitchen.send_table_cart_to_kitchen(
                    table=table, user=user, order=order, item_ids=paid_ids
                )

            TableCartItem.objects.filter(id__in=paid_ids).delete()

            if customer:
                recompute_customer_stats(customer)
    except IntegrityError:
        replayed = _find_replayed_order(user.tenant, request_id)
        if replayed:
            if replayed.store_id != table.store_id:
                return _json_error('Mã thanh toán đã được dùng cho giao dịch khác.', 400)
            return _checkout_response(replayed, replayed=True, extra=table_extra)
        raise

    order = Order.objects.select_related('customer').get(pk=order.pk)
    _log_checkout(request, order)
    return _checkout_response(
        order,
        kitchen_ticket_id=kitchen_ticket.id if kitchen_ticket else None,
        status=201,
        extra=table_extra,
    )


@login_required
@staff_or_manager_required
@require_GET
def api_qr_orders(request):
    user = request.user
    if not user.tenant.show_qr_order_feature:
        return _json_error('Tính năng gọi món QR đang tắt.', 403)

    store = get_accessible_store_or_default(user, request.GET.get('store_id'))
    if not store:
        return _json_error('Store không hợp lệ hoặc không có quyền truy cập.', 403)

    qr_expiry.expire_stale_qr_orders(tenant=user.tenant, store=store)
    status = (request.GET.get('status') or 'pending').strip().upper()
    status_map = {
        'PENDING': QROrder.Status.PENDING,
        'APPROVED': QROrder.Status.APPROVED,
        'REJECTED': QROrder.Status.REJECTED,
        'CANCELLED': QROrder.Status.CANCELLED,
    }
    orders = QROrder.objects.filter(tenant=user.tenant, store=store)
    if status == 'AWAITING_PAYMENT':
        # Đơn mang đi đã duyệt, chờ khách tới lấy và thu tiền.
        orders = orders.filter(
            status=QROrder.Status.APPROVED,
            order_type=QROrder.OrderType.TAKEAWAY,
            sale_order__isnull=True,
        )
    else:
        orders = orders.filter(status=status_map.get(status, QROrder.Status.PENDING))

    orders = (
        orders
        .select_related('table', 'rejected_by')
        .prefetch_related('items', 'items__toppings')
        .order_by('-created_at')
    )

    payload = []
    for order in orders:
        items_payload = []
        total = Decimal('0')
        for item in order.items.all():
            line_total = item.unit_price_snapshot * item.quantity
            total += line_total
            toppings = _serialize_topping_rows(item.toppings.all().order_by('id'))
            items_payload.append(
                {
                    'product_id': item.product_id,
                    'unit_id': item.unit_id,
                    'name': item.snapshot_product_name,
                    'size': item.snapshot_unit_name,
                    'price': float(item.unit_price_snapshot),
                    'qty': item.quantity,
                    'note': item.note,
                    'line_total': float(line_total),
                    'toppings': toppings,
                }
            )

        row = {
            'id': order.id,
            'status': order.status,
            'table_id': order.table_id,
            'table_name': order.display_label,
            'order_type': order.order_type,
            'customer_name': order.customer_name,
            'customer_phone': order.customer_phone,
            'customer_note': order.customer_note,
            'created_at': order.created_at.isoformat(),
            'time': timezone.localtime(order.created_at).strftime('%H:%M'),
            'total': float(total),
            'items': items_payload,
        }
        if order.status == QROrder.Status.REJECTED:
            row['rejection_reason'] = order.rejection_reason or ''
            row['rejected_by'] = order.rejected_by.get_username() if order.rejected_by_id else ''
        payload.append(row)

    return JsonResponse({'store': {'id': store.id, 'name': store.name}, 'orders': payload})


@login_required
@staff_or_manager_required
@require_POST
def api_qr_order_approve(request, order_id):
    user = request.user
    if not user.tenant.show_qr_order_feature:
        return _json_error('Tính năng gọi món QR đang tắt.', 403)

    with transaction.atomic():
        order = get_object_or_404(
            # The nullable table relation uses an outer join; PostgreSQL must
            # lock only the QR order, not the nullable side of that join.
            QROrder.objects.select_for_update(of=('self',))
            .select_related('table', 'store')
            .prefetch_related('items', 'items__toppings'),
            id=order_id,
            tenant=user.tenant,
        )

        if not get_user_accessible_stores(user).filter(id=order.store_id).exists():
            return _json_error('Không có quyền duyệt đơn QR của cửa hàng này.', 403)

        if order.status == QROrder.Status.APPROVED:
            return JsonResponse({'detail': 'Đơn đã được duyệt trước đó.', 'status': order.status})
        if order.status == QROrder.Status.REJECTED:
            return _json_error('Đơn đã bị từ chối nên không thể duyệt.', 400)
        if order.status == QROrder.Status.CANCELLED:
            return _json_error('Đơn đã bị khách hủy nên không thể duyệt.', 400)
        if qr_expiry.is_expired(order):
            # FNB-11: ghi nhận huỷ (không rollback) rồi báo cho thu ngân.
            qr_expiry.expire_stale_qr_orders(id=order.id)
            return _json_error(qr_expiry.QR_ORDER_EXPIRED_REASON + ' Khách cần đặt lại đơn.', 400)

        use_kitchen = kitchen.kitchen_enabled(user.tenant)
        if order.is_takeaway:
            _approve_takeaway_qr_order(order=order, user=user, use_kitchen=use_kitchen)
        else:
            _approve_dine_in_qr_order(order=order, user=user, use_kitchen=use_kitchen)
        log_action(
            Action.QR_APPROVE,
            request=request,
            store_id=order.store_id,
            obj=order,
            object_type='Đơn QR',
            message=f'Duyệt đơn QR #{order.id} ({order.table.name if order.table_id else "mang đi"})',
        )

    return _qr_order_approved_response(order)


def _approve_dine_in_qr_order(*, order, user, use_kitchen):
    """Đơn tại bàn: đưa món vào giỏ của bàn (và báo bếp nếu bật)."""
    # Lock the table separately so concurrent approvals don't overwrite cart
    # quantities, without locking the nullable side of an outer join.
    order.table = DiningTable.objects.select_for_update().get(pk=order.table_id)
    kitchen_rows = []
    for qr_item in order.items.all():
        if not qr_item.unit_id or not qr_item.product_id:
            continue
        snapshot_toppings = _snapshot_rows_from_qr_item_toppings(qr_item)
        topping_total = Decimal('0')
        for row in snapshot_toppings:
            topping_total += row['price']
        base_unit_price = qr_item.unit_price_snapshot - topping_total
        cart_item = _upsert_table_cart_item(
            tenant=order.tenant,
            store=order.store,
            table=order.table,
            unit=qr_item.unit,
            quantity=qr_item.quantity,
            base_unit_price=base_unit_price,
            snapshot_toppings=snapshot_toppings,
            note=qr_item.note,
            source=TableCartItem.Source.QR,
            qr_order=order,
            kitchen_sent_quantity=qr_item.quantity if use_kitchen else 0,
        )
        if use_kitchen:
            kitchen_rows.append(
                {
                    'table_cart_item': cart_item,
                    'product_id': qr_item.product_id,
                    'name': qr_item.snapshot_product_name,
                    'unit_name': qr_item.snapshot_unit_name,
                    'toppings_text': kitchen.toppings_text(row['name'] for row in snapshot_toppings),
                    'quantity': qr_item.quantity,
                    'note': qr_item.note,
                }
            )

    if use_kitchen:
        kitchen.create_kitchen_ticket(
            tenant=order.tenant,
            store=order.store,
            source=KitchenTicket.Source.QR,
            table=order.table,
            qr_order=order,
            created_by=user,
            rows=kitchen_rows,
        )

    _mark_qr_order_approved(order, user)


def _mark_qr_order_approved(order, user):
    order.status = QROrder.Status.APPROVED
    order.approved_by = user
    order.resolved_at = timezone.now()
    order.save(update_fields=['status', 'approved_by', 'resolved_at', 'updated_at'])


def _approve_takeaway_qr_order(*, order, user, use_kitchen):
    """Đơn mang đi: báo bếp ngay, tiền thu sau ở POS (checkout kèm qr_order_id)."""
    if use_kitchen:
        rows = []
        for qr_item in order.items.all():
            if not qr_item.product_id:
                continue
            rows.append(
                {
                    'product_id': qr_item.product_id,
                    'name': qr_item.snapshot_product_name,
                    'unit_name': qr_item.snapshot_unit_name,
                    'toppings_text': kitchen.toppings_text(
                        row['name'] for row in _snapshot_rows_from_qr_item_toppings(qr_item)
                    ),
                    'quantity': qr_item.quantity,
                    'note': qr_item.note,
                }
            )
        if rows:
            kitchen.create_kitchen_ticket(
                tenant=order.tenant,
                store=order.store,
                source=KitchenTicket.Source.TAKEAWAY,
                table_name=order.display_label,
                qr_order=order,
                created_by=user,
                rows=rows,
            )
    _mark_qr_order_approved(order, user)


def _qr_order_approved_response(order):
    notify_qr_order_changed(
        store_id=order.store_id,
        order_id=order.id,
        status=order.status,
        reason='approved',
    )
    return JsonResponse(
        {
            'detail': 'Đã duyệt đơn QR.',
            'status': order.status,
            'table_id': order.table_id,
            'order_type': order.order_type,
        }
    )


@login_required
@staff_or_manager_required
@require_POST
def api_qr_order_reject(request, order_id):
    user = request.user
    if not user.tenant.show_qr_order_feature:
        return _json_error('Tính năng gọi món QR đang tắt.', 403)

    payload = _parse_json_request(request)
    if payload is None:
        payload = {}
    reason = (payload.get('reason') or '').strip()
    if len(reason) > 500:
        return _json_error('Lý do không được quá 500 ký tự.', 400)

    with transaction.atomic():
        order = get_object_or_404(
            QROrder.objects.select_for_update().select_related('store'),
            id=order_id,
            tenant=user.tenant,
        )

        if not get_user_accessible_stores(user).filter(id=order.store_id).exists():
            return _json_error('Không có quyền từ chối đơn QR của cửa hàng này.', 403)

        if order.status == QROrder.Status.REJECTED:
            return JsonResponse({'detail': 'Đơn đã bị từ chối trước đó.', 'status': order.status})
        if order.status == QROrder.Status.APPROVED:
            return _json_error('Đơn đã được duyệt nên không thể từ chối.', 400)
        if order.status == QROrder.Status.CANCELLED:
            return _json_error('Đơn đã bị khách hủy nên không thể từ chối.', 400)

        if not reason:
            return _json_error('Vui lòng chọn hoặc nhập lý do từ chối.', 400)

        order.status = QROrder.Status.REJECTED
        order.rejected_by = user
        order.rejection_reason = reason
        order.resolved_at = timezone.now()
        order.save(
            update_fields=['status', 'rejected_by', 'rejection_reason', 'resolved_at', 'updated_at']
        )

    log_action(
        Action.QR_REJECT,
        request=request,
        store_id=order.store_id,
        obj=order,
        object_type='Đơn QR',
        message=f'Từ chối đơn QR-{order.id} ({order.display_label}): {reason}',
    )
    notify_qr_order_changed(
        store_id=order.store_id,
        order_id=order.id,
        status=order.status,
        reason='rejected',
    )
    return JsonResponse({'detail': 'Đã từ chối đơn QR.', 'status': order.status})


KITCHEN_DONE_TICKETS_LIMIT = 40


def _kitchen_disabled_error():
    return _json_error('Tính năng màn hình bếp đang tắt.', 403)


@login_required
@kitchen_access_required
def kitchen_page(request):
    if not kitchen.kitchen_enabled(request.user.tenant):
        raise PermissionDenied('Tính năng màn hình bếp đang tắt. Quản lý có thể bật ở Cấu hình tính năng.')
    stores = list(get_user_accessible_stores(request.user))
    default_store = get_accessible_store_or_default(request.user)
    return render(
        request,
        'App_Sales/kitchen.html',
        {
            'stores': stores,
            'default_store_id': default_store.id if default_store else None,
            # Giờ trên phiếu hiển thị theo giờ cửa hàng, không theo múi giờ của máy/trình duyệt ở bếp.
            'store_time_zone': settings.TIME_ZONE,
        },
    )


@login_required
@kitchen_access_required
@require_GET
def api_kitchen_tickets(request):
    user = request.user
    if not kitchen.kitchen_enabled(user.tenant):
        return _kitchen_disabled_error()

    store = get_accessible_store_or_default(user, request.GET.get('store_id'))
    if not store:
        return _json_error('Store không hợp lệ hoặc không có quyền truy cập.', 403)

    base_qs = (
        KitchenTicket.objects.filter(tenant=user.tenant, store=store)
        .select_related('order', 'created_by')
        .prefetch_related('items')
    )
    active_qs = base_qs.filter(completed_at__isnull=True).order_by('created_at', 'id')

    scope = (request.GET.get('scope') or 'active').strip()
    if scope == 'done':
        tz = timezone.get_current_timezone()
        start_dt = timezone.make_aware(datetime.combine(timezone.localdate(), time.min), tz)
        tickets_qs = base_qs.filter(completed_at__gte=start_dt).order_by('-completed_at', '-id')[
            :KITCHEN_DONE_TICKETS_LIMIT
        ]
    else:
        scope = 'active'
        tickets_qs = active_qs

    return JsonResponse(
        {
            'store': {'id': store.id, 'name': store.name},
            'scope': scope,
            'active_count': active_qs.count(),
            'tickets': [kitchen.serialize_kitchen_ticket(ticket) for ticket in tickets_qs],
        }
    )


def _get_kitchen_ticket_for_user(user, ticket_id, *, lock=False):
    qs = KitchenTicket.objects.filter(tenant=user.tenant)
    if lock:
        qs = qs.select_for_update()
    ticket = get_object_or_404(qs, id=ticket_id)
    if not get_user_accessible_stores(user).filter(id=ticket.store_id).exists():
        return None
    return ticket


@login_required
@kitchen_access_required
@require_POST
def api_kitchen_item_status(request, item_id):
    user = request.user
    if not kitchen.kitchen_enabled(user.tenant):
        return _kitchen_disabled_error()

    payload = _parse_json_request(request)
    if payload is None:
        return _json_error('Payload JSON không hợp lệ.', 400)

    status = str(payload.get('status') or '').strip().upper()
    allowed = {
        KitchenTicketItem.Status.PENDING,
        KitchenTicketItem.Status.PREPARING,
        KitchenTicketItem.Status.DONE,
    }
    if status not in allowed:
        return _json_error('Trạng thái không hợp lệ.', 400)

    with transaction.atomic():
        kitchen_item = get_object_or_404(
            KitchenTicketItem.objects.select_for_update().select_related('ticket'),
            id=item_id,
            ticket__tenant=user.tenant,
        )
        if not get_user_accessible_stores(user).filter(id=kitchen_item.ticket.store_id).exists():
            return _json_error('Không có quyền cập nhật phiếu bếp của cửa hàng này.', 403)
        if kitchen_item.status == KitchenTicketItem.Status.CANCELLED:
            return _json_error('Món này đã bị huỷ.', 400)
        previous_status = kitchen_item.status
        kitchen.set_kitchen_item_status(kitchen_item, status)
        if previous_status != status:
            log_action(
                Action.KITCHEN_STATUS,
                request=request,
                store_id=kitchen_item.ticket.store_id,
                obj=kitchen_item,
                message=(
                    f'Bếp: {kitchen_item.snapshot_product_name} x{kitchen_item.quantity} '
                    f'({kitchen_item.ticket.table_name}) → {kitchen_item.get_status_display()}'
                ),
            )
        ticket = KitchenTicket.objects.select_related('order', 'created_by').prefetch_related('items').get(
            id=kitchen_item.ticket_id
        )

    return JsonResponse({'ticket': kitchen.serialize_kitchen_ticket(ticket)})


@login_required
@kitchen_access_required
@require_POST
def api_kitchen_ticket_complete(request, ticket_id):
    user = request.user
    if not kitchen.kitchen_enabled(user.tenant):
        return _kitchen_disabled_error()

    with transaction.atomic():
        ticket = _get_kitchen_ticket_for_user(user, ticket_id, lock=True)
        if not ticket:
            return _json_error('Không có quyền cập nhật phiếu bếp của cửa hàng này.', 403)
        completed = kitchen.complete_kitchen_ticket(ticket)
        if completed:
            log_action(
                Action.KITCHEN_STATUS,
                request=request,
                store_id=ticket.store_id,
                obj=ticket,
                message=f'Bếp: xong cả phiếu #{ticket.id} ({ticket.table_name}, {completed} món)',
            )
        ticket = KitchenTicket.objects.select_related('order', 'created_by').prefetch_related('items').get(id=ticket.id)

    return JsonResponse({'ticket': kitchen.serialize_kitchen_ticket(ticket)})


@login_required
@staff_or_manager_required
@require_POST
@transaction.atomic
def api_table_kitchen_send(request, table_id):
    user = request.user
    if not kitchen.kitchen_enabled(user.tenant):
        return _kitchen_disabled_error()

    table = _get_accessible_table_or_403(user, table_id, lock=True)
    if not table:
        return _json_error('Không có quyền truy cập bàn này.', 403)

    with transaction.atomic():
        ticket = kitchen.send_table_cart_to_kitchen(table=table, user=user)

    if not ticket:
        return JsonResponse({'detail': 'Không có món mới cần báo bếp.', 'ticket_id': None})
    sent_qty = sum(row.quantity for row in ticket.items.all())
    return JsonResponse(
        {
            'detail': f'Đã báo bếp {sent_qty} món cho {table.name}.',
            'ticket_id': ticket.id,
        },
        status=201,
    )


# --- In hoá đơn / phiếu tạm tính / phiếu bếp ------------------------------------------------


def _is_autoprint(request) -> bool:
    return request.GET.get('autoprint') == '1'


def _register_print(request, obj) -> int | None:
    """
    Lần in thật (autoprint=1) thì tăng bộ đếm. Trả về số thứ tự bản in lại (>= 2) để in dấu
    "Bản in lại", hoặc 0 nếu là bản in đầu tiên. Xem trước không tăng bộ đếm và không đóng dấu
    (trước đây mở xem hoá đơn vừa in tự động đã hiện "BẢN IN LẠI (lần 2)"); thanh công cụ báo số lần đã in.

    Tự in (first_only=1) chỉ in khi chưa máy nào in: POS và màn hình bếp cùng bật tự in, hoặc 2 màn hình
    bếp, trước đây đều in và tờ thứ hai bị đóng dấu "IN LẠI". Trả về None khi máy khác đã in trước.
    """
    if not _is_autoprint(request):
        return 0
    if request.GET.get('first_only') == '1':
        claimed = type(obj).objects.filter(pk=obj.pk, print_count=0).update(print_count=1)
        return 0 if claimed else None
    type(obj).objects.filter(pk=obj.pk).update(print_count=F('print_count') + 1)
    obj.refresh_from_db(fields=['print_count'])
    return obj.print_count if obj.print_count > 1 else 0


def _print_skipped(request):
    # Trang rỗng báo cho eapp_print.js gỡ iframe, để hàng đợi in chạy tiếp mà không mở hộp thoại in.
    return render(request, 'App_Sales/print/skipped.html')


def _print_row(*, name, unit, toppings, quantity, unit_price, note=''):
    return {
        'name': name,
        'unit': unit,
        'toppings': [top for top in toppings if top],
        'quantity': quantity,
        'unit_price': unit_price,
        'line_total': unit_price * quantity,
        'note': note,
    }


def _get_accessible_order_or_403(user, order_id):
    order = get_object_or_404(
        Order.objects.select_related('store', 'cashier', 'customer', 'tenant'),
        id=order_id,
        tenant=user.tenant,
    )
    if not get_user_accessible_stores(user).filter(id=order.store_id).exists():
        raise PermissionDenied('Không có quyền truy cập đơn của cửa hàng này.')
    return order


@login_required
@staff_or_manager_required
@require_GET
@xframe_options_sameorigin
def order_receipt_print(request, order_id):
    order = _get_accessible_order_or_403(request.user, order_id)
    reprint_no = _register_print(request, order)
    if reprint_no is None:
        return _print_skipped(request)
    if reprint_no and _is_autoprint(request):
        log_action(
            Action.ORDER_REPRINT,
            request=request,
            store_id=order.store_id,
            obj=order,
            object_type='Đơn bán',
            message=f'In lại hoá đơn {order.order_code} (lần {reprint_no})',
        )
    items = order.items.prefetch_related('toppings').order_by('id')
    rows = [
        _print_row(
            name=item.snapshot_product_name,
            unit=item.snapshot_unit_name,
            toppings=[top.snapshot_topping_name for top in item.toppings.all()],
            quantity=item.quantity,
            unit_price=item.unit_price,
            note=item.note,
        )
        for item in items
    ]
    return render(
        request,
        'App_Sales/print/receipt.html',
        {
            'order': order,
            'store': order.store,
            'brand_name': order.tenant.name,
            'rows': rows,
            'refunds': order.refunds.order_by('created_at', 'id'),
            'reprint_no': reprint_no,
            'printed_count': 0 if _is_autoprint(request) else order.print_count,
        },
    )


@login_required
@staff_or_manager_required
@require_GET
@xframe_options_sameorigin
def table_bill_print(request, table_id):
    table = _get_accessible_table_or_403(request.user, table_id)
    if not table:
        raise PermissionDenied('Không có quyền truy cập bàn này.')
    items = (
        TableCartItem.objects.filter(table=table)
        .prefetch_related('toppings')
        .order_by('created_at', 'id')
    )
    rows = [
        _print_row(
            name=item.snapshot_product_name,
            unit=item.snapshot_unit_name,
            toppings=[top.snapshot_topping_name for top in item.toppings.all()],
            quantity=item.quantity,
            unit_price=item.unit_price_snapshot,
            note=item.note,
        )
        for item in items
    ]
    subtotal = sum((row['line_total'] for row in rows), Decimal('0'))
    # Tạm tính chưa gồm khuyến mãi / ưu đãi hạng (chọn lúc thanh toán), nhưng gồm thuế theo cấu hình.
    totals = calculate_order_totals(subtotal=subtotal, tax_rate=table.tenant.tax_rate)
    return render(
        request,
        'App_Sales/print/table_bill.html',
        {
            'table': table,
            'store': table.store,
            'rows': rows,
            'subtotal': subtotal,
            'tax_percent': table.tenant.tax_percent,
            'tax_amount': totals['tax_amount'],
            'total_amount': totals['total_amount'],
            'printed_at': timezone.now(),
        },
    )


@login_required
@kitchen_access_required
@require_GET
@xframe_options_sameorigin
def kitchen_ticket_print(request, ticket_id):
    if not kitchen.kitchen_enabled(request.user.tenant):
        raise PermissionDenied('Tính năng màn hình bếp đang tắt.')
    ticket = _get_kitchen_ticket_for_user(request.user, ticket_id)
    if not ticket:
        raise PermissionDenied('Không có quyền xem phiếu bếp của cửa hàng này.')
    reprint_no = _register_print(request, ticket)
    if reprint_no is None:
        return _print_skipped(request)
    if reprint_no and _is_autoprint(request):
        log_action(
            Action.KITCHEN_REPRINT,
            request=request,
            store_id=ticket.store_id,
            obj=ticket,
            message=f'In lại phiếu bếp #{ticket.id} ({ticket.table_name}) lần {reprint_no}',
        )
    items = list(ticket.items.all().order_by('id'))
    return render(
        request,
        'App_Sales/print/kitchen_ticket.html',
        {
            'ticket': ticket,
            'store': ticket.store,  # cỡ chữ theo Mẫu phiếu của cửa hàng
            'items': items,
            'total_quantity': sum(
                item.quantity for item in items if item.status != KitchenTicketItem.Status.CANCELLED
            ),
            'reprint_no': reprint_no,
            'printed_count': 0 if _is_autoprint(request) else ticket.print_count,
        },
    )


@login_required
@kitchen_access_required
@require_GET
def print_help_page(request):
    return render(request, 'App_Sales/print_help.html')


@login_required
@kitchen_access_required
@require_GET
@xframe_options_sameorigin
def print_test_page(request):
    # Phiếu in thử để chỉnh máy in / khổ giấy: dữ liệu mẫu, không ghi gì vào hệ thống.
    sample = [
        ('Cà phê sữa đá', 'Ly lớn', ['Thêm shot espresso'], 2, Decimal('35000'), 'Ít đá'),
        ('Trà đào cam sả', 'Ly vừa', [], 1, Decimal('45000'), ''),
        ('Bánh mì thịt nướng', '', [], 3, Decimal('25000'), ''),
    ]
    rows = [
        _print_row(name=name, unit=unit, toppings=toppings, quantity=qty, unit_price=price, note=note)
        for name, unit, toppings, qty, price, note in sample
    ]
    # store_id: tab Mẫu phiếu xem trước đúng cửa hàng đang chọn; không có / không được phép thì dùng cửa hàng mặc định.
    raw_store_id = request.GET.get('store_id', '')
    store = None
    if raw_store_id.isdigit():
        store = get_user_accessible_stores(request.user).filter(id=int(raw_store_id)).first()
    return render(
        request,
        'App_Sales/print/test_page.html',
        {
            'store': store or get_accessible_store_or_default(request.user),
            'rows': rows,
            'total_amount': sum((row['line_total'] for row in rows), Decimal('0')),
            'printed_at': timezone.now(),
        },
    )


@login_required
@kitchen_access_required
@require_http_methods(['GET', 'POST'])
def api_store_print_settings(request, store_id):
    # Mẫu phiếu in theo cửa hàng (tab Mẫu phiếu ở Thiết lập POS / màn hình bếp): ai cũng xem, quản lý mới sửa.
    store = get_user_accessible_stores(request.user).filter(id=store_id).first()
    if not store:
        return _json_error('Không có quyền truy cập cửa hàng này.', 403)
    if request.method == 'POST':
        if not request.user.is_manager:
            return _json_error('Chỉ quản lý được sửa mẫu phiếu in.', 403)
        payload = _parse_json_request(request)
        if payload is None:
            return _json_error('Dữ liệu không hợp lệ.')
        store.print_settings = normalize_print_settings({**store.print_options, **payload})
        store.save(update_fields=['print_settings', 'updated_at'])
        log_action(
            Action.OBJECT_UPDATE,
            request=request,
            store_id=store.id,
            obj=store,
            object_type='Cửa hàng',
            message=f'Sửa mẫu phiếu in của {store.name}',
        )
    return JsonResponse({'store_id': store.id, 'store_name': store.name, 'settings': store.print_options})


# --- Ca làm việc ------------------------------------------------------------------------------

SHIFTS_PER_PAGE = 15


MAX_SHIFT_CASH = Decimal('10000000000')


def _parse_money(raw, *, label='Số tiền') -> Decimal:
    """Nhận '1.500.000', '1500000', '1 500 000' -> Decimal. Chuỗi rỗng = 0.

    Chữ hoặc số âm báo lỗi thay vì ép về 0 / bỏ dấu ('abc' -> 0đ, '-500' -> 500đ).
    """
    text = str(raw or '').strip()
    if not text:
        return Decimal('0')
    if text.startswith('-'):
        raise ValidationError(f'{label} không được âm.')
    if not re.fullmatch(r'[0-9][0-9.,\s]*(đ|₫|vnđ|vnd)?', text, flags=re.IGNORECASE):
        raise ValidationError(f'{label} chỉ được nhập số (VD: 500.000).')
    amount = Decimal(re.sub(r'[^0-9]', '', text) or '0')
    if amount > MAX_SHIFT_CASH:
        raise ValidationError(f'{label} quá lớn, vui lòng kiểm tra lại.')
    return amount


def _serialize_shift(shift: Shift | None):
    if not shift:
        return None
    return {
        'id': shift.id,
        'store_id': shift.store_id,
        'opened_at': timezone.localtime(shift.opened_at).isoformat(),
        'opened_by': shift.opened_by.username if shift.opened_by_id else '',
        'opening_cash': float(shift.opening_cash),
    }


SHIFT_DISABLED_MESSAGE = 'Tính năng ca làm việc đang tắt. Quản lý có thể bật ở Cấu hình tính năng.'


@login_required
@staff_or_manager_required
@require_http_methods(['GET', 'POST'])
def shifts_page(request):
    user = request.user
    if not shifts.shift_enabled(user.tenant):
        raise PermissionDenied(SHIFT_DISABLED_MESSAGE)
    stores_qs = get_user_accessible_stores(user)
    store = get_accessible_store_or_default(user, request.POST.get('store_id') or request.GET.get('store_id'))
    if not store:
        raise PermissionDenied('Tài khoản chưa được cấp cửa hàng.')

    if request.method == 'POST':
        action = request.POST.get('action')
        note = request.POST.get('note') or ''
        try:
            if action == 'open':
                opened = shifts.open_shift(
                    store=store,
                    user=user,
                    opening_cash=_parse_money(request.POST.get('opening_cash'), label='Tiền đầu ca'),
                    note=note,
                )
                messages.success(request, f'Đã mở ca #{opened.id} tại {store.name}.')
            elif action == 'close':
                current = shifts.get_open_shift(store)
                if not current:
                    raise ValidationError('Cửa hàng chưa có ca đang mở.')
                if not (request.POST.get('counted_cash') or '').strip():
                    raise ValidationError('Vui lòng nhập số tiền mặt thực đếm trong két.')
                closed = shifts.close_shift(
                    shift=current,
                    user=user,
                    counted_cash=_parse_money(request.POST.get('counted_cash'), label='Tiền mặt thực đếm'),
                    note=note,
                )
                messages.success(request, f'Đã chốt ca #{closed.id}.')
                return redirect(f"{reverse('App_Sales:shifts')}?store_id={store.id}&print_shift={closed.id}")
            else:
                raise ValidationError('Thao tác không hợp lệ.')
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
        return redirect(f"{reverse('App_Sales:shifts')}?store_id={store.id}")

    current = shifts.get_open_shift(store)
    summary = shifts.compute_shift_summary(current) if current else None
    history = (
        Shift.objects.filter(tenant=user.tenant, store__in=stores_qs)
        .select_related('store', 'opened_by', 'closed_by')
        .order_by('-opened_at', '-id')
    )
    history_page = Paginator(history, SHIFTS_PER_PAGE).get_page(request.GET.get('page'))
    print_shift = (request.GET.get('print_shift') or '').strip()
    return render(
        request,
        'App_Sales/shifts.html',
        {
            'stores': list(stores_qs),
            'store': store,
            'current_shift': current,
            'summary': summary,
            'history_page': history_page,
            'history_query_string': f'store_id={store.id}',
            'print_shift_id': int(print_shift) if print_shift.isdigit() else None,
        },
    )


def _get_accessible_shift_or_403(user, shift_id):
    shift = get_object_or_404(
        Shift.objects.select_related('store', 'opened_by', 'closed_by'),
        id=shift_id,
        tenant=user.tenant,
    )
    if not get_user_accessible_stores(user).filter(id=shift.store_id).exists():
        raise PermissionDenied('Không có quyền xem ca của cửa hàng này.')
    return shift


@login_required
@staff_or_manager_required
@require_GET
@xframe_options_sameorigin
def shift_report_print(request, shift_id):
    if not shifts.shift_enabled(request.user.tenant):
        raise PermissionDenied(SHIFT_DISABLED_MESSAGE)
    shift = _get_accessible_shift_or_403(request.user, shift_id)
    if shift.is_open:
        summary = shifts.compute_shift_summary(shift)
    else:
        # Ca đã chốt: dùng số liệu đã chốt, không tính lại.
        summary = {
            'order_count': shift.order_count,
            'gross_sales': shift.gross_sales,
            'cash_sales': shift.cash_sales,
            'card_sales': shift.card_sales,
            'discount_total': shift.discount_total,
            'refund_total': shift.refund_total,
            'cash_refunds': shift.cash_refunds,
            'net_sales': shift.gross_sales - shift.refund_total,
            'expected_cash': shift.expected_cash,
            'end': shift.closed_at,
        }
    return render(
        request,
        'App_Sales/print/shift_report.html',
        {
            'shift': shift,
            'summary': summary,
            'items': shifts.shift_item_breakdown(shift),
        },
    )


@login_required
@staff_or_manager_required
@require_GET
def api_shift_current(request):
    if not shifts.shift_enabled(request.user.tenant):
        return _json_error(SHIFT_DISABLED_MESSAGE, 403)
    store = get_accessible_store_or_default(request.user, request.GET.get('store_id'))
    if not store:
        return _json_error('Store không hợp lệ hoặc không có quyền truy cập.', 403)
    return JsonResponse({'store_id': store.id, 'shift': _serialize_shift(shifts.get_open_shift(store))})
