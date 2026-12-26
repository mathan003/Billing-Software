"""
Automated Verification Suite for SmartBilling AIC Cloud, Continuous Invoice Numbering,
Empty Bills, Professional Purchases, Admin-Authorized Cloud Setup, and Offline EXE Updater.
"""

import json
import os
import sys
import tempfile
import uuid
from decimal import Decimal
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
BACKEND_DIR = BASE_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("USE_SQLITE", "True")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "billing_backend.settings")

import django

django.setup()

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from billing.device_utils import get_desktop_pos_config, save_desktop_pos_config
from billing.models import ActiveUserSession, Branch, Customer, Invoice, InvoiceItem, Product, Purchase, PurchaseItem, Supplier, UserProfile
from billing.views import _create_invoice_with_unique_number
from offline_updater.updater import perform_software_only_update, validate_exe_only


class AICEnhancementsTestCase(TestCase):
    def setUp(self):
        self.admin_user, _ = User.objects.get_or_create(
            username="Mathan003",
            defaults={"email": "admin@test.com", "is_superuser": True, "is_staff": True},
        )
        self.admin_user.is_superuser = True
        self.admin_user.is_staff = True
        self.admin_user.set_password("AdminPass123!")
        self.admin_user.save()
        UserProfile.objects.update_or_create(user=self.admin_user, defaults={"role": "admin", "access_mode": "online_offline"})

        self.client_user = User.objects.create_user("shopclient1", "client@test.com", "ClientPass123!")
        UserProfile.objects.update_or_create(
            user=self.client_user,
            defaults={"role": "client", "access_mode": "online_offline", "shop_name": "Test Mart"},
        )

        self.product = Product.objects.create(
            client=self.client_user,
            sku="TEST-RICE-01",
            name="Ponni Rice",
            category="Grocery",
            unit="KG",
            price=Decimal("100.00"),
            cost_price=Decimal("80.00"),
            tax_percent=Decimal("18.00"),
            stock_quantity=Decimal("50.00"),
            is_active=True,
        )
        self.supplier = Supplier.objects.create(
            client=self.client_user,
            company_name="Delta Agro Traders",
            contact_person="Ramesh",
            gstin="33AAAAA0000A1Z5",
            mobile="9876543210",
        )
        self.web = Client()

    def _login_as_client(self):
        self.web.force_login(self.client_user)
        sess = self.web.session
        sess.save()
        ActiveUserSession.objects.get_or_create(
            session_key=sess.session_key,
            defaults={"user": self.client_user, "device_info": "TestClient", "ip_address": "127.0.0.1"},
        )

    def test_custom_bill_date_preserves_continuous_invoice_numbering(self):
        self._login_as_client()

        # Create bill 1 for today
        r1 = self.web.post(
            "/quick-bill/",
            data={
                "customer_name": "Walk-in One",
                "bill_date": "2026-10-15",
                "is_gst_bill": "1",
                "payment_method": "Cash",
                "product_id": str(self.product.id),
                "unit_type": "KG",
                "quantity": "2",
            },
        )
        self.assertEqual(r1.status_code, 302)
        inv1 = Invoice.objects.order_by("id").first()
        self.assertIsNotNone(inv1)

        # Backdate bill 2 to an earlier date -> sequence MUST continue (+1)
        r2 = self.web.post(
            "/quick-bill/",
            data={
                "customer_name": "Backdated Customer",
                "bill_date": "2026-08-01",
                "is_gst_bill": "1",
                "payment_method": "Cash",
                "product_id": str(self.product.id),
                "unit_type": "KG",
                "quantity": "1",
            },
        )
        self.assertEqual(r2.status_code, 302)
        inv2 = Invoice.objects.order_by("id").last()
        self.assertEqual(inv2.created_at.strftime("%Y-%m-%d"), "2026-08-01")
        self.assertEqual(int(inv2.invoice_number[-3:]), int(inv1.invoice_number[-3:]) + 1)

        # Check NextInvoiceNumberView API
        nxt = self.web.get("/api/invoices/next-number/?is_gst_bill=true").json()
        self.assertEqual(nxt["next_sequence"], int(inv2.invoice_number[-3:]) + 1)

    def test_delete_invoice_converts_to_empty_bill_and_can_be_filled(self):
        self._login_as_client()
        inv = Invoice.objects.create(
            client=self.client_user,
            invoice_number="20262027001",
            customer_name="Old Customer",
            subtotal=Decimal("200.00"),
            grand_total=Decimal("200.00"),
            paid_amount=Decimal("200.00"),
            is_gst_bill=True,
        )
        InvoiceItem.objects.create(
            invoice=inv,
            product=self.product,
            product_name=self.product.name,
            product_sku=self.product.sku,
            unit_price=Decimal("100.00"),
            quantity=Decimal("2.00"),
            total_price=Decimal("200.00"),
        )
        self.product.stock_quantity = Decimal("48.00")
        self.product.save()

        # Delete -> becomes Empty Bill keeping exact invoice_number and restoring stock
        resp = self.web.post(f"/invoices/{inv.id}/delete/")
        self.assertEqual(resp.status_code, 302)
        inv.refresh_from_db()
        self.product.refresh_from_db()

        self.assertFalse(inv.is_deleted)
        self.assertTrue(inv.is_empty)
        self.assertEqual(inv.invoice_number, "20262027001")
        self.assertEqual(inv.grand_total, Decimal("0.00"))
        self.assertEqual(inv.items.count(), 0)
        self.assertEqual(self.product.stock_quantity, Decimal("50.00"))

        # Edit/Fill the Empty Bill later with new customer and item
        fill_resp = self.web.post(
            f"/invoices/{inv.id}/edit/",
            data={
                "customer_name": "Filled Later Customer",
                "customer_phone": "9998887776",
                "bill_date": "2026-10-20",
                "payment_method": "Cash",
                "paid_amount": "100.00",
                "product_id[]": [str(self.product.id)],
                "product_name[]": [self.product.name],
                "quantity[]": ["1"],
                "unit_price[]": ["100.00"],
                "tax_percent[]": ["18.00"],
                "discount_percent[]": ["0"],
            },
        )
        self.assertEqual(fill_resp.status_code, 302)
        inv.refresh_from_db()
        self.assertFalse(inv.is_empty)
        self.assertEqual(inv.invoice_number, "20262027001")
        self.assertEqual(inv.customer_name, "Filled Later Customer")
        self.assertEqual(inv.grand_total, Decimal("100.00"))

    def test_purchase_crud_restock_and_exports(self):
        self._login_as_client()
        add_resp = self.web.post(
            "/purchases/add/",
            data={
                "supplier_id": str(self.supplier.id),
                "invoice_ref": "SUP-INV-99",
                "purchase_date": "2026-10-15",
                "payment_method": "Cash",
                "paid_amount": "500.00",
                "discount_amount": "0.00",
                "update_stock": "on",
                "product_id[]": [str(self.product.id)],
                "item_name[]": ["Ponni Rice"],
                "unit[]": ["KG"],
                "unit_price[]": ["80.00"],
                "quantity[]": ["10.00"],
                "tax_percent[]": ["5.00"],
            },
        )
        self.assertEqual(add_resp.status_code, 302)
        purch = Purchase.objects.first()
        self.assertIsNotNone(purch)
        self.assertEqual(purch.items.count(), 1)
        self.assertEqual(purch.payment_status, "Partial")

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, Decimal("60.00"))

        csv_resp = self.web.get("/purchases/export-csv/")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("SUP-INV-99", csv_resp.content.decode("utf-8"))

        pdf_resp = self.web.get("/purchases/export-pdf/")
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp.content[:4], b"%PDF")

    def test_admin_required_for_cloud_url_config(self):
        self._login_as_client()
        denied = self.web.post(
            "/api/sync/server/",
            data=json.dumps({"server_url": "https://aic.private.local", "enable_cloud_sync": True}),
            content_type="application/json",
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json().get("error"), "ADMIN_AUTH_REQUIRED")

        # Providing Admin credentials on a client device succeeds
        allowed_with_creds = self.web.post(
            "/api/sync/server/",
            data=json.dumps({
                "server_url": "https://aic.private.local",
                "enable_cloud_sync": True,
                "admin_username": "Mathan003",
                "admin_password": "AdminPass123!",
            }),
            content_type="application/json",
        )
        self.assertEqual(allowed_with_creds.status_code, 200)
        self.assertEqual(allowed_with_creds.json().get("server_url"), "https://aic.private.local")

    def test_offline_updater_strictly_protects_database_and_replaces_exe_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            old_exe = tmp / "SmartBillingPOS.exe"
            new_exe = tmp / "SmartBillingPOS_v3.exe"
            db_file = tmp / "billing_local.sqlite3"
            cfg_file = tmp / "pos_config.json"

            old_exe.write_bytes(b"MZ" + b"OLD_BINARY_DATA" * 100)
            new_exe.write_bytes(b"MZ" + b"NEW_BINARY_DATA" * 100)
            db_content = b"SQLite format 3\x00CLIENT_INVOICES_DATA"
            cfg_content = b'{"server_url": "https://aic.private.local"}'
            db_file.write_bytes(db_content)
            cfg_file.write_bytes(cfg_content)

            # Reject database files even if passed directly
            ok_db, msg_db, _ = validate_exe_only(str(db_file), "Target")
            self.assertFalse(ok_db)
            self.assertIn("BLOCKED", msg_db)

            # Software-only update replaces EXE and leaves DB + JSON byte-for-byte untouched
            res = perform_software_only_update([str(old_exe)], str(new_exe), create_backup=True)
            self.assertTrue(res["success"], msg=res["message"])
            self.assertEqual(old_exe.read_bytes(), new_exe.read_bytes())
            self.assertEqual(db_file.read_bytes(), db_content)
            self.assertEqual(cfg_file.read_bytes(), cfg_content)
            self.assertTrue((tmp / "exe_backups").exists())

    def test_client_edit_main_and_sub_branch_name_and_address(self):
        self._login_as_client()
        main_branch = Branch.get_default_branch()  # Shared Main Shop Branch (client=None)

        # Edit Main Branch name and address as a Client user (previously raised 404)
        res_main = self.web.post(
            f"/profile/branches/{main_branch.id}/edit/",
            data={
                "name": "Sri Lakshmi Main Mart",
                "branch_code": main_branch.branch_code,
                "phone": "9000011111",
                "manager_name": "Bala",
                "address": "12 Gandhi Road, Chennai",
            },
        )
        self.assertEqual(res_main.status_code, 302)
        updated_main = Branch.get_default_branch(user=self.client_user)
        self.assertEqual(updated_main.name, "Sri Lakshmi Main Mart")
        self.assertEqual(updated_main.address, "12 Gandhi Road, Chennai")

        # Add a Sub Branch and edit its name and address
        res_add = self.web.post(
            "/profile/branches/add/",
            data={
                "name": "Anna Nagar Sub Branch",
                "phone": "9000022222",
                "address": "45 2nd Avenue, Chennai",
            },
        )
        self.assertEqual(res_add.status_code, 302)
        sub = Branch.objects.filter(client=self.client_user, is_default=False).first()
        self.assertIsNotNone(sub)

        res_edit_sub = self.web.post(
            f"/profile/branches/{sub.id}/edit/",
            data={
                "name": "Anna Nagar Supermart Branch",
                "branch_code": sub.branch_code,
                "phone": "9000033333",
                "address": "88 East Main Street, Chennai",
            },
        )
        self.assertEqual(res_edit_sub.status_code, 302)
        sub.refresh_from_db()
        self.assertEqual(sub.name, "Anna Nagar Supermart Branch")
        self.assertEqual(sub.address, "88 East Main Street, Chennai")

    def test_billing_page_continuous_number_and_collision_safety(self):
        self._login_as_client()
        fy = Invoice.get_financial_year_prefix(None)
        Invoice.objects.create(
            client=self.client_user,
            invoice_number=f"{fy}006",
            customer_name="Existing Six",
            subtotal=Decimal("100.00"),
            grand_total=Decimal("100.00"),
            is_gst_bill=True,
        )

        # Creating a backdated bill via /billing/ must continue 006 -> 007 without UNIQUE error
        r_bill = self.web.post(
            "/billing/",
            data={
                "customer_name": "Seventh Customer",
                "bill_date": "2026-07-10",
                "is_gst_bill": "true",
                "payment_method": "Cash",
                "product_id[]": [str(self.product.id)],
                "product_name[]": [""],
                "unit[]": ["KG"],
                "unit_price[]": ["100.00"],
                "quantity[]": ["1"],
                "tax_percent[]": ["18.00"],
            },
        )
        self.assertEqual(r_bill.status_code, 302)
        newest = Invoice.objects.order_by("-id").first()
        self.assertEqual(newest.invoice_number, f"{fy}007")
        self.assertEqual(newest.created_at.strftime("%Y-%m-%d"), "2026-07-10")

        # Direct helper test: creating another invoice always skips existing numbers cleanly
        from django.test import RequestFactory
        req = RequestFactory().post("/billing/")
        req.user = self.client_user
        inv8 = _create_invoice_with_unique_number(
            req,
            self.client_user,
            prefix="POS",
            is_gst_bill=True,
            invoice_uuid=uuid.uuid4(),
            client=self.client_user,
            customer_name="Eighth Customer",
            subtotal=Decimal("100.00"),
            grand_total=Decimal("100.00"),
        )
        self.assertEqual(inv8.invoice_number, f"{fy}008")

    def test_goutham_client_login_case_insensitive_and_seed(self):
        from django.contrib.auth import authenticate
        u = User.objects.filter(username="Goutham").first()
        self.assertIsNotNone(u)
        self.assertIsNotNone(authenticate(username="Goutham", password="Goutham12345"))

        # Exact-case Web POST login
        c1 = Client()
        r1 = c1.post("/login/", {"username": "Goutham", "password": "Goutham12345", "device_id": "WEB-GOUTHAM-1"})
        self.assertEqual(r1.status_code, 302)

        # Case-insensitive Web POST login ("goutham")
        c2 = Client()
        r2 = c2.post("/login/", {"username": "goutham", "password": "Goutham12345", "device_id": "WEB-GOUTHAM-2"})
        self.assertEqual(r2.status_code, 302)

        # Cloud API auth check
        api_r = c2.post(
            "/api/sync/auth/",
            data=json.dumps({"username": "goutham", "password": "Goutham12345", "device_id": "EXE-GOUTHAM-1"}),
            content_type="application/json",
        )
        self.assertEqual(api_r.status_code, 200)
        self.assertEqual(api_r.json().get("status"), "success")

        # Verify all primary client pages render HTTP 200 after login (no 500/NoReverseMatch)
        c1_follow = Client()
        login_res = c1_follow.post(
            "/login/",
            {"username": "Goutham", "password": "Goutham12345", "device_id": "WEB-GOUTHAM-PAGES"},
            follow=True,
        )
        self.assertEqual(login_res.status_code, 200)
        for route in [
            "/",
            "/billing/",
            "/invoices/",
            "/purchases/",
            "/suppliers/",
            "/customers/",
            "/products/",
            "/profile/",
            "/sync-status/",
            "/reports/",
            "/stock/",
        ]:
            resp = c1_follow.get(route, follow=True)
            self.assertEqual(resp.status_code, 200, msg=f"Route {route} returned {resp.status_code}")


if __name__ == "__main__":
    from django.core.management import execute_from_command_line

    execute_from_command_line(["manage.py", "test", "test_aic_enhancements"])
