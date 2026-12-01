"""Logic seed dữ liệu demo (dùng bởi management command và admin phục hồi demo)."""
from __future__ import annotations

import io
import shutil
from argparse import BooleanOptionalAction
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import qrcode
from django.conf import settings
from django.core.files.base import ContentFile
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone as django_timezone

from App_Catalog.models import Category, Product, ProductTopping, ProductUnit, StoreCategory, StoreProduct, Topping
from App_Catalog.product_image_utils import clear_product_uploaded_images
from App_Core.tenant_media_paths import tenant_dir
from App_Sales.models import DiningTable, Order, QROrder, QROrderItem, QROrderItemTopping
from App_Sales.services import get_effective_unit_price
from App_Tenant.models import Store, Tenant, UserStoreAccess


def _write_success(stdout, style, msg: str) -> None:
    if stdout is None:
        return
    if style:
        stdout.write(style.SUCCESS(msg))
    else:
        stdout.write(msg + '\n')


def _write_line(stdout, msg: str) -> None:
    if stdout is None:
        return
    stdout.write(msg + '\n')


def _sync_access(user, store_names, default_store_name, store_map):
    allowed_ids = [store_map[name].id for name in store_names]
    UserStoreAccess.objects.filter(user=user).exclude(store_id__in=allowed_ids).delete()

    for store_name in store_names:
        UserStoreAccess.objects.update_or_create(
            user=user,
            store=store_map[store_name],
            defaults={'is_default': store_name == default_store_name},
        )

    UserStoreAccess.objects.filter(user=user).exclude(store=store_map[default_store_name]).update(is_default=False)


DEMO_PAYMENT_BANK_NAME = 'Ngân hàng mẫu (demo)'
DEMO_PAYMENT_ACCOUNT_NAME = 'EAPP DEMO - KHONG CHUYEN KHOAN'
DEMO_PAYMENT_ACCOUNT_NUMBER = '0000000000'
DEMO_PAYMENT_QR_TEXT = 'eApp FnB demo: QR mau, khong dung de chuyen khoan.'


def _demo_payment_qr_png() -> bytes:
    buffer = io.BytesIO()
    qrcode.make(DEMO_PAYMENT_QR_TEXT, box_size=8, border=2).save(buffer, format='PNG')
    return buffer.getvalue()


def _seed_pending_qr_orders(*, tenant, store_map):
    stores = list(store_map.values())
    for store_index, store in enumerate(stores, start=1):
        tables = list(DiningTable.objects.filter(store=store, is_active=True).order_by('display_order')[:2])
        if not tables:
            continue

        for idx, table in enumerate(tables, start=1):
            qr_order = QROrder.objects.create(
                tenant=tenant,
                store=store,
                table=table,
                status=QROrder.Status.PENDING,
                customer_note=f'[seed] Đơn demo {store_index}-{idx}',
            )

            units = list(
                ProductUnit.objects.filter(
                    product__tenant=tenant,
                    product__is_active=True,
                    is_active=True,
                    product__store_links__store=store,
                    product__store_links__is_available=True,
                )
                .select_related('product')
                .order_by('id')[:3]
            )

            for unit_idx, unit in enumerate(units, start=1):
                quantity = 1 + (unit_idx % 2)
                price = get_effective_unit_price(unit=unit, store_id=store.id)
                qr_item = QROrderItem.objects.create(
                    qr_order=qr_order,
                    product=unit.product,
                    unit=unit,
                    snapshot_product_name=unit.product.name,
                    snapshot_unit_name=unit.name,
                    unit_price_snapshot=price,
                    quantity=quantity,
                    note='Ít đá' if unit_idx == 1 else '',
                    line_total=Decimal('0'),
                )
                if unit_idx == 1:
                    first_link = (
                        ProductTopping.objects.select_related('topping')
                        .filter(product=unit.product, is_active=True, topping__is_active=True)
                        .order_by('display_order', 'id')
                        .first()
                    )
                    if first_link:
                        qr_item.unit_price_snapshot = qr_item.unit_price_snapshot + first_link.price
                        qr_item.save()
                        QROrderItemTopping.objects.update_or_create(
                            qr_order_item=qr_item,
                            topping=first_link.topping,
                            defaults={
                                'snapshot_topping_name': first_link.topping.name,
                                'snapshot_price': first_link.price,
                            },
                        )


