import os
import sys
import time
import logging
import threading
import requests
from datetime import datetime
from decimal import Decimal

logger = logging.getLogger("SyncManager")


class SyncManager:
    """
    Background worker that continuously synchronizes between
    the local Windows Desktop SQLite DB and the remote Django Cloud Server.
    Completely seamless and transparent - no invasive sync UI.
    """
    def __init__(self, server_url=None, interval_seconds=10):
        cfg_url = ""
        try:
            from billing.device_utils import get_desktop_pos_config
            cfg_url = (get_desktop_pos_config() or {}).get("server_url", "")
        except Exception:
            pass
        resolved = server_url or cfg_url or os.getenv("CLOUD_SERVER_URL", "")
        self.server_url = str(resolved or "").strip().rstrip("/")
        self.interval = interval_seconds
        self.running = False
        self.thread = None
        self._manual_trigger = threading.Event()
        self.is_online = False
        self.is_syncing = False
        self.last_sync_time = None
        self.last_sync_status = "idle"
        self.last_error = None
        self.last_error_time = None
        self.active_devices_count = None
        self.max_allowed_devices = None
        self.device_id = os.getenv("DEVICE_ID", f"WIN-POS-{hex(hash(os.environ.get('COMPUTERNAME', 'WIN')))[2:8].upper()}")

    def start(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._run_loop, daemon=True, name="SyncWorker")
            self.thread.start()
            logger.info("Background Auto-Sync Worker started.")

    def stop(self):
        self.running = False
        self._manual_trigger.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2.0)

    def trigger_sync(self):
        self._manual_trigger.set()

    def get_candidate_urls(self):
        """Returns ordered list of configured Private AIC Cloud URLs (no unsolicited public fallbacks)."""
        urls = []
        try:
            from billing.device_utils import get_desktop_pos_config
            pos_cfg = get_desktop_pos_config()
            cfg_url = pos_cfg.get("server_url", "").strip()
            if cfg_url:
                urls.append(cfg_url.rstrip("/"))
        except Exception:
            pass

        env_url = os.getenv("CLOUD_SERVER_URL", "").strip()
        if env_url and env_url.rstrip("/") not in urls:
            urls.append(env_url.rstrip("/"))

        if self.server_url and self.server_url.rstrip("/") not in urls:
            urls.append(self.server_url.rstrip("/"))

        return urls

    def get_status_dict(self):
        """Returns clean status summary for the web and desktop UI sync badges and diagnostics"""
        pending_invoices = []
        try:
            from billing.models import Invoice
            pending_qs = Invoice.objects.filter(is_deleted=False).exclude(notes__contains="[CLOUD_SYNCED]").order_by("-created_at")
            pending_count = pending_qs.count()
            for p_inv in pending_qs[:15]:
                pending_invoices.append({
                    "invoice_number": p_inv.invoice_number,
                    "customer_name": p_inv.customer_name or "Cash Customer",
                    "grand_total": str(p_inv.grand_total),
                    "created_at": p_inv.created_at.strftime("%Y-%m-%d %H:%M") if p_inv.created_at else "",
                    "client": p_inv.client.username if p_inv.client else "Main",
                })
        except Exception:
            pending_count = 0

        return {
            "is_online": self.is_online,
            "is_syncing": self.is_syncing,
            "server_url": self.server_url,
            "last_sync_time": self.last_sync_time.strftime("%H:%M:%S") if self.last_sync_time else None,
            "last_sync_status": self.last_sync_status,
            "last_error": getattr(self, "last_error", None),
            "last_error_time": self.last_error_time.strftime("%H:%M:%S") if getattr(self, "last_error_time", None) else None,
            "pending_count": pending_count,
            "pending_invoices": pending_invoices,
            "is_desktop": True,
            "active_devices_count": getattr(self, "active_devices_count", None),
            "max_allowed_devices": getattr(self, "max_allowed_devices", None),
        }

    def _run_loop(self):
        # Initial small delay so local web server starts up first
        time.sleep(2)
        while self.running:
            try:
                self._sync_cycle()
            except Exception as e:
                self.is_online = False
                logger.debug(f"Sync cycle exception: {e}")

            self._manual_trigger.wait(timeout=self.interval)
            self._manual_trigger.clear()

    def _sync_cycle(self):
        # 0. Check if active client is an offline user: offline users strictly use local DB and do not sync to cloud
        try:
            from billing.device_utils import get_desktop_pos_config
            pos_cfg = get_desktop_pos_config()
            client_username = pos_cfg.get("last_logged_in_client") or pos_cfg.get("remembered_username") or ""
            if client_username and client_username not in ("admin", "Mathan003"):
                from django.contrib.auth.models import User
                u = User.objects.filter(username=client_username).first()
                if u and hasattr(u, "profile"):
                    # Offline users stay local-only; otherwise cloud sync defaults to enabled when URL is set
                    if u.profile.access_mode == "offline_only" or not pos_cfg.get("enable_cloud_sync", True):
                        self.is_online = False
                        self.is_syncing = False
                        self.last_sync_status = "offline_local_mode"
                        self.last_error = None
                        return
        except Exception:
            pass

        # 1. Probe configured Private AIC Cloud URLs
        active_url = None
        candidates = self.get_candidate_urls()
        if not candidates:
            self.is_online = False
            self.is_syncing = False
            self.last_sync_status = "not_configured"
            self.last_error = None
            return
        ordered_candidates = [self.server_url] + [u for u in candidates if u != self.server_url]

        for url in ordered_candidates:
            if not url:
                continue
            try:
                resp = requests.get(f"{url}/api/health/", timeout=2.5)
                if resp.status_code == 200:
                    active_url = url
                    break
            except Exception:
                continue

        if not active_url:
            self.is_online = False
            self.last_sync_status = "offline"
            self.last_error = "Unable to connect to cloud server (Internet offline or server unreachable)."
            self.last_error_time = datetime.now()
            return

        self.server_url = active_url
        self.is_online = True
        self.is_syncing = True

        try:
            # 2. Push unsynced local data to cloud
            self._push_local_data()

            # 3. Pull latest cloud data to local DB
            self._pull_cloud_data()

            self.last_sync_time = datetime.now()
            self.last_sync_status = "success"
            self.last_error = None
            self.last_error_time = None
        except Exception as e:
            logger.warning(f"Sync error during cycle: {e}")
            self.last_sync_status = f"error: {e}"
            self.last_error = str(e)
            self.last_error_time = datetime.now()
        finally:
            self.is_syncing = False

    def _push_local_data(self):
        try:
            from billing.models import Invoice, InvoiceItem, Product, Customer, PaymentRecord
            from django.db import transaction

            from billing.device_utils import get_desktop_pos_config, get_hardware_device_id
            pos_cfg = get_desktop_pos_config()
            client_username = pos_cfg.get("last_logged_in_client") or pos_cfg.get("remembered_username") or ""
            if not client_username or client_username in ("admin", "Mathan003"):
                try:
                    from billing.models import ActiveUserSession, User
                    sess = ActiveUserSession.objects.exclude(user__username__in=["admin", "Mathan003"]).order_by("-last_activity").first()
                    if sess and sess.user:
                        client_username = sess.user.username
                    else:
                        u = User.objects.filter(is_active=True).exclude(username__in=["admin", "Mathan003"]).order_by("-last_login").first()
                        if u:
                            client_username = u.username
                except Exception:
                    pass

            push_device_id = pos_cfg.get("device_id") or get_hardware_device_id()

            # Find invoices that haven't been synced to cloud yet
            # In local SQLite, invoices created locally have source='windows_app'
            # We track cloud sync using notes or notes containing '[SYNCED]' or a local log
            unsynced_invoices = list(Invoice.objects.filter(is_deleted=False).exclude(notes__contains="[CLOUD_SYNCED]").order_by("created_at")[:50])
            
            invoices_payload = []
            for inv in unsynced_invoices:
                items_data = []
                for it in inv.items.all():
                    items_data.append({
                        "product_sku": it.product_sku,
                        "product_name": it.product_name,
                        "unit": it.unit,
                        "unit_price": str(it.unit_price),
                        "quantity": str(it.quantity),
                        "tax_percent": str(it.tax_percent),
                        "tax_amount": str(it.tax_amount),
                        "discount_percent": str(it.discount_percent),
                        "total_price": str(it.total_price),
                    })

                invoices_payload.append({
                    "invoice_uuid": str(inv.invoice_uuid),
                    "invoice_number": inv.invoice_number,
                    "client_username": inv.client.username if inv.client else client_username,
                    "customer_name": inv.customer_name,
                    "customer_phone": inv.customer_phone or "",
                    "customer_address": getattr(inv, "customer_address", "") or "",
                    "subtotal": str(inv.subtotal),
                    "tax_amount": str(inv.tax_amount),
                    "discount_amount": str(inv.discount_amount),
                    "grand_total": str(inv.grand_total),
                    "paid_amount": str(inv.paid_amount),
                    "balance_amount": str(inv.balance_amount),
                    "payment_method": inv.payment_method,
                    "payment_status": inv.payment_status,
                    "is_gst_bill": getattr(inv, "is_gst_bill", True),
                    "is_empty": getattr(inv, "is_empty", False),
                    "notes": inv.notes,
                    "created_at": inv.created_at.isoformat(),
                    "items": items_data,
                })

            from billing.models import ProductCategory, DeletedInvoice, Purchase
            from django.contrib.auth.models import User
            from django.db.models import Q
            c_user = User.objects.filter(username=client_username).first() if client_username else None
            c_filter = Q(client=c_user) if c_user else Q()

            # Collect deleted invoices to push to cloud
            tombstone_invs = set(DeletedInvoice.objects.filter(c_filter).values_list("invoice_uuid", flat=True))
            soft_del_invs = set(Invoice.objects.filter(c_filter, is_deleted=True).values_list("invoice_uuid", flat=True))
            deleted_invoices_payload = list(str(u) for u in (tombstone_invs | soft_del_invs))

            # Collect payments to push to cloud
            payments_payload = []
            unsynced_inv_ids = [inv.id for inv in unsynced_invoices]
            if unsynced_inv_ids:
                for pr in PaymentRecord.objects.filter(invoice_id__in=unsynced_inv_ids)[:50]:
                    payments_payload.append({
                        "invoice_number": pr.invoice.invoice_number,
                        "amount": str(pr.amount),
                        "payment_method": pr.payment_method,
                        "notes": pr.notes or "",
                    })

            categories_payload = list(ProductCategory.objects.filter(c_filter, is_deleted=False).values_list("name", flat=True).distinct())
            deleted_categories_payload = list(ProductCategory.objects.filter(c_filter, is_deleted=True).values_list("name", flat=True).distinct())
            del_cat_lower = {d.strip().lower() for d in deleted_categories_payload if d}
            categories_payload = [c for c in categories_payload if c and (c.lower() == "general" or c.lower() not in del_cat_lower)]

            # Push local active products catalog and collect deleted products
            from billing.models import DeletedProduct
            tombstone_skus = set(DeletedProduct.objects.filter(c_filter).values_list("sku", flat=True))
            deleted_products_payload = list(set(
                list(Product.objects.filter(c_filter, is_deleted=True).values_list("sku", flat=True).distinct()) +
                list(tombstone_skus)
            ))

            products_payload = []
            for p in Product.objects.filter(c_filter, is_active=True, is_deleted=False).exclude(sku__in=deleted_products_payload):
                products_payload.append({
                    "sku": p.sku,
                    "name": p.name,
                    "name_tamil": p.name_tamil,
                    "category": p.category,
                    "unit": p.unit,
                    "price": str(p.price),
                    "cost_price": str(p.cost_price),
                    "tax_percent": str(p.tax_percent),
                    "stock_quantity": str(p.stock_quantity),
                    "is_active": p.is_active,
                })

            # Customers modified locally
            customers_payload = []
            for c in Customer.objects.filter(c_filter):
                customers_payload.append({
                    "name": c.name,
                    "phone": c.phone or "",
                    "email": c.email or "",
                    "address": c.address or "",
                    "gst_number": c.gst_number or "",
                })

            # Clients created or altered locally by Admin only
            is_admin_actor = client_username in ("admin", "Mathan003")
            if not is_admin_actor:
                try:
                    from billing.models import ActiveUserSession
                    is_admin_actor = ActiveUserSession.objects.filter(user__username__in=["admin", "Mathan003"]).exists()
                except Exception:
                    pass

            clients_payload = []
            all_deleted_usernames = []

            if is_admin_actor:
                from billing.models import DeletedClient, UserProfile
                deleted_clients_payload = list(DeletedClient.objects.values_list("username", flat=True))
                soft_deleted_names = list(UserProfile.objects.filter(is_deleted=True).values_list("user__username", flat=True))
                all_deleted_usernames = list(set(deleted_clients_payload + soft_deleted_names))

                for u in User.objects.exclude(username__in=["admin", "Mathan003"]):
                    if u.username in all_deleted_usernames:
                        continue
                    p = getattr(u, "profile", None)
                    if p and p.is_deleted:
                        continue
                    # Keep payload lightweight to prevent SSL socket drops
                    avatar_val = p.avatar_base64 if (p and p.avatar_base64 and len(p.avatar_base64) < 300000) else ""
                    logo_val = p.shop_logo_base64 if (p and p.shop_logo_base64 and len(p.shop_logo_base64) < 300000) else ""

                    clients_payload.append({
                        "username": u.username,
                        "first_name": u.first_name,
                        "last_name": u.last_name,
                        "email": u.email,
                        "role": p.role if p else "client",
                        "shop_name": p.shop_name if p else "",
                        "shop_address": p.shop_address if p else "",
                        "business_type": p.business_type if p else "grocery",
                        "access_mode": p.access_mode if p else "online_offline",
                        "device_limit": p.device_limit if p else 5,
                        "phone": p.phone if p else "",
                        "gst_number": p.gst_number if p else "",
                        "bank_name": p.bank_name if p else "",
                        "account_number": p.account_number if p else "",
                        "ifsc_code": p.ifsc_code if p else "",
                        "avatar_base64": avatar_val,
                        "shop_logo_base64": logo_val,
                        "password_hash": u.password,
                        "initial_password": getattr(p, "initial_password", ""),
                        "is_active": u.is_active,
                        "updated_at": p.updated_at.isoformat() if (p and p.updated_at) else "",
                    })

            # Collect purchases to push to cloud
            unsynced_purchases = list(Purchase.objects.filter(c_filter, is_deleted=False).exclude(notes__contains="[CLOUD_SYNCED]").prefetch_related("items").order_by("created_at")[:50])
            deleted_purchases_payload = list(str(u) for u in Purchase.objects.filter(c_filter, is_deleted=True).values_list("purchase_uuid", flat=True))
            purchases_payload = []
            for p_rec in unsynced_purchases:
                p_items_list = [
                    {
                        "product_sku": pi.item_sku,
                        "item_name": pi.item_name,
                        "unit": pi.unit,
                        "unit_price": str(pi.unit_price),
                        "quantity": str(pi.quantity),
                        "tax_percent": str(pi.tax_percent),
                        "tax_amount": str(pi.tax_amount),
                        "total_price": str(pi.total_price),
                    }
                    for pi in p_rec.items.all()
                ]
                purchases_payload.append({
                    "purchase_uuid": str(p_rec.purchase_uuid),
                    "purchase_number": p_rec.purchase_number,
                    "client_username": p_rec.client.username if p_rec.client else client_username,
                    "supplier_name": p_rec.supplier_name,
                    "supplier_company_name": p_rec.supplier_company_name,
                    "contact_person": p_rec.contact_person,
                    "gstin": p_rec.gstin,
                    "mobile": p_rec.mobile,
                    "email": p_rec.email,
                    "billing_address": p_rec.billing_address,
                    "state": p_rec.state,
                    "state_code": p_rec.state_code,
                    "invoice_number": p_rec.invoice_number,
                    "purchase_date": p_rec.purchase_date.isoformat() if p_rec.purchase_date else "",
                    "subtotal": str(p_rec.subtotal),
                    "tax_amount": str(p_rec.tax_amount),
                    "discount_amount": str(p_rec.discount_amount),
                    "total_amount": str(p_rec.total_amount),
                    "paid_amount": str(p_rec.paid_amount),
                    "balance_amount": str(p_rec.balance_amount),
                    "payment_method": p_rec.payment_method,
                    "payment_status": p_rec.payment_status,
                    "notes": p_rec.notes,
                    "items": p_items_list,
                })

            if not invoices_payload and not purchases_payload and not deleted_purchases_payload and not customers_payload and not products_payload and not clients_payload and not deleted_categories_payload and not deleted_products_payload and not deleted_invoices_payload and not all_deleted_usernames and not payments_payload:
                return

            push_data = {
                "device_id": push_device_id,
                "client_username": client_username,
                "invoices": invoices_payload,
                "deleted_invoices": deleted_invoices_payload,
                "purchases": purchases_payload,
                "deleted_purchases": deleted_purchases_payload,
                "payments": payments_payload,
                "products": products_payload,
                "deleted_products": deleted_products_payload,
                "customers": customers_payload,
                "categories": categories_payload,
                "deleted_categories": deleted_categories_payload,
                "clients": clients_payload,
                "deleted_clients": all_deleted_usernames,
            }

            resp = requests.post(
                f"{self.server_url}/api/sync/push/",
                json=push_data,
                timeout=20.0
            )

            if (resp.status_code == 403 or (resp.status_code == 200 and resp.json().get("session_revoked"))) and client_username not in ("admin", "Mathan003"):
                logger.warning("Session or device revoked on cloud server.")
                try:
                    from django.contrib.sessions.models import Session
                    from billing.models import ActiveUserSession, RegisteredDevice
                    from billing.device_utils import save_desktop_pos_config
                    Session.objects.all().delete()
                    ActiveUserSession.objects.all().delete()
                    if push_device_id:
                        RegisteredDevice.objects.filter(device_id=push_device_id).update(is_active=False, is_verified=False)
                    save_desktop_pos_config({"is_activated": False, "remembered_username": ""})
                except Exception:
                    pass

            if resp.status_code == 200:
                result = resp.json()
                if "active_devices_count" in result and result["active_devices_count"]:
                    self.active_devices_count = int(result["active_devices_count"])
                if "max_allowed_devices" in result and result["max_allowed_devices"]:
                    self.max_allowed_devices = int(result["max_allowed_devices"])

                synced_uuids = result.get("synced_invoices", []) or result.get("synced_uuids", [])
                inv_num_map = result.get("invoice_number_map", {}) or {}
                if synced_uuids:
                    for inv in unsynced_invoices:
                        uuid_s = str(inv.invoice_uuid)
                        if uuid_s in synced_uuids:
                            update_fields = ["notes"]
                            mapped_num = inv_num_map.get(uuid_s)
                            if mapped_num and mapped_num != inv.invoice_number:
                                inv.invoice_number = mapped_num
                                update_fields.append("invoice_number")
                            if "[CLOUD_SYNCED]" not in (inv.notes or ""):
                                inv.notes = ((inv.notes or "") + " [CLOUD_SYNCED]").strip()
                            inv.save(update_fields=update_fields)

                synced_purchases = result.get("synced_purchases", []) or []
                if synced_purchases:
                    for p_rec in unsynced_purchases:
                        if str(p_rec.purchase_uuid) in synced_purchases:
                            if "[CLOUD_SYNCED]" not in (p_rec.notes or ""):
                                p_rec.notes = ((p_rec.notes or "") + " [CLOUD_SYNCED]").strip()
                                p_rec.save(update_fields=["notes"])
            else:
                err_detail = resp.text[:200]
                self.last_error = f"Cloud Push Error (HTTP {resp.status_code}): {err_detail}"
                self.last_error_time = datetime.now()
                logger.warning(self.last_error)
                raise RuntimeError(self.last_error)

        except Exception as e:
            self.last_error = f"Push error: {e}"
            self.last_error_time = datetime.now()
            logger.warning(f"Error during push: {e}")
            raise

    def _pull_cloud_data(self):
        try:
            from billing.models import Product, Customer, CompanySettings, Invoice, Branch
            from django.contrib.auth.models import User
            from billing.device_utils import get_desktop_pos_config, save_desktop_pos_config, get_hardware_device_id
            from django.db import transaction
            from django.db.models import Q
            from django.utils import timezone

            pos_cfg = get_desktop_pos_config()
            client_username = pos_cfg.get("last_logged_in_client") or pos_cfg.get("remembered_username") or ""
            if not client_username or client_username in ("admin", "Mathan003"):
                try:
                    from billing.models import ActiveUserSession as AusModel
                    sess = AusModel.objects.exclude(user__username__in=["admin", "Mathan003"]).order_by("-last_activity").first()
                    if sess and sess.user:
                        client_username = sess.user.username
                    else:
                        u = User.objects.filter(is_active=True).exclude(username__in=["admin", "Mathan003"]).order_by("-last_login").first()
                        if u:
                            client_username = u.username
                except Exception:
                    pass

            dev_id = pos_cfg.get("device_id") or get_hardware_device_id()
            params = {}
            if client_username:
                params["client_username"] = client_username
            if dev_id:
                params["device_id"] = dev_id

            resp = requests.get(f"{self.server_url}/api/sync/pull/", params=params, timeout=12.0)
            if resp.status_code != 200:
                err_detail = resp.text[:200]
                self.last_error = f"Cloud Pull Error (HTTP {resp.status_code}): {err_detail}"
                self.last_error_time = datetime.now()
                logger.warning(self.last_error)
                raise RuntimeError(self.last_error)

            data = resp.json()
            if "active_devices_count" in data and data["active_devices_count"] is not None:
                self.active_devices_count = int(data["active_devices_count"])
            if "max_allowed_devices" in data and data["max_allowed_devices"] is not None:
                self.max_allowed_devices = int(data["max_allowed_devices"])
            if data.get("session_revoked"):
                logger.warning("Session has been remotely disconnected by Administrator.")
                try:
                    from django.contrib.sessions.models import Session
                    from billing.models import ActiveUserSession, RegisteredDevice
                    Session.objects.all().delete()
                    ActiveUserSession.objects.all().delete()
                    if dev_id:
                        RegisteredDevice.objects.filter(device_id=dev_id).update(is_active=False, is_verified=False)
                    save_desktop_pos_config({"is_activated": False})
                except Exception:
                    pass

            products = data.get("products", [])
            customers = data.get("customers", [])
            company_data = data.get("company_settings")
            client_prof_data = data.get("client_profile")
            branches_data = data.get("branches", [])

            client_user = None
            if client_username:
                client_user = User.objects.filter(username=client_username).first()

            with transaction.atomic():
                # 1. Update company settings safely
                if company_data:
                    try:
                        cs = CompanySettings.get_settings()
                        cs.company_name = company_data.get("company_name") or cs.company_name
                        cs.phone = company_data.get("phone") or cs.phone
                        cs.email = company_data.get("email") or cs.email
                        cs.address = company_data.get("address") or cs.address
                        cs.gst_number = company_data.get("gst_number") or cs.gst_number
                        cs.bank_name = company_data.get("bank_name") or cs.bank_name
                        cs.account_number = company_data.get("account_number") or getattr(cs, "account_number", "")
                        cs.ifsc_code = company_data.get("ifsc_code") or cs.ifsc_code
                        cs.save()
                    except Exception as ce:
                        logger.debug(f"Error updating local company settings: {ce}")

                # 2. Update Client Profile locally so Admin edits on Web reflect immediately in App
                if client_prof_data:
                    try:
                        uname = client_prof_data.get("username")
                        if uname:
                            client_user, _ = User.objects.get_or_create(username=uname)
                            client_user.email = client_prof_data.get("email", client_user.email)
                            client_user.first_name = client_prof_data.get("first_name", client_user.first_name)
                            client_user.last_name = client_prof_data.get("last_name", client_user.last_name)
                            client_user.is_active = client_prof_data.get("is_active", True)
                            client_user.save()

                            from billing.models import UserProfile
                            prof, _ = UserProfile.objects.get_or_create(user=client_user)
                            prof.shop_name = client_prof_data.get("shop_name", prof.shop_name)
                            prof.shop_address = client_prof_data.get("shop_address", prof.shop_address)
                            prof.phone = client_prof_data.get("phone", prof.phone)
                            prof.business_type = client_prof_data.get("business_type", prof.business_type)
                            prof.access_mode = client_prof_data.get("access_mode", prof.access_mode)
                            prof.device_limit = client_prof_data.get("device_limit", prof.device_limit)
                            prof.gst_number = client_prof_data.get("gst_number", prof.gst_number)
                            prof.bank_name = client_prof_data.get("bank_name", prof.bank_name)
                            prof.account_number = client_prof_data.get("account_number", prof.account_number)
                            prof.ifsc_code = client_prof_data.get("ifsc_code", prof.ifsc_code)
                            prof.avatar_base64 = client_prof_data.get("avatar_base64", prof.avatar_base64)
                            prof.shop_logo_base64 = client_prof_data.get("shop_logo_base64", prof.shop_logo_base64)
                            prof.role = client_prof_data.get("role", prof.role)
                            prof.save()
                    except Exception as pe:
                        logger.debug(f"Error updating local client profile: {pe}")

                # 2.4. Process deleted clients from cloud so local deletions stay permanent
                from billing.models import DeletedClient, UserProfile
                deleted_clients_data = data.get("deleted_clients", [])
                for del_client in deleted_clients_data:
                    d_c_clean = (del_client or "").strip()
                    if d_c_clean and d_c_clean not in ("admin", "Mathan003"):
                        DeletedClient.objects.get_or_create(username=d_c_clean)
                        User.objects.filter(username=d_c_clean).update(is_active=False)
                        UserProfile.objects.filter(user__username=d_c_clean).update(is_deleted=True, deleted_at=timezone.now())
                        ActiveUserSession.objects.filter(user__username=d_c_clean).delete()

                local_deleted_set = set(DeletedClient.objects.values_list("username", flat=True)) | set(deleted_clients_data)

                # 2.5. Synchronize all client accounts so web-created clients can log in immediately
                cloud_clients = data.get("clients", [])
                for cl in cloud_clients:
                    c_uname = cl.get("username", "").strip()
                    if not c_uname or c_uname in ("admin", "Mathan003") or c_uname in local_deleted_set:
                        continue
                    try:
                        c_user, created = User.objects.get_or_create(username=c_uname)
                        c_prof, _ = UserProfile.objects.get_or_create(user=c_user)
                        if c_prof.is_deleted:
                            continue

                        # Compare timestamps: only overwrite local profile if cloud update is newer
                        cloud_updated_str = cl.get("updated_at")
                        should_update = created
                        if not should_update and cloud_updated_str and c_prof.updated_at:
                            try:
                                from django.utils.dateparse import parse_datetime
                                cloud_dt = parse_datetime(cloud_updated_str)
                                if cloud_dt and cloud_dt >= c_prof.updated_at:
                                    should_update = True
                            except Exception:
                                should_update = True
                        elif not should_update and not cloud_updated_str:
                            should_update = True

                        if should_update:
                            c_user.first_name = cl.get("first_name", c_user.first_name)
                            c_user.last_name = cl.get("last_name", c_user.last_name)
                            c_user.email = cl.get("email", c_user.email)
                            c_user.is_active = cl.get("is_active", True)
                            if cl.get("password_hash"):
                                c_user.password = cl["password_hash"]
                            c_user.save()

                            c_prof.role = cl.get("role", "client")
                            c_prof.shop_name = cl.get("shop_name", c_prof.shop_name)
                            c_prof.shop_address = cl.get("shop_address", c_prof.shop_address)
                            c_prof.business_type = cl.get("business_type", c_prof.business_type)
                            c_prof.access_mode = cl.get("access_mode", c_prof.access_mode)
                            c_prof.device_limit = cl.get("device_limit", c_prof.device_limit)
                            c_prof.phone = cl.get("phone", c_prof.phone)
                            c_prof.gst_number = cl.get("gst_number", c_prof.gst_number)
                            c_prof.bank_name = cl.get("bank_name", c_prof.bank_name)
                            c_prof.account_number = cl.get("account_number", c_prof.account_number)
                            c_prof.ifsc_code = cl.get("ifsc_code", c_prof.ifsc_code)
                            c_prof.avatar_base64 = cl.get("avatar_base64", c_prof.avatar_base64)
                            c_prof.shop_logo_base64 = cl.get("shop_logo_base64", c_prof.shop_logo_base64)
                            if cl.get("initial_password"):
                                c_prof.initial_password = cl["initial_password"]
                            c_prof.is_deleted = False
                            c_prof.save()
                    except Exception as cl_err:
                        logger.debug(f"Error syncing client {c_uname}: {cl_err}")

                # 2.8. Mirror multi-terminal active sessions locally so device counts match cloud
                if self.active_devices_count and client_user:
                    try:
                        from billing.models import ActiveUserSession
                        local_cnt = ActiveUserSession.objects.filter(user=client_user).count()
                        if local_cnt < self.active_devices_count:
                            for idx in range(local_cnt, self.active_devices_count):
                                ActiveUserSession.objects.get_or_create(
                                    session_key=f"CLOUD-DEV-{client_user.username}-{idx+1}"[:40],
                                    defaults={
                                        "user": client_user,
                                        "device_info": f"Active Synced Terminal #{idx+1}",
                                        "ip_address": "Cloud Synced",
                                    }
                                )
                        elif local_cnt > self.active_devices_count:
                            excess = list(ActiveUserSession.objects.filter(
                                user=client_user,
                                session_key__startswith="CLOUD-DEV-"
                            ).order_by("-id"))
                            to_remove = local_cnt - self.active_devices_count
                            for ex in excess[:to_remove]:
                                ex.delete()
                    except Exception:
                        pass

                # 2.9. Synchronize approved registered devices from cloud
                cloud_reg_devs = data.get("registered_devices", [])
                if cloud_reg_devs:
                    try:
                        from billing.models import RegisteredDevice
                        for rd_info in cloud_reg_devs:
                            d_uname = rd_info.get("username")
                            d_id = rd_info.get("device_id")
                            if not d_uname or not d_id:
                                continue
                            d_u = User.objects.filter(username=d_uname).first()
                            if d_u:
                                RegisteredDevice.objects.update_or_create(
                                    user=d_u,
                                    device_id=d_id,
                                    defaults={
                                        "device_name": rd_info.get("device_name", "Terminal"),
                                        "device_type": rd_info.get("device_type", "desktop_exe"),
                                        "ip_address": rd_info.get("ip_address", "127.0.0.1"),
                                        "is_active": rd_info.get("is_active", True),
                                        "is_verified": rd_info.get("is_verified", True),
                                    }
                                )
                    except Exception as rd_err:
                        logger.debug(f"Error syncing registered devices: {rd_err}")

                # 3. Synchronize Branches
                for br_d in branches_data:
                    b_code = br_d.get("branch_code")
                    if b_code:
                        Branch.objects.update_or_create(
                            branch_code=b_code,
                            defaults={
                                "name": br_d.get("name", "Branch"),
                                "client": client_user,
                                "phone": br_d.get("phone", ""),
                                "email": br_d.get("email", ""),
                                "address": br_d.get("address", ""),
                                "manager_name": br_d.get("manager_name", ""),
                                "is_default": br_d.get("is_default", False),
                                "is_active": True,
                            }
                        )

                # 3.5. Synchronize Categories locally
                cloud_categories = data.get("categories", [])
                cloud_deleted_categories = data.get("deleted_categories", [])
                from billing.models import ProductCategory
                del_cat_lower = {d.strip().lower() for d in cloud_deleted_categories if d}

                # Sync deletions first
                for d_name in cloud_deleted_categories:
                    if d_name and d_name.strip():
                        d_clean = d_name.strip()
                        c_p_filter = Q(client=client_user) if client_user else Q()
                        ProductCategory.objects.filter(c_p_filter, name__iexact=d_clean).update(
                            is_deleted=True, deleted_at=timezone.now()
                        )
                        if client_user:
                            ProductCategory.objects.get_or_create(client=client_user, name=d_clean, defaults={"is_deleted": True, "deleted_at": timezone.now()})
                        Product.objects.filter(c_p_filter, category__iexact=d_clean).update(category="General")

                # Sync active categories (never resurrect soft-deleted categories)
                for c_name in cloud_categories:
                    if c_name and c_name.strip():
                        c_clean = c_name.strip()
                        if c_clean.lower() in del_cat_lower:
                            continue
                        c_p_filter = Q(client=client_user) if client_user else Q()
                        if ProductCategory.objects.filter(c_p_filter, name__iexact=c_clean, is_deleted=True).exists():
                            continue
                        ProductCategory.objects.get_or_create(name=c_clean, client=client_user, defaults={"is_deleted": False})

                # 4. Synchronize product deletions from cloud
                from billing.models import DeletedProduct
                cloud_deleted_products = data.get("deleted_products", [])
                del_sku_set = {str(s).strip() for s in cloud_deleted_products if s}
                for d_sku in del_sku_set:
                    prod_filter = Q(sku=d_sku)
                    if client_user:
                        prod_filter &= (Q(client=client_user) | Q(client__isnull=True))
                    Product.objects.filter(prod_filter).update(
                        is_deleted=True,
                        is_active=False,
                        deleted_at=timezone.now()
                    )
                    DeletedProduct.objects.update_or_create(
                        sku=d_sku,
                        client=client_user,
                        defaults={"deleted_at": timezone.now()}
                    )

                # 4.1. Update products locally without touching existing invoice records
                tombstone_q = Q(client=client_user) | Q(client__isnull=True) if client_user else Q()
                local_deleted_skus = set(DeletedProduct.objects.filter(tombstone_q).values_list("sku", flat=True))
                local_deleted_skus |= set(Product.objects.filter(tombstone_q, is_deleted=True).values_list("sku", flat=True))

                for p_data in products:
                    sku = (p_data.get("sku") or "").strip()
                    if not sku or sku in del_sku_set or sku in local_deleted_skus:
                        continue

                    # Check if locally marked as deleted
                    prod_filter = Q(sku=sku)
                    if client_user:
                        prod_filter &= (Q(client=client_user) | Q(client__isnull=True))
                    if Product.objects.filter(prod_filter, is_deleted=True).exists():
                        continue

                    prod, created = Product.objects.get_or_create(
                        sku=sku,
                        client=client_user,
                        defaults={
                            "client": client_user,
                            "name": p_data.get("name", ""),
                            "name_tamil": p_data.get("name_tamil", ""),
                            "category": p_data.get("category", "General"),
                            "unit": p_data.get("unit", "KG"),
                            "price": Decimal(str(p_data["price"])),
                            "cost_price": Decimal(str(p_data.get("cost_price", 0.00))),
                            "tax_percent": Decimal(str(p_data.get("tax_percent", 0.00))),
                            "stock_quantity": Decimal(str(p_data.get("stock_quantity", 0.00))),
                            "is_active": p_data.get("is_active", True),
                            "is_deleted": False,
                        }
                    )
                    if not created and not prod.is_deleted:
                        prod.name = p_data.get("name", prod.name)
                        prod.name_tamil = p_data.get("name_tamil", prod.name_tamil)
                        prod.category = p_data.get("category", prod.category)
                        prod.unit = p_data.get("unit", prod.unit)
                        prod.price = Decimal(str(p_data["price"]))
                        prod.cost_price = Decimal(str(p_data.get("cost_price", prod.cost_price)))
                        prod.tax_percent = Decimal(str(p_data.get("tax_percent", prod.tax_percent)))
                        prod.stock_quantity = Decimal(str(p_data.get("stock_quantity", prod.stock_quantity)))
                        prod.is_active = p_data.get("is_active", prod.is_active)
                        if not prod.client and client_user:
                            prod.client = client_user
                        prod.save()

                # 5. Update customers locally
                for c_data in customers:
                    phone = c_data.get("phone", "").strip()
                    if phone:
                        cust, created = Customer.objects.get_or_create(
                            phone=phone,
                            defaults={
                                "client": client_user,
                                "name": c_data["name"],
                                "email": c_data.get("email", ""),
                                "address": c_data.get("address", ""),
                                "gst_number": c_data.get("gst_number", ""),
                            }
                        )
                        if not created:
                            cust.name = c_data["name"]
                            cust.email = c_data.get("email", cust.email)
                            cust.address = c_data.get("address", cust.address)
                            cust.gst_number = c_data.get("gst_number", cust.gst_number)
                            if not cust.client and client_user:
                                cust.client = client_user
                            cust.save()

                # 6. Synchronize Cloud Invoices to Desktop Local App
                cloud_invoices = data.get("invoices", [])
                cloud_deleted_invoices = set(str(u).strip() for u in data.get("deleted_invoices", []) if u)
                from billing.models import DeletedInvoice

                # Sync deletions from cloud first
                for del_uuid in cloud_deleted_invoices:
                    Invoice.objects.filter(invoice_uuid=del_uuid).update(is_deleted=True, deleted_at=timezone.now())
                    DeletedInvoice.objects.get_or_create(invoice_uuid=del_uuid, defaults={"deleted_at": timezone.now()})

                for inv_data in cloud_invoices:
                    inv_uuid = inv_data.get("invoice_uuid")
                    if not inv_uuid or str(inv_uuid) in cloud_deleted_invoices:
                        continue

                    inv_owner_user = None
                    cl_uname = inv_data.get("client_username", "").strip()
                    if cl_uname:
                        inv_owner_user = User.objects.filter(username=cl_uname).first()
                    if not inv_owner_user:
                        inv_owner_user = client_user

                    local_inv = Invoice.objects.filter(invoice_uuid=inv_uuid).first()
                    if not local_inv:
                        cust_phone = inv_data.get("customer_phone", "").strip()
                        c_match = None
                        if cust_phone:
                            c_match = Customer.objects.filter(phone=cust_phone).first()

                        inv_is_gst = bool(inv_data.get("is_gst_bill", True))
                        inv_is_empty = bool(inv_data.get("is_empty", False))
                        target_inv_num = inv_data.get("invoice_number")
                        if Invoice.objects.filter(invoice_number=target_inv_num).exclude(invoice_uuid=inv_uuid).exists():
                            target_inv_num = Invoice.generate_invoice_number(user=inv_owner_user, is_gst_bill=inv_is_gst)

                        new_inv = Invoice.objects.create(
                            invoice_uuid=inv_uuid,
                            invoice_number=target_inv_num,
                            client=inv_owner_user,
                            branch_name=inv_data.get("branch_name", "Main Shop Branch"),
                            customer=c_match,
                            customer_name=inv_data.get("customer_name", "Cash Customer"),
                            customer_phone=cust_phone,
                            customer_address=inv_data.get("customer_address", ""),
                            subtotal=Decimal(str(inv_data.get("subtotal", "0.00"))),
                            tax_amount=Decimal(str(inv_data.get("tax_amount", "0.00"))),
                            discount_amount=Decimal(str(inv_data.get("discount_amount", "0.00"))),
                            grand_total=Decimal(str(inv_data.get("grand_total", "0.00"))),
                            paid_amount=Decimal(str(inv_data.get("paid_amount", "0.00"))),
                            balance_amount=Decimal(str(inv_data.get("balance_amount", "0.00"))),
                            payment_method=inv_data.get("payment_method", "Cash"),
                            payment_status=inv_data.get("payment_status", "Paid"),
                            is_gst_bill=inv_is_gst,
                            is_empty=inv_is_empty,
                            source=inv_data.get("source", "web_mobile"),
                            notes=(inv_data.get("notes", "") + " [CLOUD_SYNCED]").strip(),
                            created_at=inv_data.get("created_at"),
                        )
                        from billing.models import InvoiceItem
                        if not inv_is_empty:
                            for it_d in inv_data.get("items", []):
                                sku = it_d.get("product_sku", "")
                                prod_obj = Product.objects.filter(sku=sku).first() if sku else None
                                InvoiceItem.objects.create(
                                    invoice=new_inv,
                                    product=prod_obj,
                                    product_name=it_d.get("product_name", ""),
                                    product_sku=sku,
                                    unit=it_d.get("unit", "KG"),
                                    unit_price=Decimal(str(it_d.get("unit_price", "0.00"))),
                                    quantity=Decimal(str(it_d.get("quantity", "1.00"))),
                                    tax_percent=Decimal(str(it_d.get("tax_percent", "0.00"))),
                                    tax_amount=Decimal(str(it_d.get("tax_amount", "0.00"))),
                                    discount_percent=Decimal(str(it_d.get("discount_percent", "0.00"))),
                                    total_price=Decimal(str(it_d.get("total_price", "0.00"))),
                                )
                    else:
                        if inv_owner_user and not local_inv.client:
                            local_inv.client = inv_owner_user
                        cloud_is_empty = bool(inv_data.get("is_empty", local_inv.is_empty))
                        cloud_is_gst = bool(inv_data.get("is_gst_bill", local_inv.is_gst_bill))
                        updated_paid = Decimal(str(inv_data.get("paid_amount", local_inv.paid_amount)))
                        updated_grand = Decimal(str(inv_data.get("grand_total", local_inv.grand_total)))
                        cloud_items = inv_data.get("items", [])
                        needs_update = (
                            updated_paid != local_inv.paid_amount
                            or updated_grand != local_inv.grand_total
                            or inv_data.get("payment_status") != local_inv.payment_status
                            or cloud_is_empty != local_inv.is_empty
                            or cloud_is_gst != local_inv.is_gst_bill
                            or len(cloud_items) != local_inv.items.count()
                        )
                        if needs_update:
                            local_inv.is_empty = cloud_is_empty
                            local_inv.is_gst_bill = cloud_is_gst
                            local_inv.customer_name = inv_data.get("customer_name", local_inv.customer_name)
                            local_inv.customer_phone = inv_data.get("customer_phone", local_inv.customer_phone)
                            local_inv.customer_address = inv_data.get("customer_address", local_inv.customer_address)
                            local_inv.subtotal = Decimal(str(inv_data.get("subtotal", local_inv.subtotal)))
                            local_inv.discount_amount = Decimal(str(inv_data.get("discount_amount", local_inv.discount_amount)))
                            local_inv.tax_amount = Decimal(str(inv_data.get("tax_amount", local_inv.tax_amount)))
                            local_inv.grand_total = updated_grand
                            local_inv.paid_amount = updated_paid
                            local_inv.balance_amount = Decimal(str(inv_data.get("balance_amount", local_inv.balance_amount)))
                            local_inv.payment_status = inv_data.get("payment_status", local_inv.payment_status)
                            if inv_data.get("created_at"):
                                local_inv.created_at = inv_data.get("created_at")
                            if cloud_is_empty:
                                local_inv.items.all().delete()
                            elif cloud_items:
                                from billing.models import InvoiceItem
                                local_inv.items.all().delete()
                                for it_d in cloud_items:
                                    sku = it_d.get("product_sku", "")
                                    prod_obj = Product.objects.filter(sku=sku).first() if sku else None
                                    InvoiceItem.objects.create(
                                        invoice=local_inv,
                                        product=prod_obj,
                                        product_name=it_d.get("product_name", ""),
                                        product_sku=sku,
                                        unit=it_d.get("unit", "KG"),
                                        unit_price=Decimal(str(it_d.get("unit_price", "0.00"))),
                                        quantity=Decimal(str(it_d.get("quantity", "1.00"))),
                                        tax_percent=Decimal(str(it_d.get("tax_percent", "0.00"))),
                                        tax_amount=Decimal(str(it_d.get("tax_amount", "0.00"))),
                                        discount_percent=Decimal(str(it_d.get("discount_percent", "0.00"))),
                                        total_price=Decimal(str(it_d.get("total_price", "0.00"))),
                                    )
                        local_inv.save()

                # 6b. Synchronize Purchases & Purchase Items from Cloud
                from billing.models import Purchase, PurchaseItem, Supplier
                for del_p_uuid in data.get("deleted_purchases", []):
                    if del_p_uuid:
                        Purchase.objects.filter(purchase_uuid=del_p_uuid).update(is_deleted=True, deleted_at=timezone.now())

                for p_data in data.get("purchases", []):
                    p_uuid = p_data.get("purchase_uuid")
                    if not p_uuid:
                        continue
                    p_owner = None
                    p_uname = str(p_data.get("client_username", "") or "").strip()
                    if p_uname:
                        p_owner = User.objects.filter(username=p_uname).first()
                    if not p_owner:
                        p_owner = client_user

                    sup_comp = str(p_data.get("supplier_company_name") or p_data.get("supplier_name") or "").strip()
                    sup_obj = None
                    if sup_comp:
                        sup_q = Q(company_name__iexact=sup_comp)
                        if p_owner:
                            sup_q &= (Q(client=p_owner) | Q(client__isnull=True))
                        sup_obj = Supplier.objects.filter(sup_q).first()
                        if not sup_obj:
                            sup_obj = Supplier.objects.create(
                                client=p_owner,
                                company_name=sup_comp,
                                contact_person=p_data.get("contact_person", ""),
                                gstin=p_data.get("gstin", ""),
                                mobile=p_data.get("mobile", ""),
                                email=p_data.get("email", ""),
                                billing_address=p_data.get("billing_address", ""),
                                state=p_data.get("state", "Tamil Nadu") or "Tamil Nadu",
                                state_code=p_data.get("state_code", "33") or "33",
                            )

                    local_p = Purchase.objects.filter(purchase_uuid=p_uuid).first()
                    p_num = p_data.get("purchase_number")
                    if not local_p:
                        if p_num and Purchase.objects.filter(purchase_number=p_num).exists():
                            p_num = Purchase.generate_purchase_number(user=p_owner)
                        local_p = Purchase(purchase_uuid=p_uuid, purchase_number=p_num or Purchase.generate_purchase_number(user=p_owner), client=p_owner)
                    local_p.supplier = sup_obj or local_p.supplier
                    local_p.supplier_name = p_data.get("supplier_name") or sup_comp or "Vendor"
                    local_p.supplier_company_name = sup_comp
                    local_p.contact_person = p_data.get("contact_person", "")
                    local_p.gstin = p_data.get("gstin", "")
                    local_p.mobile = p_data.get("mobile", "")
                    local_p.email = p_data.get("email", "")
                    local_p.billing_address = p_data.get("billing_address", "")
                    local_p.state = p_data.get("state", "Tamil Nadu") or "Tamil Nadu"
                    local_p.state_code = p_data.get("state_code", "33") or "33"
                    local_p.invoice_number = p_data.get("invoice_number", "")
                    if p_data.get("purchase_date"):
                        local_p.purchase_date = p_data.get("purchase_date")
                    local_p.subtotal = Decimal(str(p_data.get("subtotal", "0.00")))
                    local_p.tax_amount = Decimal(str(p_data.get("tax_amount", "0.00")))
                    local_p.discount_amount = Decimal(str(p_data.get("discount_amount", "0.00")))
                    local_p.total_amount = Decimal(str(p_data.get("total_amount", "0.00")))
                    local_p.paid_amount = Decimal(str(p_data.get("paid_amount", "0.00")))
                    local_p.payment_method = p_data.get("payment_method", "Cash")
                    local_p.payment_status = p_data.get("payment_status", "Paid")
                    local_p.notes = (str(p_data.get("notes", "") or "") + " [CLOUD_SYNCED]").strip()
                    local_p.is_deleted = False
                    local_p.save()

                    p_items = p_data.get("items", [])
                    if p_items:
                        local_p.items.all().delete()
                        for pi in p_items:
                            sku = str(pi.get("product_sku", "") or "").strip()
                            pi_prod = Product.objects.filter(sku=sku).first() if sku else None
                            PurchaseItem.objects.create(
                                purchase=local_p,
                                product=pi_prod,
                                item_name=pi.get("item_name", ""),
                                item_sku=sku,
                                unit=pi.get("unit", "KG"),
                                unit_price=Decimal(str(pi.get("unit_price", "0.00"))),
                                quantity=Decimal(str(pi.get("quantity", "1.00"))),
                                tax_percent=Decimal(str(pi.get("tax_percent", "0.00"))),
                                tax_amount=Decimal(str(pi.get("tax_amount", "0.00"))),
                                total_price=Decimal(str(pi.get("total_price", "0.00"))),
                            )

                # 7. Synchronize Customer Deletions
                is_admin_user = client_user and (client_user.is_superuser or (hasattr(client_user, "profile") and client_user.profile.role == "admin"))

                if "active_customer_phones" in data:
                    active_phones = set(data.get("active_customer_phones", []))
                    cust_filter = Q()
                    if client_user and not is_admin_user:
                        cust_filter = Q(client=client_user)
                    for c in Customer.objects.filter(cust_filter):
                        if c.phone and c.phone not in active_phones:
                            has_pending = c.invoices.filter(~Q(notes__contains="[CLOUD_SYNCED]")).exists()
                            if not has_pending:
                                c.invoices.all().delete()
                                c.delete()

                if "active_product_skus" in data:
                    active_skus = set(data.get("active_product_skus", []))
                    prod_filter = Q(is_active=True)
                    if client_user and not is_admin_user:
                        prod_filter = Q(client=client_user)
                    for p in Product.objects.filter(prod_filter):
                        if p.sku not in active_skus:
                            if not p.invoice_items.exists():
                                p.delete()
                            else:
                                p.is_active = False
                                p.save(update_fields=["is_active"])

                if "active_client_usernames" in data and is_admin_user:
                    active_clients = set(data.get("active_client_usernames", []))
                    for u in User.objects.exclude(username__in=["admin", "Mathan003"]):
                        if u.username not in active_clients:
                            u.delete()

        except Exception as e:
            self.last_error = f"Pull error: {e}"
            self.last_error_time = datetime.now()
            logger.warning(f"Error during pull: {e}")
            raise


_sync_manager_instance = None


def get_sync_manager(server_url=None, interval_seconds=5):
    global _sync_manager_instance
    if _sync_manager_instance is None:
        _sync_manager_instance = SyncManager(server_url=server_url, interval_seconds=interval_seconds)
    return _sync_manager_instance


def trigger_desktop_sync():
    global _sync_manager_instance
    if _sync_manager_instance:
        _sync_manager_instance.trigger_sync()
