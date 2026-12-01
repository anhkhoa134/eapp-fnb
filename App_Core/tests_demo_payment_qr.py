"""FNB-10: dữ liệu demo có sẵn QR và tài khoản thanh toán mẫu."""
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings

from App_Core.seed_initial_data_runner import DEMO_PAYMENT_ACCOUNT_NUMBER, DEMO_PAYMENT_BANK_NAME
from App_Tenant.models import Store

MEDIA_DIR = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=MEDIA_DIR, DEMO_MODE=True, DEMO_SEED_DEFAULT_PASSWORD='123456')
class DemoPaymentQrTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_DIR, ignore_errors=True)

    def test_seeded_stores_have_sample_payment_qr(self):
        call_command('reset_demo_data', stdout=StringIO())
        stores = Store.objects.filter(tenant__public_slug='demo')
        self.assertTrue(stores.exists())
        for store in stores:
            self.assertTrue(store.payment_qr)
            self.assertEqual(store.payment_bank_name, DEMO_PAYMENT_BANK_NAME)
            self.assertEqual(store.payment_account_number, DEMO_PAYMENT_ACCOUNT_NUMBER)

    def test_reseed_does_not_pile_up_qr_files(self):
        call_command('reset_demo_data', stdout=StringIO())
        call_command('seed_initial_data', '--tenant-slug', 'demo', stdout=StringIO())
        stores = list(Store.objects.filter(tenant__public_slug='demo'))
        qr_dir = Path(stores[0].payment_qr.path).parent
        self.assertEqual(len(list(qr_dir.iterdir())), len(stores))