def add_seed_initial_data_arguments(parser):
    """Dùng chung cho Command.add_arguments."""
    parser.add_argument('--tenant-slug', default='demo')
    parser.add_argument('--tenant-name', default='Demo FNB')
    parser.add_argument('--default-password', default='123456')
    parser.add_argument('--reset-passwords', action='store_true')
    parser.add_argument(
        '--seed-qr-pending',
        action=BooleanOptionalAction,
        default=True,
        help='Seed thêm đơn QR pending để demo tab online (mặc định bật).',
    )
    parser.add_argument(
        '--skip-qr-pending',
        action='store_true',
        help='Alias cũ: tắt seed QR pending (tương đương --no-seed-qr-pending).',
    )


@transaction.atomic
def run_seed_initial_data(
    *,
    tenant_slug='demo',
    tenant_name='Demo FNB',
    default_password='123456',
    reset_passwords=False,
    seed_qr_pending=True,
    skip_qr_pending=False,
    stdout=None,
    style=None,
):
    """
    Seed idempotent cho tenant (mặc định demo).
    Xóa ảnh upload sản phẩm (trả về image_url mẫu), đặt lại QR thanh toán mẫu cho cửa hàng seed, reset mật khẩu khi reset_passwords.
    """
    seed_qr_pending = seed_qr_pending and not skip_qr_pending

    User = get_user_model()

    _today = django_timezone.now().date()
    tenant, _ = Tenant.objects.update_or_create(
        public_slug=tenant_slug,
        defaults={
            'name': tenant_name,
            'is_active': True,
            'show_store_feature': True,
            'max_stores': None,
            'max_dining_tables': None,
            'max_staff_users': None,
            'max_products': None,
            'subscription_starts_on': _today,
            'subscription_ends_on': _today + timedelta(days=365),
        },
    )

    stores_seed = [
        {'name': 'CN Trung Tâm', 'address': '01 Nguyễn Huệ, Q1, TP.HCM', 'is_default': True},
        {'name': 'CN Thủ Đức', 'address': '45 Võ Văn Ngân, TP. Thủ Đức, TP.HCM', 'is_default': False},
        {'name': 'CN Gò Vấp', 'address': '120 Quang Trung, Q. Gò Vấp, TP.HCM', 'is_default': False},
    ]

    store_map = {}
    for row in stores_seed:
        store, _ = Store.objects.get_or_create(
            tenant=tenant,
            name=row['name'],
            defaults={'address': row['address'], 'is_active': True, 'is_default': False},
        )
        store.address = row['address']
        store.is_active = True
        store.is_default = False
        if store.payment_qr:
            store.payment_qr.delete(save=False)
        # FNB-10: popup Thẻ/QR của demo có sẵn QR và tài khoản mẫu thay vì báo "Chưa cấu hình".
        # QR chỉ chứa dòng chữ, không phải mã VietQR thật nên không ai chuyển nhầm tiền được.
        store.payment_qr.save('qr-mau-demo.png', ContentFile(_demo_payment_qr_png()), save=False)
        store.payment_bank_name = DEMO_PAYMENT_BANK_NAME
        store.payment_account_name = DEMO_PAYMENT_ACCOUNT_NAME
        store.payment_account_number = DEMO_PAYMENT_ACCOUNT_NUMBER
        store.save(
            update_fields=[
                'address',
                'is_active',
                'is_default',
                'payment_qr',
                'payment_bank_name',
                'payment_account_name',
                'payment_account_number',
                'updated_at',
            ]
        )
        store_map[row['name']] = store

    Store.objects.filter(tenant=tenant).update(is_default=False)
    default_store = store_map['CN Trung Tâm']
    default_store.is_default = True
    default_store.save(update_fields=['is_default', 'updated_at'])

    manager, manager_created = User.objects.get_or_create(
        username=f'{tenant_slug}_quanly',
        defaults={'tenant': tenant, 'role': User.Role.MANAGER, 'is_staff': False, 'is_active': True},
    )
    manager.tenant = tenant
    manager.role = User.Role.MANAGER
    manager.is_staff = False
    manager.is_active = True
    # Form tài khoản bắt quản lý có email; .local không gửi được thư nên không ai lấy lại mật khẩu demo qua email.
    manager.email = f'{tenant_slug}_quanly@demo.local'
    manager.save(update_fields=['tenant', 'role', 'is_staff', 'is_active', 'email'])
    if manager_created or reset_passwords:
        manager.set_password(default_password)
        manager.save(update_fields=['password'])

    staff_rows = [
        (f'{tenant_slug}_nhanvien_1', ['CN Trung Tâm', 'CN Thủ Đức'], 'CN Trung Tâm'),
        (f'{tenant_slug}_nhanvien_2', ['CN Thủ Đức', 'CN Gò Vấp'], 'CN Thủ Đức'),
        (f'{tenant_slug}_nhanvien_3', ['CN Trung Tâm', 'CN Gò Vấp'], 'CN Gò Vấp'),
        (f'{tenant_slug}_nhanvien_4', ['CN Trung Tâm'], 'CN Trung Tâm'),
    ]
    staff_users = []
    for username, _, _ in staff_rows:
        user, created = User.objects.get_or_create(
            username=username,
            defaults={'tenant': tenant, 'role': User.Role.STAFF, 'is_staff': False, 'is_active': True},
        )
        user.tenant = tenant
        user.role = User.Role.STAFF
        user.is_staff = False
        user.is_active = True
        user.save(update_fields=['tenant', 'role', 'is_staff', 'is_active'])
        if created or reset_passwords:
            user.set_password(default_password)
            user.save(update_fields=['password'])
        staff_users.append(user)

    _sync_access(manager, [row['name'] for row in stores_seed], 'CN Trung Tâm', store_map)
    for idx, staff in enumerate(staff_users):
        _sync_access(staff, staff_rows[idx][1], staff_rows[idx][2], store_map)

    categories_seed = [
        'Đồ ăn',
        'Nước uống',
        'Combo',
        'Trà sữa',
        'Cà phê',
        'Tráng miệng',
        'Đồ chay',
        'Ăn vặt',
    ]
    category_map = {}
    for cat_name in categories_seed:
        category, _ = Category.objects.get_or_create(tenant=tenant, name=cat_name, defaults={'is_active': True})
        category.description = f'Danh mục {cat_name}'
        category.is_active = True
        category.save(update_fields=['description', 'is_active', 'updated_at'])
        category_map[cat_name] = category

        for store in store_map.values():
            StoreCategory.objects.update_or_create(
                store=store,
                category=category,
                defaults={'is_visible': True},
            )

    product_templates = [
        {
            'name': 'Cà phê Sữa đá',
            'description': 'Cà phê phin đậm vị pha sữa đặc, uống kèm đá.',
            'category': 'Cà phê',
            'image_url': 'https://images.unsplash.com/photo-1517701604599-bb29b565090c?auto=format&fit=crop&w=300&q=80',
            'units': [('S', Decimal('29000')), ('M', Decimal('35000')), ('L', Decimal('39000'))],
        },
        {
            'name': 'Trà Đào Cam Sả',
            'description': 'Trà đen ủ lạnh với đào miếng, cam tươi và sả thơm.',
            'category': 'Nước uống',
            'image_url': 'https://images.unsplash.com/photo-1499638673689-79a0b5115d87?auto=format&fit=crop&w=300&q=80',
            'units': [('M', Decimal('45000')), ('L', Decimal('55000'))],
        },
        {
            'name': 'Bạc Xỉu',
            'description': 'Nhiều sữa ít cà phê, béo nhẹ, dễ uống.',
            'category': 'Cà phê',
            'image_url': 'https://images.unsplash.com/photo-1541167760496-1628856ab772?auto=format&fit=crop&w=300&q=80',
            'units': [('M', Decimal('35000')), ('L', Decimal('42000'))],
        },
        {
            'name': 'Trà Sữa Trân Châu',
            'description': 'Trà sữa đậm vị với trân châu đen dai mềm.',
            'category': 'Trà sữa',
            # Wikimedia Commons, CC0: File:Pearl Milk Tea in Chun Shui Tang (cropped).jpg (ảnh cũ là gà rán).
            'image_url': (
                'https://commons.wikimedia.org/wiki/Special:FilePath/'
                'Pearl_Milk_Tea_in_Chun_Shui_Tang_(cropped).jpg?width=500'
            ),
            'units': [('M', Decimal('50000')), ('L', Decimal('60000'))],
        },
        {
            'name': 'Phở Bò Kobe',
            'description': 'Phở nước dùng hầm xương 12 tiếng, bò Kobe tái mềm.',
            'category': 'Đồ ăn',
            'image_url': 'https://images.unsplash.com/photo-1582878826629-29b7ad1cdc43?auto=format&fit=crop&w=300&q=80',
            'units': [('Thường', Decimal('85000')), ('Đặc biệt', Decimal('110000'))],
        },
        {
            'name': 'Bánh Mì Thịt Nướng',
            'description': 'Bánh mì giòn, thịt nướng sả, đồ chua và rau thơm.',
            'category': 'Đồ ăn',
            'image_url': 'https://images.unsplash.com/photo-1509722747041-616f39b57569?auto=format&fit=crop&w=300&q=80',
            'units': [('Thường', Decimal('25000'))],
        },
        {
            'name': 'Cơm Tấm Sườn Bì',
            'description': 'Cơm tấm sườn nướng than, bì, đồ chua và nước mắm.',
            'category': 'Đồ ăn',
            # Wikimedia Commons, CC0: File:Cơm tấm SG (cơm sườn) ng27th9n2020 (2).jpg
            'image_url': (
                'https://commons.wikimedia.org/wiki/Special:FilePath/'
                'C%C6%A1m_t%E1%BA%A5m_SG_(c%C6%A1m_s%C6%B0%E1%BB%9Dn)_ng27th9n2020_(2).jpg?width=500'
            ),
            'units': [('Thường', Decimal('55000')), ('Đặc biệt', Decimal('75000'))],
        },
        {
            'name': 'Gỏi Cuốn Tôm Thịt',
            'description': 'Tôm, thịt luộc, bún và rau sống cuốn bánh tráng, chấm tương.',
            'category': 'Đồ ăn',
            # Wikimedia Commons, CC0: File:Gỏi cuốn.jpg (ảnh cũ là cà ri tôm).
            'image_url': 'https://commons.wikimedia.org/wiki/Special:FilePath/G%E1%BB%8Fi_cu%E1%BB%91n.jpg?width=500',
            'units': [('Phần', Decimal('30000'))],
        },
        {
            'name': 'Combo Sáng Ăn Chắc',
            'description': 'Bánh mì ốp la kèm 1 ly cà phê sữa đá.',
            'category': 'Combo',
            'image_url': 'https://images.unsplash.com/photo-1533089860892-a7c6f0a88666?auto=format&fit=crop&w=300&q=80',
            'units': [('Combo', Decimal('65000'))],
        },
        {
            'name': 'Combo Trưa Vui Vẻ',
            'description': 'Bún chả lá lốt kèm 1 ly trà đào.',
            'category': 'Combo',
            # Wikimedia Commons, CC0: File:Bun Cha La Lot Zlaty Klas 2025.jpg (ảnh cũ là pizza).
            'image_url': (
                'https://commons.wikimedia.org/wiki/Special:FilePath/'
                'Bun_Cha_La_Lot_Zlaty_Klas_2025.jpg?width=500'
            ),
            'units': [('Combo', Decimal('89000'))],
        },
    ]

    curated_product_names = {row['name'] for row in product_templates}
    Product.objects.filter(tenant=tenant).exclude(name__in=curated_product_names).update(is_active=False)

    product_counter = 0
    product_ids = []
    for row in product_templates:
        product_counter += 1
        category = category_map[row['category']]
        product_name = row['name']
        image_url = row['image_url']
        product, _ = Product.objects.get_or_create(
            tenant=tenant,
            name=product_name,
            defaults={
                'category': category,
                'description': row['description'],
                'image_url': image_url,
                'is_active': True,
            },
        )
        clear_product_uploaded_images(product)
        product.category = category
        product.description = row['description']
        product.image_url = image_url
        product.is_active = True
        product.save()
        product_ids.append(product.id)

        unit_names = [unit_name for unit_name, _ in row['units']]
        ProductUnit.objects.filter(product=product).exclude(name__in=unit_names).update(is_active=False)
        for unit_order, (unit_name, unit_price) in enumerate(row['units'], start=1):
            ProductUnit.objects.update_or_create(
                product=product,
                name=unit_name,
                defaults={
                    'price': unit_price,
                    'display_order': unit_order,
                    'is_active': True,
                },
            )

        store_names = list(store_map.keys())
        active_store_count = 1 + (product_counter % 3)
        assigned_stores = set(store_names[:active_store_count])
        if product_counter % 2 == 0:
            assigned_stores.add('CN Gò Vấp')

        for store in store_map.values():
            StoreProduct.objects.update_or_create(
                store=store,
                product=product,
                defaults={'is_available': store.name in assigned_stores},
            )

    # Giá chung của topping (Topping.price là giá POS / menu QR dùng); trước đây để 0 đ.
    topping_templates = [
        {'name': 'Thêm sữa', 'display_order': 1, 'price': Decimal('5000')},
        {'name': 'Trân châu trắng', 'display_order': 2, 'price': Decimal('10000')},
        {'name': 'Thạch phô mai', 'display_order': 3, 'price': Decimal('15000')},
        {'name': 'Pudding trứng', 'display_order': 4, 'price': Decimal('12000')},
        {'name': 'Thêm thịt', 'display_order': 5, 'price': Decimal('10000')},
        {'name': 'Ốp la', 'display_order': 6, 'price': Decimal('6000')},
        {'name': 'Thêm quẩy', 'display_order': 7, 'price': Decimal('5000')},
        {'name': 'Trứng chần', 'display_order': 8, 'price': Decimal('8000')},
        {'name': 'Chả cua', 'display_order': 9, 'price': Decimal('15000')},
    ]
    curated_topping_names = {row['name'] for row in topping_templates}
    Topping.objects.filter(tenant=tenant).exclude(name__in=curated_topping_names).update(is_active=False)

    topping_map = {}
    for row in topping_templates:
        topping, _ = Topping.objects.get_or_create(
            tenant=tenant,
            name=row['name'],
            defaults={'is_active': True, 'display_order': row['display_order'], 'price': row['price']},
        )
        topping.is_active = True
        topping.display_order = row['display_order']
        if not topping.price:
            # Chỉ điền giá cho topping demo còn 0 đ, không ghi đè giá quản lý đã sửa.
            topping.price = row['price']
        topping.save(update_fields=['is_active', 'display_order', 'price', 'updated_at'])
        topping_map[row['name']] = topping

    ProductTopping.objects.filter(product__tenant=tenant).update(is_active=False)
    product_topping_seed = [
        ('Trà Sữa Trân Châu', [('Trân châu trắng', Decimal('10000')), ('Thạch phô mai', Decimal('15000')), ('Pudding trứng', Decimal('12000'))]),
        ('Bạc Xỉu', [('Thêm sữa', Decimal('5000'))]),
        ('Bánh Mì Thịt Nướng', [('Thêm thịt', Decimal('10000')), ('Ốp la', Decimal('6000'))]),
        ('Phở Bò Kobe', [('Thêm quẩy', Decimal('5000')), ('Trứng chần', Decimal('8000'))]),
        ('Cơm Tấm Sườn Bì', [('Chả cua', Decimal('15000')), ('Ốp la', Decimal('6000'))]),
    ]
    for product_name, topping_rows in product_topping_seed:
        product = Product.objects.filter(tenant=tenant, name=product_name).first()
        if not product:
            continue
        for order_idx, (topping_name, topping_price) in enumerate(topping_rows, start=1):
            topping = topping_map[topping_name]
            ProductTopping.objects.update_or_create(
                product=product,
                topping=topping,
                defaults={
                    'price': topping_price,
                    'display_order': order_idx,
                    'is_active': True,
                },
            )

    for store in store_map.values():
        for idx in range(1, 13):
            code = f'{store.table_code_prefix}-{idx:02d}'
            DiningTable.objects.update_or_create(
                tenant=tenant,
                store=store,
                code=code,
                defaults={
                    'name': f'Bàn {idx:02d}',
                    'area': 'Trong nhà' if idx <= 8 else 'Sân vườn',
                    'display_order': idx,
                    'is_active': True,
                },
            )

    if seed_qr_pending:
        QROrder.objects.filter(tenant=tenant, status=QROrder.Status.PENDING, customer_note__startswith='[seed]').delete()
        _seed_pending_qr_orders(tenant=tenant, store_map=store_map)

    _write_success(stdout, style, 'Seed dữ liệu thành công.')
    _write_line(stdout, f'Doanh nghiệp: {tenant.public_slug} ({tenant.name})')
    _write_line(stdout, f'Manager: {manager.username}')
    _write_line(stdout, f'Staff: {", ".join(u.username for u in staff_users)}')
    _write_line(stdout, f'Tổng sản phẩm seed: {len(product_ids)}')
    _write_line(stdout, 'Bàn mỗi cửa hàng: 12')


def _delete_tenant_media_dir(tenant_id) -> None:
    media_root = Path(settings.MEDIA_ROOT).resolve()
    target = (media_root / tenant_dir(tenant_id)).resolve()
    if target.parent == media_root and target.is_dir():
        shutil.rmtree(target, ignore_errors=True)


@transaction.atomic
def reset_demo_tenant(*, stdout=None, style=None):
    """
    Xoá sạch doanh nghiệp demo (đơn hàng, tài khoản, cửa hàng, catalog, ảnh upload) rồi seed lại từ đầu.
    Tài khoản demo hiện công khai ở trang đăng nhập nên chạy định kỳ để dữ liệu không bị phá lâu dài.
    """
    tenant_slug = settings.DEMO_TENANT_SLUG
    tenant = Tenant.objects.filter(public_slug=tenant_slug).first()
    if tenant is not None:
        tenant_id = tenant.pk
        # Order/User trỏ tới tenant bằng PROTECT nên phải xoá trước.
        Order.objects.filter(tenant=tenant).delete()
        get_user_model().objects.filter(tenant=tenant).delete()
        tenant.delete()
        transaction.on_commit(lambda: _delete_tenant_media_dir(tenant_id))
        _write_line(stdout, f'Đã xoá doanh nghiệp demo cũ (id={tenant_id}).')

    run_seed_initial_data(
        tenant_slug=tenant_slug,
        tenant_name='Demo FNB',
        default_password=settings.DEMO_SEED_DEFAULT_PASSWORD,
        reset_passwords=True,
        seed_qr_pending=True,
        stdout=stdout,
        style=style,
    )
