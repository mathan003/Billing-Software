import os
import sys
import time
import uuid
import base64
import csv
from pathlib import Path
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps
from django.shortcuts import render, redirect, get_object_or_404
from django.conf import settings
from django.utils import timezone
from django.db import IntegrityError, transaction
from django.db.models import Sum, Count, Q, F
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import HttpResponse, JsonResponse, HttpResponseForbidden
from django.views.decorators.cache import never_cache
from .models import (
    Product, ProductCategory, Customer, Invoice, InvoiceItem, Purchase, PurchaseItem, Supplier,
    PaymentRecord, ActiveUserSession, RegisteredDevice, UserProfile, ActivityLog,
    CompanySettings, Branch, StockLog, SoftwareUpdate, SyncLog, purge_old_customer_data, log_activity,
    SavedReport, purge_expired_deleted_items, DeletedClient, ProductReturn, amount_to_words_inr
)
from .device_utils import (
    get_hardware_device_id, get_desktop_pos_config, save_desktop_pos_config,
    clear_desktop_remembered_user, is_desktop_environment, check_internet_connection
)
from .pdf_generator import generate_invoice_pdf, generate_statement_pdf, generate_sales_report_pdf, generate_purchase_report_pdf
from .views_admin import admin_module_view, admin_db_health_api
from .views_client import client_module_view, client_quick_status_api
from .views_customer import customer_module_view, customer_quick_metrics_api


def admin_required(view_func):
    """
    Decorator that restricts view access strictly to users with Admin privileges.
    Normal client users are completely blocked and redirected to dashboard.
    """
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        is_admin = request.user.is_superuser or (
            hasattr(request.user, "profile") and request.user.profile.role == "admin"
        )
        if not is_admin:
            messages.warning(request, "Access Denied: You are in Client/Cashier mode. Please click 'Admin Panel (நிர்வாகம்)' on the navigation bar to unlock using the Administrator password.")
            return redirect("billing:dashboard")
        return view_func(request, *args, **kwargs)
    return _wrapped


def is_admin_user(user):
    """Checks if a user has administrator status."""
    if not user or not user.is_authenticated:
        return False
    return user.is_superuser or (hasattr(user, "profile") and user.profile.role == "admin")


def get_client_filter(request):
    """
    Returns a Q filter that guarantees strict multi-tenant isolation.
    - Administrators have global overview access across all records.
    - Client users are strictly constrained to records owned by their account.
    """
    if not request.user.is_authenticated:
        return Q(pk__in=[])
    if is_admin_user(request.user):
        return Q()
    return Q(client=request.user)


def get_client_user(request):
    """Returns current user for assigning FK ownership."""
    if not request.user.is_authenticated:
        return None
    return request.user


def get_branch_filter(request):
    """Returns branch filter: own branches or default/shared branches."""
    if not request.user.is_authenticated:
        return Q(is_active=True)
    if is_admin_user(request.user):
        return Q(is_active=True)
    return Q(is_active=True) & (Q(client=request.user) | Q(client__isnull=True))


def get_date_bounds(start_d, end_d=None):
    """
    Constructs robust timezone-aware datetime bounds for date-range queries.
    Works seamlessly on both MySQL (where CONVERT_TZ may return NULL if time zones aren't loaded)
    and SQLite (where strings are stored in ISO format), guaranteeing zero date-shift errors.
    """
    from datetime import time as dt_time
    if end_d is None:
        end_d = start_d
    start_dt = timezone.make_aware(datetime.combine(start_d, dt_time.min))
    end_dt = timezone.make_aware(datetime.combine(end_d, dt_time.max))
    return start_dt, end_dt


def check_user_has_gst(user):
    """
    Returns True only if the specified user or shop has an active, non-empty GST number.
    GST is strictly optional and not mandatory for clients. If not configured, tax calculation is skipped.
    """
    if not user or not user.is_authenticated:
        return False
    if hasattr(user, "profile") and user.profile.gst_number and user.profile.gst_number.strip():
        return True
    if is_admin_user(user):
        from .models import CompanySettings
        c_set = CompanySettings.objects.first()
        if c_set and c_set.gst_number and c_set.gst_number.strip():
            return True
    return False


def get_available_categories(request):
    """
    Returns a sorted distinct list of categories combining ProductCategory records,
    distinct Product categories, and default retail departments for the active client/admin.
    Guarantees strict multi-tenant isolation and persistent category deletion across page refreshes.
    """
    if not request.user.is_authenticated:
        return ["General"]

    c_filter = get_client_filter(request)
    client_user = get_client_user(request)

    # Initial seeding: ONLY if this client has zero categories (neither active nor deleted)
    # AND zero products created. Once initialized or if any categories/tombstones exist, never re-seed!
    if not is_admin_user(request.user) and client_user:
        has_any_cat = ProductCategory.objects.filter(client=client_user).exists()
        has_any_prod = Product.objects.filter(client=client_user).exists()
        if not has_any_cat and not has_any_prod:
            initial_cats = [
                "General", "Grocery", "Fruits", "Vegetables",
                "Snacks", "Beverages", "Dairy", "Spices",
                "Stationery", "Electronics"
            ]
            for c_name in initial_cats:
                ProductCategory.objects.get_or_create(name=c_name, client=client_user, defaults={"is_deleted": False})

    # Find all deleted categories for this client and globally
    deleted_names = set(ProductCategory.objects.filter(c_filter, is_deleted=True).values_list("name", flat=True))
    if client_user:
        deleted_names |= set(ProductCategory.objects.filter(client=client_user, is_deleted=True).values_list("name", flat=True))
    deleted_names_lower = {d.strip().lower() for d in deleted_names if d}

    # Active saved categories
    saved_cats = set(ProductCategory.objects.filter(c_filter, is_deleted=False).exclude(name="").values_list("name", flat=True))

    # Product categories from active products
    prod_cats = set(Product.objects.filter(c_filter, is_active=True, is_deleted=False).exclude(category="").values_list("category", flat=True))

    # Exclude deleted categories from both saved_cats and prod_cats
    active_saved = {c.strip() for c in saved_cats if c and c.strip().lower() not in deleted_names_lower}
    active_prod = {c.strip() for c in prod_cats if c and c.strip().lower() not in deleted_names_lower}

    all_cats = {"General"} | active_saved | active_prod
    return sorted([c for c in all_cats if c and (c.lower() == "general" or c.lower() not in deleted_names_lower)])





def trigger_desktop_sync_safe():
    """Triggers non-blocking desktop background sync with Private AIC Cloud if active."""
    try:
        from windows_app.sync_manager import trigger_desktop_sync
        trigger_desktop_sync()
    except Exception:
        pass


# ==========================================
# AUTHENTICATION (Login only, Max 5 Sessions)
# ==========================================

def login_view(request):
    """
    Dedicated Login Page:
    - Same fixed login link for everyone: /login/
    - Desktop App (EXE):
        * First-time login: Mandatory internet connection to verify credentials and register device with server.
        * Subsequent logins on same machine: Remembers username, requires PASSWORD ONLY.
        * Offers option to switch account if needed.
    - Web Browser:
        * Always prompts for both username and password every time ('web login every time').
    - Strict Admin Device Quotas:
        * Admin specifies allowed devices (e.g., 5 devices).
        * Exactly allowed number can login. A 6th device is STRICTLY BLOCKED with a clear error.
    - Access Mode Split:
        * 'offline_only' clients cannot log in via Web.
        * 'online_only' clients cannot log in via Desktop App.
    """
    if request.user.is_authenticated:
        sec = request.session.get("sec_token")
        if not sec:
            sec = uuid.uuid4().hex[:12]
            request.session["sec_token"] = sec
        return redirect(f"/?sec={sec}")

    is_desktop = is_desktop_environment(request)
    pos_cfg = get_desktop_pos_config() if is_desktop else {}
    switch_user = request.GET.get("switch_user") == "1"
    login_admin = request.GET.get("login_admin") == "1"

    if (switch_user or login_admin) and is_desktop:
        clear_desktop_remembered_user()
        pos_cfg = get_desktop_pos_config()

    remembered_username = pos_cfg.get("remembered_username", "") if is_desktop else ""
    if login_admin:
        remembered_username = "Mathan003"
    is_first_time_desktop = is_desktop and not bool(pos_cfg.get("is_activated"))
    device_id = get_hardware_device_id() if is_desktop else (
        request.POST.get("device_id") or request.COOKIES.get("billing_device_id") or f"WEB-{uuid.uuid4().hex[:12].upper()}"
    )

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        admin_otp = request.POST.get("admin_otp", "").strip()

        device_type = "desktop_exe" if is_desktop else "web_browser"
        device_name = "Windows POS Terminal" if is_desktop else (request.META.get("HTTP_USER_AGENT", "Web Browser")[:100])
        ip_addr = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or request.META.get("REMOTE_ADDR", "127.0.0.1")

        # For desktop app in password-only mode, fallback to remembered username if not submitted
        if not username and is_desktop and remembered_username:
            username = remembered_username

        if not username or not password:
            messages.error(request, "Please enter your login credentials.")
            return render(request, "billing/login.html", {
                "is_desktop_app": is_desktop,
                "remembered_username": remembered_username,
                "is_first_time_desktop": is_first_time_desktop,
                "device_id": device_id,
            })

        # 1. Authenticate locally (exact or case-insensitive username) with AIC Cloud fallback
        user = authenticate(request, username=username, password=password)
        if user is None:
            matched_u = User.objects.filter(username__iexact=username).first()
            if matched_u:
                user = authenticate(request, username=matched_u.username, password=password)

        cloud_verified = False
        if user is None:
            try:
                cfg_for_auth = pos_cfg or get_desktop_pos_config() or {}
                cloud_url = (cfg_for_auth.get("server_url") or os.getenv("CLOUD_SERVER_URL", "")).strip().rstrip("/")
                if cloud_url and cfg_for_auth.get("enable_cloud_sync", True):
                    import requests as _req
                    auth_resp = _req.post(
                        f"{cloud_url}/api/sync/auth/",
                        json={
                            "username": username,
                            "password": password,
                            "device_id": device_id or get_hardware_device_id(),
                            "device_name": device_name,
                        },
                        timeout=4.0,
                    )
                    if auth_resp.status_code == 200:
                        auth_data = auth_resp.json()
                        if auth_data.get("status") in ("success", "otp_required"):
                            u_info = auth_data.get("user") or {}
                            p_info = auth_data.get("profile") or {}
                            canonical_uname = (u_info.get("username") or username).strip()
                            local_u, _ = User.objects.get_or_create(username=canonical_uname)
                            local_u.email = u_info.get("email", local_u.email)
                            local_u.first_name = u_info.get("first_name", local_u.first_name)
                            local_u.last_name = u_info.get("last_name", local_u.last_name)
                            local_u.is_staff = bool(u_info.get("is_staff", False))
                            local_u.is_superuser = bool(u_info.get("is_superuser", False))
                            local_u.is_active = True
                            local_u.set_password(password)
                            local_u.save()

                            local_prof, _ = UserProfile.objects.get_or_create(user=local_u)
                            if p_info:
                                local_prof.role = p_info.get("role", local_prof.role or "client")
                                local_prof.shop_name = p_info.get("shop_name", local_prof.shop_name)
                                local_prof.shop_address = p_info.get("shop_address", local_prof.shop_address)
                                local_prof.business_type = p_info.get("business_type", local_prof.business_type)
                                local_prof.access_mode = p_info.get("access_mode", local_prof.access_mode)
                                local_prof.device_limit = p_info.get("device_limit", local_prof.device_limit or 5)
                                local_prof.phone = p_info.get("phone", local_prof.phone)
                                local_prof.gst_number = p_info.get("gst_number", local_prof.gst_number)
                            local_prof.is_deleted = False
                            local_prof.save()
                            user = authenticate(request, username=canonical_uname, password=password)
                            cloud_verified = (auth_data.get("status") == "success")
            except Exception:
                pass

        if user is None:
            messages.error(request, "Invalid username or password. Please try again.")
            return render(request, "billing/login.html", {
                "is_desktop_app": is_desktop,
                "remembered_username": remembered_username,
                "is_first_time_desktop": is_first_time_desktop,
                "device_id": device_id,
            })

        profile = getattr(user, "profile", None)
        is_admin_user = user.is_superuser or (profile and profile.role == "admin")

        # 1b. Enforce Single-Client Login Lock (if configured by Admin)
        company_cfg = CompanySettings.get_settings()
        locked_client = (getattr(company_cfg, "locked_client_username", "") or "").strip()
        if locked_client and not is_admin_user and user.username.lower() != locked_client.lower():
            messages.error(
                request,
                f"Access Restricted: This software is locked exclusively to client '{locked_client}'. Other client logins are not permitted."
            )
            return render(request, "billing/login.html", {
                "is_desktop_app": is_desktop,
                "remembered_username": remembered_username,
                "is_first_time_desktop": is_first_time_desktop,
                "device_id": device_id,
            })

        # 2. Check Device Authorization (Offline first, Zero Cloud)
        device_id = device_id or get_hardware_device_id()
        reg_device = RegisteredDevice.objects.filter(
            user=user,
            device_id=device_id,
            is_active=True,
            is_verified=True
        ).first()

        # CASE A & C: Unregistered Device -> Enforce device_limit, then require 6-Digit Email OTP
        if reg_device is None:
            max_devices = profile.device_limit if (profile and profile.device_limit) else (2 if is_admin_user else 5)
            active_verified_count = RegisteredDevice.objects.filter(
                user=user, is_active=True, is_verified=True
            ).count()
            if active_verified_count >= max_devices:
                messages.error(
                    request,
                    f"Device limit exceeded: Maximum {max_devices} authorized devices allowed for '{user.username}'. Please revoke an existing device from the Admin Panel first."
                )
                return render(request, "billing/login.html", {
                    "is_desktop_app": is_desktop,
                    "remembered_username": remembered_username,
                    "is_first_time_desktop": is_first_time_desktop,
                    "device_id": device_id,
                })

            pending_device, _ = RegisteredDevice.objects.get_or_create(
                user=user,
                device_id=device_id,
                defaults={
                    "device_name": device_name,
                    "device_type": device_type,
                    "ip_address": ip_addr,
                    "is_active": True,
                    "is_verified": False,
                }
            )

            smtp_configured = bool(
                getattr(settings, "EMAIL_HOST_USER", "").strip()
                and getattr(settings, "EMAIL_HOST_PASSWORD", "").strip()
            )
            if cloud_verified or not smtp_configured:
                pending_device.is_active = True
                pending_device.is_verified = True
                pending_device.ip_address = ip_addr
                pending_device.device_name = device_name
                pending_device.last_login = timezone.now()
                pending_device.save(update_fields=["is_active", "is_verified", "ip_address", "device_name", "last_login"])
                log_activity(
                    request,
                    "DEVICE_VERIFY",
                    f"Device '{device_name}' ({device_id[:12]}) authorized for '{user.username}'.",
                    ip_address=ip_addr
                )
            elif admin_otp:
                # User submitted the 6-digit OTP
                admin_otp_email = getattr(settings, "ADMIN_OTP_EMAIL", "mathan9361m@gmail.com")
                if pending_device.verify_otp(admin_otp):
                    log_activity(
                        request,
                        "DEVICE_VERIFY",
                        f"Device '{device_name}' ({device_id[:12]}) verified & authorized via OTP for '{user.username}'.",
                        ip_address=ip_addr
                    )
                    messages.success(request, f"Device successfully authorized! Welcome, {user.username}.")
                else:
                    err_msg = f"Invalid or expired 6-Digit Verification OTP (Valid for 5 minutes). Please check {admin_otp_email}."
                    if pending_device.otp_failed_attempts >= 5:
                        allowed, _, _ = RegisteredDevice.can_request_otp(user)
                        if allowed:
                            err_msg = f"Too many failed OTP attempts. A new OTP has been generated and sent to {admin_otp_email}."
                            pending_device.generate_otp(send_email=True)
                        else:
                            err_msg = "Daily OTP request limit reached (maximum 5 OTP requests per client per day). Please try again tomorrow."
                    messages.error(request, err_msg)
                    return render(request, "billing/login.html", {
                        "is_desktop_app": is_desktop,
                        "device_id": device_id,
                        "otp_required": True,
                        "username": username,
                        "password": password,
                        "admin_email": admin_otp_email,
                    })
            else:
                # First time login on this device: enforce 5 OTP requests/day per client
                admin_otp_email = getattr(settings, "ADMIN_OTP_EMAIL", "mathan9361m@gmail.com")
                allowed, _, _ = RegisteredDevice.can_request_otp(user)
                if not allowed:
                    messages.error(
                        request,
                        "Daily OTP request limit reached (maximum 5 OTP requests per client per day). Please try again tomorrow or contact the administrator."
                    )
                    return render(request, "billing/login.html", {
                        "is_desktop_app": is_desktop,
                        "device_id": device_id,
                        "otp_required": True,
                        "username": username,
                        "password": password,
                        "admin_email": admin_otp_email,
                    })

                pending_device.generate_otp(send_email=True)
                pending_device.ip_address = ip_addr
                pending_device.device_name = device_name
                pending_device.save(update_fields=["ip_address", "device_name"])

                log_activity(
                    request,
                    "DEVICE_OTP",
                    f"New device verification requested for '{user.username}' on '{device_name}' ({device_id[:12]}). OTP dispatched to {admin_otp_email}.",
                    ip_address=ip_addr
                )
                messages.info(
                    request,
                    f"New device detected. A 6-digit verification code has been sent to {admin_otp_email} (Valid for 5 minutes). Please enter the OTP to authorize this computer."
                )
                return render(request, "billing/login.html", {
                    "is_desktop_app": is_desktop,
                    "device_id": device_id,
                    "otp_required": True,
                    "username": username,
                    "password": password,
                    "admin_email": admin_otp_email,
                })
        else:
            # CASE B: Next login on the same device - already authorized!
            # Allow login directly without OTP. Do not send OTP to administrator email.
            reg_device.ip_address = ip_addr
            reg_device.device_name = device_name
            reg_device.last_login = timezone.now()
            reg_device.save(update_fields=["ip_address", "device_name", "last_login"])

        # 4. Save persistent local configuration & Erase previous client data if switching client
        if is_desktop or os.environ.get("USE_SQLITE") == "True":
            is_user_admin = user.is_superuser or (getattr(user, "profile", None) and user.profile.role == "admin")
            last_client = pos_cfg.get("last_logged_in_client", "")
            if not is_user_admin:
                # Multi-tenant safety: Preserve all client data locally without wiping.
                # Each client's records are strictly isolated and queried by client_id.

                save_desktop_pos_config({
                    "device_id": device_id,
                    "remembered_username": user.username,
                    "last_logged_in_client": user.username,
                    "shop_name": getattr(profile, "shop_name", ""),
                    "is_activated": True,
                })
            else:
                # When Admin logs in, preserve client data on terminal
                save_desktop_pos_config({
                    "device_id": device_id,
                    "is_activated": True,
                })

        # 5. Login and create session
        login(request, user)
        if not request.session.session_key:
            request.session.save()

        session_key = request.session.session_key
        sec_token = uuid.uuid4().hex[:12]
        request.session["sec_token"] = sec_token

        ActiveUserSession.objects.update_or_create(
            session_key=session_key[:40],
            defaults={
                "user": user,
                "device_info": f"{device_name} ({device_id[:12]})",
                "ip_address": ip_addr,
            }
        )

        role_title = f"Administrator ({profile.device_limit if profile else 2} Devices)" if is_admin_user else f"Client Operator (Max {profile.device_limit if profile else 5} Devices)"
        log_activity(
            request,
            "LOGIN",
            f"{role_title} '{user.username}' logged in successfully ({device_name} | IP: {ip_addr})."
        )

        messages.success(request, f"Welcome back, {user.username}!")
        next_url = request.GET.get("next") or request.POST.get("next")
        if next_url and next_url.startswith("/"):
            target_url = f"{next_url}{'&' if '?' in next_url else '?'}sec={sec_token}"
        elif login_admin or is_admin_user:
            target_url = f"/admin-panel/?sec={sec_token}"
        else:
            target_url = f"/?sec={sec_token}"
        response = redirect(target_url)
        response.set_cookie("billing_device_id", device_id, max_age=365*24*3600*5)
        if is_desktop:
            response.set_cookie("is_desktop_pos", "true", max_age=365*24*3600*5)
        return response

    return render(request, "billing/login.html", {
        "is_desktop_app": is_desktop,
        "remembered_username": remembered_username,
        "is_first_time_desktop": is_first_time_desktop,
        "device_id": device_id,
    })


def resend_device_otp(request):
    """
    Resends 6-digit verification OTP to mathan9361m@gmail.com with a 60-second cooldown limit.
    """
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        device_id = request.POST.get("device_id", "").strip() or get_hardware_device_id()

        user = User.objects.filter(username=username).first()
        if not user:
            messages.error(request, "User account not found.")
            return redirect("billing:login")

        pending_device, _ = RegisteredDevice.objects.get_or_create(
            user=user,
            device_id=device_id,
            defaults={
                "device_name": "Windows POS Terminal",
                "is_active": True,
                "is_verified": False,
            }
        )

        # 60-second rate limit cooldown
        admin_otp_email = getattr(settings, "ADMIN_OTP_EMAIL", "mathan9361m@gmail.com")
        if pending_device.otp_created_at:
            elapsed = (timezone.now() - pending_device.otp_created_at).total_seconds()
            if elapsed < 60:
                wait_secs = int(60 - elapsed)
                messages.warning(request, f"Please wait {wait_secs} seconds before requesting a new OTP.")
                return render(request, "billing/login.html", {
                    "is_desktop_app": is_desktop_environment(request),
                    "device_id": device_id,
                    "otp_required": True,
                    "username": username,
                    "admin_email": admin_otp_email,
                })

        allowed, _, _ = RegisteredDevice.can_request_otp(user)
        if not allowed:
            messages.error(
                request,
                "Daily OTP request limit reached (maximum 5 OTP requests per client per day). Please try again tomorrow."
            )
            return render(request, "billing/login.html", {
                "is_desktop_app": is_desktop_environment(request),
                "device_id": device_id,
                "otp_required": True,
                "username": username,
                "admin_email": admin_otp_email,
            })

        pending_device.generate_otp(send_email=True)
        messages.success(request, f"A new 6-digit OTP has been sent to {admin_otp_email} (Valid for 5 minutes).")

        return render(request, "billing/login.html", {
            "is_desktop_app": is_desktop_environment(request),
            "device_id": device_id,
            "otp_required": True,
            "username": username,
            "admin_email": admin_otp_email,
        })

    return redirect("billing:login")


def logout_view(request):
    """Logs out and removes the active device session"""
    session_key = request.session.session_key
    if request.user.is_authenticated:
        log_activity(request, "LOGOUT", f"User '{request.user.username}' logged out.")
    if session_key:
        ActiveUserSession.objects.filter(session_key=session_key[:40]).delete()
    logout(request)
    msg = "You have been logged out successfully. Please enter your password to unlock POS." if is_desktop_environment(request) else "You have been logged out successfully. Please enter your username and password to log in."
    messages.info(request, msg)
    return redirect("billing:login")


# ==========================================
# DASHBOARD (Metrics, Add Customer, Quick Bill)
# ==========================================

def dashboard(request):
    if is_admin_user(request.user):
        return redirect("billing:admin_panel")

    today = timezone.localdate()
    today_start, today_end = get_date_bounds(today)
    c_filter = get_client_filter(request)
    b_filter = get_branch_filter(request)

    # 1. Today's Invoices & Total Sales scoped to client (exclude empty placeholder bills)
    today_invoices = Invoice.objects.filter(
        c_filter,
        is_deleted=False,
        is_empty=False,
        created_at__gte=today_start,
        created_at__lte=today_end
    ).select_related("customer", "branch").prefetch_related("items").order_by("-created_at")
    today_sales = today_invoices.aggregate(Sum("grand_total"))["grand_total__sum"] or Decimal("0.00")
    today_bills_count = today_invoices.count()

    # 2. Customer Paid TODAY (replaces previous Total Buy!)
    client_invoices_all = Invoice.objects.filter(c_filter, is_deleted=False, is_empty=False)
    today_payments = PaymentRecord.objects.filter(invoice__in=today_invoices).aggregate(Sum("amount"))["amount__sum"] or Decimal("0.00")
    if today_payments == Decimal("0.00") and today_invoices.exists():
        today_payments = today_invoices.aggregate(Sum("paid_amount"))["paid_amount__sum"] or Decimal("0.00")
    today_customer_paid = today_payments

    # All-time customer payments for this client
    all_time_customer_paid = client_invoices_all.aggregate(Sum("paid_amount"))["paid_amount__sum"] or Decimal("0.00")

    # 3. Pending Amounts (Total Balance / Due across all customers of this client)
    total_pending_amount = client_invoices_all.aggregate(Sum("balance_amount"))["balance_amount__sum"] or Decimal("0.00")

    # Total counts
    total_invoices_count = client_invoices_all.count()
    low_stock_count = Product.objects.filter(c_filter, is_deleted=False, stock_quantity__lte=5, is_active=True).count()

    # 4. Pending Customers Breakdown (Customers who currently have pending payments)
    pending_customers_qs = Customer.objects.filter(c_filter, is_deleted=False).annotate(
        calc_pending=Sum("invoices__balance_amount", filter=Q(invoices__is_deleted=False)),
        calc_billed=Sum("invoices__grand_total", filter=Q(invoices__is_deleted=False)),
        calc_paid=Sum("invoices__paid_amount", filter=Q(invoices__is_deleted=False)),
        due_bills_count=Count("invoices", filter=Q(invoices__balance_amount__gt=0, invoices__is_deleted=False))
    ).filter(calc_pending__gt=0).order_by("-calc_pending")

    pending_customers = []
    for c in pending_customers_qs[:50]:
        pending_customers.append({
            "id": c.id,
            "customer": c,
            "name": c.name,
            "phone": c.phone or "-",
            "address": c.address or "-",
            "total_billed": c.calc_billed or Decimal("0.00"),
            "total_paid": c.calc_paid or Decimal("0.00"),
            "balance_amount": c.calc_pending or Decimal("0.00"),
            "bills_count": c.due_bills_count,
        })

    # One-off walkin bills with balance due
    walkin_pending = client_invoices_all.filter(customer__isnull=True, balance_amount__gt=0).order_by("-created_at")[:20]

    recent_invoices = client_invoices_all.select_related("customer", "branch").prefetch_related("items").order_by("-created_at")[:10]
    recent_returns = ProductReturn.objects.filter(
        c_filter, is_deleted=False
    ).select_related("invoice", "customer", "product").order_by("-created_at")[:30]
    total_returns_count = ProductReturn.objects.filter(c_filter, is_deleted=False).count()
    total_refunded_amount = ProductReturn.objects.filter(c_filter, is_deleted=False).aggregate(total=Sum("refund_amount"))["total"] or Decimal("0.00")

    customers = Customer.objects.filter(c_filter, is_deleted=False).order_by("name")
    products = Product.objects.filter(c_filter, is_deleted=False, is_active=True).order_by("name_tamil", "name")
    categories = get_available_categories(request)
    branches = Branch.objects.filter(b_filter).order_by("-is_default", "name")
    default_branch = Branch.get_default_branch(user=get_client_user(request))

    context = {
        "today_sales": today_sales,
        "today_bills_count": today_bills_count,
        "today_customer_paid": today_customer_paid,
        "all_time_customer_paid": all_time_customer_paid,
        "total_pending_amount": total_pending_amount,
        "today_invoices": today_invoices,
        "pending_customers": pending_customers,
        "walkin_pending": walkin_pending,
        "total_invoices_count": total_invoices_count,
        "low_stock_count": low_stock_count,
        "recent_invoices": recent_invoices,
        "recent_returns": recent_returns,
        "total_returns_count": total_returns_count,
        "total_refunded_amount": total_refunded_amount,
        "customers": customers,
        "products": products,
        "categories": categories,
        "branches": branches,
        "default_branch": default_branch,
        "today_date_str": today.strftime("%Y-%m-%d"),
    }
    return render(request, "billing/dashboard.html", context)


def parse_decimal(val, default="0.00"):
    """Safely parse decimal without crashing on empty strings or invalid format"""
    if val is None or not str(val).strip():
        return Decimal(default)
    try:
        return Decimal(str(val).strip())
    except Exception:
        return Decimal(default)


def parse_bill_datetime(date_str):
    """
    Parses a YYYY-MM-DD date string into a timezone-aware datetime combining the chosen date
    with current local time so bills sort naturally while keeping the chosen bill date.
    """
    if not date_str or not str(date_str).strip():
        return timezone.now()
    try:
        chosen_date = datetime.strptime(str(date_str).strip()[:10], "%Y-%m-%d").date()
        now_local = timezone.localtime()
        combined = datetime.combine(chosen_date, now_local.time())
        if timezone.is_naive(combined):
            return timezone.make_aware(combined, timezone.get_current_timezone())
        return combined
    except Exception:
        return timezone.now()


def get_continuous_invoice_number(request, client_user, prefix=None, is_gst_bill=True):
    """
    Generates the next continuous sequential invoice number across Web and Windows Desktop EXE.
    When running in Desktop EXE and online, queries the AIC Cloud /api/invoices/next-number/
    endpoint so Web and Desktop EXE share one continuous sequence without collisions.
    """
    min_seq = 0
    try:
        is_desktop = (os.environ.get("IS_DESKTOP_APP") == "True") or is_desktop_environment(request)
        if is_desktop:
            pos_cfg = get_desktop_pos_config()
            prof = getattr(client_user, "profile", None) if client_user else None
            is_offline_only = bool(prof and prof.access_mode == "offline_only")
            cloud_url = (pos_cfg.get("server_url") or os.getenv("CLOUD_SERVER_URL", "")).strip().rstrip("/")
            if not is_offline_only and cloud_url and pos_cfg.get("enable_cloud_sync", True):
                import requests as _req
                resp = _req.get(
                    f"{cloud_url}/api/invoices/next-number/",
                    params={
                        "client_username": client_user.username if client_user else "",
                        "is_gst_bill": "true" if is_gst_bill else "false",
                    },
                    timeout=1.5,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    min_seq = int(payload.get("max_sequence", payload.get("max_seq", 0)) or 0)
    except Exception:
        pass
    return Invoice.generate_invoice_number(prefix=prefix, user=client_user, is_gst_bill=is_gst_bill, min_seq=min_seq)


def _create_invoice_with_unique_number(request, client_user, prefix=None, is_gst_bill=True, **invoice_kwargs):
    """
    Creates an Invoice atomically while guaranteeing collision-free continuous sequential
    invoice numbering even under concurrent requests, double-clicks, or background sync.
    """
    fy_prefix = Invoice.get_financial_year_prefix(None)
    series_prefix = fy_prefix if is_gst_bill else f"NG-{fy_prefix}"
    bump_seq = 0
    last_err = None

    for _attempt in range(20):
        candidate_num = get_continuous_invoice_number(request, client_user, prefix=prefix, is_gst_bill=is_gst_bill)
        if bump_seq > 0:
            candidate_num = Invoice.generate_invoice_number(
                prefix=prefix, user=client_user, is_gst_bill=is_gst_bill, min_seq=bump_seq
            )
        try:
            with transaction.atomic():
                return Invoice.objects.create(
                    invoice_number=candidate_num,
                    is_gst_bill=is_gst_bill,
                    **invoice_kwargs,
                )
        except IntegrityError as exc:
            last_err = exc
            if "invoice_number" not in str(exc).lower() and "unique" not in str(exc).lower():
                raise
            current_max = Invoice.get_max_sequence(series_prefix)
            bump_seq = max(bump_seq + 1, current_max + 1)

    raise last_err


# ==========================================
# DEDICATED BILLING TERMINAL & QUICK BILLING
# ==========================================

@never_cache
def billing_page(request):
    """
    Dedicated Billing Page Terminal:
    - Customer selection / customer name field left blank by default
    - Branch selection before generating bills
    - Multi-product bill items with dynamic units (KG, Pack, Box, Pcs, Ltr)
    - Unlimited quantities (>500 units without restriction)
    - Row-level 'Remove Product' option
    - Permanent '+ Add Product' button
    - Payment mode (Cash or Online), paid amount, auto-balance calculation
    - 'Print & Save' creates invoice, decrements stock, records StockLog, records payment, and shows receipt.
    """
    if is_admin_user(request.user):
        messages.warning(request, "Administrator accounts are for Client Management only and cannot create bills.")
        return redirect("billing:admin_panel")

    if request.method == "POST":
        customer_id = request.POST.get("customer_id", "").strip()
        customer_name = request.POST.get("customer_name", "").strip()
        customer_phone = request.POST.get("customer_phone", "").strip()
        customer_address = request.POST.get("customer_address", "").strip()
        branch_id = request.POST.get("branch_id", "").strip()
        payment_method = request.POST.get("payment_method", "Cash")
        paid_amount_str = request.POST.get("paid_amount", "").strip()
        bill_date_str = request.POST.get("bill_date", "").strip()
        bill_created_at = parse_bill_datetime(bill_date_str)
        notes = request.POST.get("notes", "").strip()

        # GST Billing Mode: With GST (default 18% inclusive) or Without GST (Non-GST Bill)
        is_gst_str = request.POST.get("is_gst_bill", "true").strip().lower()
        is_gst_bill = is_gst_str in ("true", "1", "yes", "on")

        product_ids = request.POST.getlist("product_id[]") or request.POST.getlist("product_id")
        product_names = request.POST.getlist("product_name[]") or request.POST.getlist("product_name")
        units = request.POST.getlist("unit[]") or request.POST.getlist("unit")
        unit_prices = request.POST.getlist("unit_price[]") or request.POST.getlist("unit_price")
        quantities = request.POST.getlist("quantity[]") or request.POST.getlist("quantity")

        total_row_count = max(len(product_ids), len(product_names))
        if total_row_count == 0:
            messages.error(request, "Please add at least one product to the bill.")
            return redirect("billing:billing_page")

        c_filter = get_client_filter(request)
        client_user = get_client_user(request)

        # Branch association
        branch_obj = None
        if branch_id:
            branch_obj = Branch.objects.filter(pk=branch_id, is_active=True).first()
        if not branch_obj:
            branch_obj = Branch.get_default_branch(user=client_user)

        # Customer association (default blank if not selected or entered, falls back to 'Cash Customer')
        cust_obj = None
        if customer_id:
            cust_obj = Customer.objects.filter(c_filter, is_deleted=False, pk=customer_id).first()
            if cust_obj and not customer_name:
                customer_name = cust_obj.name
            if cust_obj and not customer_phone and cust_obj.phone:
                customer_phone = cust_obj.phone
            if cust_obj and customer_address and cust_obj.address != customer_address:
                cust_obj.address = customer_address
                cust_obj.save(update_fields=["address", "updated_at"])
        elif customer_phone:
            cust_obj = Customer.objects.filter(
                phone=customer_phone,
                client=client_user,
                is_deleted=False
            ).first()
            if not cust_obj:
                cust_obj = Customer.objects.create(
                    phone=customer_phone,
                    client=client_user,
                    name=customer_name or "Cash Customer",
                    address=customer_address
                )
            elif customer_address and cust_obj.address != customer_address:
                cust_obj.address = customer_address
                cust_obj.save(update_fields=["address", "updated_at"])
        elif customer_name and customer_name != "Cash Customer":
            cust_obj = Customer.objects.filter(c_filter, is_deleted=False, name__iexact=customer_name).first()
            if not cust_obj:
                cust_obj = Customer.objects.create(
                    name=customer_name,
                    client=client_user,
                    phone=customer_phone,
                    address=customer_address
                )
            elif customer_address and cust_obj.address != customer_address:
                cust_obj.address = customer_address
                cust_obj.save(update_fields=["address", "updated_at"])

        final_customer_name = (cust_obj.name if cust_obj else customer_name) or "Cash Customer"
        final_customer_phone = (cust_obj.phone if cust_obj else customer_phone) or ""
        final_customer_address = customer_address or (cust_obj.address if (cust_obj and cust_obj.address) else "") or ""

        # Calculate line items
        line_items = []
        subtotal = Decimal("0.00")      # Taxable Subtotal
        total_tax = Decimal("0.00")
        total_cgst = Decimal("0.00")
        total_sgst = Decimal("0.00")
        gross_total = Decimal("0.00")

        tax_percent_list = request.POST.getlist("tax_percent[]") or request.POST.getlist("tax_percent")

        for i in range(total_row_count):
            pid = str(product_ids[i]).strip() if i < len(product_ids) and product_ids[i] else ""
            item_name = str(product_names[i]).strip() if i < len(product_names) and product_names[i] else ""
            unit = units[i].strip() if i < len(units) and units[i] else "KG"
            qty = parse_decimal(quantities[i] if i < len(quantities) else "1", "1")

            if qty <= Decimal("0.00"):
                continue

            product = None
            if pid and pid != "custom" and pid.isdigit():
                product = Product.objects.filter(c_filter, is_deleted=False, pk=int(pid), is_active=True).first()

            row_tax_val = parse_decimal(tax_percent_list[i], "-1") if i < len(tax_percent_list) and tax_percent_list[i] else Decimal("-1")

            if product:
                price = parse_decimal(unit_prices[i] if i < len(unit_prices) else str(product.price), str(product.price))
                if not unit:
                    unit = product.unit
                item_title = product.display_name
                item_sku = product.sku
                hsn_code = getattr(product, "hsn_code", "") or ""
                if is_gst_bill:
                    if row_tax_val >= Decimal("0.00"):
                        tax_pct = row_tax_val
                    elif product.tax_percent > Decimal("0.00"):
                        tax_pct = product.tax_percent
                    else:
                        tax_pct = Decimal("18.00")
                else:
                    tax_pct = Decimal("0.00")
            elif item_name:
                price = parse_decimal(unit_prices[i] if i < len(unit_prices) else "0.00", "0.00")
                if is_gst_bill:
                    tax_pct = row_tax_val if row_tax_val >= Decimal("0.00") else Decimal("18.00")
                else:
                    tax_pct = Decimal("0.00")
                item_title = item_name
                item_sku = "CUSTOM"
                hsn_code = ""
            else:
                continue

            # Selling price is INCLUSIVE of GST (e.g. 18% GST split into 9% CGST + 9% SGST):
            item_gross = price * qty
            gross_total += item_gross

            if is_gst_bill and tax_pct > Decimal("0.00"):
                taxable_amt = ((item_gross * Decimal("100.00")) / (Decimal("100.00") + tax_pct)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                item_tax = item_gross - taxable_amt
                half_pct = (tax_pct / Decimal("2.0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                cgst_amt = (item_tax / Decimal("2.0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                sgst_amt = item_tax - cgst_amt
                taxable_rt = (taxable_amt / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty else price
            else:
                taxable_amt = item_gross
                item_tax = Decimal("0.00")
                half_pct = Decimal("0.00")
                cgst_amt = Decimal("0.00")
                sgst_amt = Decimal("0.00")
                taxable_rt = price
                tax_pct = Decimal("0.00")

            subtotal += taxable_amt
            total_tax += item_tax
            total_cgst += cgst_amt
            total_sgst += sgst_amt

            line_items.append({
                "product": product,
                "name": item_title,
                "sku": item_sku,
                "unit": unit,
                "unit_price": price,
                "quantity": qty,
                "tax_percent": tax_pct,
                "tax_amount": item_tax,
                "total_price": item_gross,
                "hsn_code": hsn_code,
                "taxable_rate": taxable_rt,
                "taxable_amount": taxable_amt,
                "rate_incl_tax": price,
                "cgst_rate": half_pct,
                "cgst_amount": cgst_amt,
                "sgst_rate": half_pct,
                "sgst_amount": sgst_amt,
            })

        if not line_items:
            messages.error(request, "Please add at least one valid product with quantity > 0.")
            return redirect("billing:billing_page")

        # Strict Stock Validation & Out-of-Stock Prevention
        requested_by_product = {}
        for item in line_items:
            prod = item["product"]
            if prod:
                requested_by_product[prod.id] = requested_by_product.get(prod.id, Decimal("0.00")) + item["quantity"]

        for prod_id, total_req_qty in requested_by_product.items():
            prod = Product.objects.filter(pk=prod_id).first()
            if prod:
                if prod.stock_quantity <= Decimal("0.00"):
                    messages.error(
                        request,
                        f"Out of Stock: '{prod.display_name}' is currently out of stock (0 {prod.unit} available). Cannot create bill for this item. (பொருள் கையிருப்பில் இல்லை)"
                    )
                    return redirect("billing:billing_page")
                elif total_req_qty > prod.stock_quantity:
                    messages.error(
                        request,
                        f"Insufficient Stock: '{prod.display_name}' has only {prod.stock_quantity} {prod.unit} available, but {total_req_qty} {prod.unit} was requested. Cannot exceed available stock. (கையிருப்பு போதாது)"
                    )
                    return redirect("billing:billing_page")

        discount_amount = parse_decimal(request.POST.get("discount_amount", "0"), "0.00")
        max_discount = gross_total
        if discount_amount > max_discount:
            discount_amount = max_discount

        computed_grand_total = max(Decimal("0.00"), gross_total - discount_amount)
        manual_grand_total_str = request.POST.get("grand_total", "").strip()
        if manual_grand_total_str != "":
            grand_total = max(Decimal("0.00"), parse_decimal(manual_grand_total_str, str(computed_grand_total)))
        else:
            grand_total = computed_grand_total

        if computed_grand_total > Decimal("0.00") and grand_total != computed_grand_total:
            ratio = grand_total / computed_grand_total
            subtotal = (subtotal * ratio).quantize(Decimal("0.01"))
            total_tax = (total_tax * ratio).quantize(Decimal("0.01"))
            total_cgst = (total_tax / Decimal("2.0")).quantize(Decimal("0.01"))
            total_sgst = total_tax - total_cgst

        if payment_method == "Credit":
            paid_amount = parse_decimal(paid_amount_str, "0.00") if paid_amount_str.strip() else Decimal("0.00")
        else:
            paid_amount = parse_decimal(paid_amount_str, str(grand_total))

        # Create Invoice atomically with collision-free continuous sequential number (Web + EXE synced)
        prefix = "POS" if is_desktop_environment(request) else "WEB"
        invoice = _create_invoice_with_unique_number(
            request,
            client_user,
            prefix=prefix,
            is_gst_bill=is_gst_bill,
            invoice_uuid=uuid.uuid4(),
            client=client_user,
            branch=branch_obj,
            branch_name=branch_obj.name if branch_obj else "Main Shop Branch",
            customer=cust_obj,
            customer_name=final_customer_name,
            customer_phone=final_customer_phone,
            customer_address=final_customer_address,
            subtotal=subtotal,
            taxable_subtotal=subtotal if is_gst_bill else grand_total,
            tax_amount=total_tax if is_gst_bill else Decimal("0.00"),
            cgst_total=total_cgst if is_gst_bill else Decimal("0.00"),
            sgst_total=total_sgst if is_gst_bill else Decimal("0.00"),
            discount_amount=discount_amount,
            grand_total=grand_total,
            paid_amount=paid_amount,
            payment_method=payment_method,
            source="windows_app" if is_desktop_environment(request) else "web_mobile",
            notes=notes,
            created_at=bill_created_at,
        )
        inv_number = invoice.invoice_number

        # Create Invoice Items and update stock + StockLog
        user_name = request.user.username if request.user.is_authenticated else "Billing Operator"
        for item in line_items:
            InvoiceItem.objects.create(
                invoice=invoice,
                product=item["product"],
                product_name=item["name"],
                product_sku=item["sku"],
                unit=item["unit"],
                unit_price=item["unit_price"],
                quantity=item["quantity"],
                tax_percent=item["tax_percent"],
                tax_amount=item["tax_amount"],
                discount_percent=Decimal("0.00"),
                total_price=item["total_price"],
                hsn_code=item["hsn_code"],
                taxable_rate=item["taxable_rate"],
                taxable_amount=item["taxable_amount"],
                rate_incl_tax=item["rate_incl_tax"],
                cgst_rate=item["cgst_rate"],
                cgst_amount=item["cgst_amount"],
                sgst_rate=item["sgst_rate"],
                sgst_amount=item["sgst_amount"],
            )

            # Decrement stock if standard catalog product
            prod = item["product"]
            if prod:
                old_stock = prod.stock_quantity
                new_stock = max(Decimal("0.00"), old_stock - item["quantity"])
                prod.stock_quantity = new_stock
                prod.save(update_fields=["stock_quantity", "updated_at"])

                # Create StockLog entry for audit ledger
                try:
                    StockLog.objects.create(
                        product=prod,
                        change_type="BILLING_SALE",
                        quantity_change=-item["quantity"],
                        previous_quantity=old_stock,
                        new_quantity=new_stock,
                        invoice=invoice,
                        notes=f"Express billing sale #{inv_number} ({item['quantity']} {item['unit']})",
                        created_by=user_name,
                    )
                except Exception:
                    pass

        # Create initial payment record if paid > 0
        if paid_amount > Decimal("0.00"):
            PaymentRecord.objects.create(
                invoice=invoice,
                amount=paid_amount,
                payment_method=payment_method,
                notes=f"Initial payment on billing via {payment_method}"
            )

        # Log invoice creation to cloud database
        log_activity(
            request,
            "INVOICE_CREATE",
            f"Created bill #{inv_number} at branch '{invoice.branch_name}' for customer '{invoice.customer_name}'. Grand Total: ₹{grand_total}, Paid: ₹{paid_amount}, Balance Due: ₹{invoice.balance_amount}"
        )

        trigger_desktop_sync_safe()

        messages.success(request, f"Invoice {inv_number} created successfully! Grand Total: ₹{grand_total}")
        print_status = request.POST.get("print_status", "").strip().upper()
        redirect_url = f"/invoices/{invoice.id}/?autoprint=1"
        if print_status in ("PAID", "UNPAID"):
            redirect_url += f"&print_status={print_status}"
        return redirect(redirect_url)

    # GET request
    c_filter = get_client_filter(request)
    b_filter = get_branch_filter(request)
    products = Product.objects.filter(c_filter, is_active=True, is_deleted=False).order_by("name_tamil", "name")
    categories = get_available_categories(request)
    customers = Customer.objects.filter(c_filter, is_deleted=False).order_by("name")
    branches = Branch.objects.filter(b_filter).order_by("-is_default", "name")
    default_branch = Branch.get_default_branch(user=get_client_user(request))
    return render(request, "billing/billing_screen.html", {
        "products": products,
        "categories": categories,
        "customers": customers,
        "branches": branches,
        "default_branch": default_branch,
        "today_date_str": timezone.localdate().strftime("%Y-%m-%d"),
    })


def quick_bill_create(request):
    """
    Quick Bill feature:
    Select product, choose branch, choose unit (KG, Pack, Box, Pcs, Ltr), enter quantity,
    specify paid amount / mode (Cash or Online), customer name blank by default, and Print & Save!
    """
    if is_admin_user(request.user):
        messages.warning(request, "Administrator accounts are for Client Management only and cannot create bills.")
        return redirect("billing:admin_panel")

    if request.method == "POST":
        customer_id = request.POST.get("customer_id", "").strip()
        customer_name = request.POST.get("customer_name", "").strip()
        customer_phone = request.POST.get("customer_phone", "").strip()
        branch_id = request.POST.get("branch_id", "").strip()

        product_id = request.POST.get("product_id")
        unit_type = request.POST.get("unit_type", "KG")
        quantity_str = request.POST.get("quantity", "1")
        payment_method = request.POST.get("payment_method", "Cash")
        paid_amount_str = request.POST.get("paid_amount", "")
        bill_date_str = request.POST.get("bill_date", "").strip()
        bill_created_at = parse_bill_datetime(bill_date_str)

        c_filter = get_client_filter(request)
        client_user = get_client_user(request)

        try:
            qty = parse_decimal(quantity_str, "1")
            if qty <= 0:
                messages.error(request, "Quantity must be greater than zero.")
                return redirect("billing:dashboard")

            product = get_object_or_404(Product.objects.filter(c_filter, is_active=True, is_deleted=False), pk=product_id)
            if product.stock_quantity <= Decimal("0.00"):
                messages.error(
                    request,
                    f"Out of Stock: '{product.display_name}' is currently out of stock (0 {product.unit} available). Cannot create bill for this item. (பொருள் கையிருப்பில் இல்லை)"
                )
                return redirect("billing:dashboard")
            elif qty > product.stock_quantity:
                messages.error(
                    request,
                    f"Insufficient Stock: '{product.display_name}' has only {product.stock_quantity} {product.unit} available, but {qty} {product.unit} was requested. Cannot exceed available stock. (கையிருப்பு போதாது)"
                )
                return redirect("billing:dashboard")

            unit_price = product.price
            item_gross = unit_price * qty
            is_gst_str = request.POST.get("is_gst_bill", "true").strip().lower()
            is_gst_bill = is_gst_str in ("true", "1", "yes", "on")

            item_tax_pct = product.tax_percent or Decimal("18.00") if is_gst_bill else Decimal("0.00")
            if is_gst_bill and item_tax_pct > Decimal("0.00"):
                taxable_amt = ((item_gross * Decimal("100.00")) / (Decimal("100.00") + item_tax_pct)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                tax_amount = item_gross - taxable_amt
                half_pct = (item_tax_pct / Decimal("2.0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                cgst_amt = (tax_amount / Decimal("2.0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                sgst_amt = tax_amount - cgst_amt
                taxable_rt = (taxable_amt / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty else unit_price
            else:
                taxable_amt = item_gross
                tax_amount = Decimal("0.00")
                half_pct = Decimal("0.00")
                cgst_amt = Decimal("0.00")
                sgst_amt = Decimal("0.00")
                taxable_rt = unit_price

            discount_amount = parse_decimal(request.POST.get("discount_amount", "0"), "0.00")
            max_discount = item_gross
            if discount_amount > max_discount:
                discount_amount = max_discount

            grand_total = max(Decimal("0.00"), item_gross - discount_amount)

            # Parse paid amount
            if payment_method == "Credit":
                paid_amount = parse_decimal(paid_amount_str, "0.00") if paid_amount_str.strip() else Decimal("0.00")
            elif paid_amount_str.strip():
                paid_amount = parse_decimal(paid_amount_str, str(grand_total))
            else:
                paid_amount = grand_total  # Defaults to full payment if not specified

            # Branch association
            branch_obj = None
            if branch_id:
                branch_obj = Branch.objects.filter(pk=branch_id, is_active=True).first()
            if not branch_obj:
                branch_obj = Branch.get_default_branch(user=client_user)

            # Customer association
            cust_obj = None
            if customer_id:
                cust_obj = Customer.objects.filter(c_filter, is_deleted=False, pk=customer_id).first()
                if cust_obj and not customer_name:
                    customer_name = cust_obj.name
                if cust_obj and not customer_phone and cust_obj.phone:
                    customer_phone = cust_obj.phone
            elif customer_phone:
                cust_obj = Customer.objects.filter(
                    phone=customer_phone,
                    client=client_user,
                    is_deleted=False
                ).first()
                if not cust_obj:
                    cust_obj = Customer.objects.create(
                        phone=customer_phone,
                        client=client_user,
                        name=customer_name or "Cash Customer"
                    )
            elif customer_name and customer_name != "Cash Customer":
                cust_obj = Customer.objects.filter(c_filter, is_deleted=False, name__iexact=customer_name).first()
                if not cust_obj:
                    cust_obj = Customer.objects.create(
                        name=customer_name,
                        client=client_user,
                        phone=customer_phone
                    )

            final_customer_name = cust_obj.name if cust_obj else (customer_name or "Cash Customer")
            final_customer_phone = cust_obj.phone if cust_obj else customer_phone

            # Create Invoice atomically with collision-free continuous sequential number (Web + EXE synced)
            prefix = "POS" if is_desktop_environment(request) else "WEB"
            invoice = _create_invoice_with_unique_number(
                request,
                client_user,
                prefix=prefix,
                is_gst_bill=is_gst_bill,
                invoice_uuid=uuid.uuid4(),
                client=client_user,
                branch=branch_obj,
                branch_name=branch_obj.name if branch_obj else "Main Shop Branch",
                customer=cust_obj,
                customer_name=final_customer_name,
                customer_phone=final_customer_phone,
                subtotal=taxable_amt,
                taxable_subtotal=taxable_amt if is_gst_bill else grand_total,
                tax_amount=tax_amount if is_gst_bill else Decimal("0.00"),
                cgst_total=cgst_amt if is_gst_bill else Decimal("0.00"),
                sgst_total=sgst_amt if is_gst_bill else Decimal("0.00"),
                discount_amount=discount_amount,
                grand_total=grand_total,
                paid_amount=paid_amount,
                payment_method=payment_method,
                source="windows_app" if is_desktop_environment(request) else "web_mobile",
                notes=f"Express Bill ({unit_type})",
                created_at=bill_created_at,
            )
            inv_number = invoice.invoice_number

            # Create line item
            item_name = product.display_name
            InvoiceItem.objects.create(
                invoice=invoice,
                product=product,
                product_name=item_name,
                product_sku=product.sku,
                unit=unit_type,
                unit_price=unit_price,
                quantity=qty,
                tax_percent=item_tax_pct,
                tax_amount=tax_amount,
                discount_percent=Decimal("0.00"),
                total_price=item_gross,
                hsn_code=getattr(product, "hsn_code", "") or "",
                taxable_rate=taxable_rt,
                taxable_amount=taxable_amt,
                rate_incl_tax=unit_price,
                cgst_rate=half_pct,
                cgst_amount=cgst_amt,
                sgst_rate=half_pct,
                sgst_amount=sgst_amt,
            )

            # Decrement stock & record StockLog
            user_name = request.user.username if request.user.is_authenticated else "Billing Operator"
            old_stock = product.stock_quantity
            new_stock = max(Decimal("0.00"), old_stock - qty)
            product.stock_quantity = new_stock
            product.save(update_fields=["stock_quantity", "updated_at"])

            StockLog.objects.create(
                product=product,
                change_type="BILLING_SALE",
                quantity_change=-qty,
                previous_quantity=old_stock,
                new_quantity=new_stock,
                invoice=invoice,
                notes=f"Quick bill #{inv_number} ({qty} {unit_type})",
                created_by=user_name,
            )

            # Create initial payment record if paid > 0
            if paid_amount > Decimal("0.00"):
                PaymentRecord.objects.create(
                    invoice=invoice,
                    amount=paid_amount,
                    payment_method=payment_method,
                    notes=f"Initial payment on billing via {payment_method}"
                )

            # Log to cloud database
            log_activity(
                request,
                "QUICK_BILL",
                f"Quick bill #{inv_number} created at branch '{invoice.branch_name}' for '{invoice.customer_name}'. Grand Total: ₹{grand_total}, Paid: ₹{paid_amount}, Balance Due: ₹{invoice.balance_amount}"
            )

            trigger_desktop_sync_safe()

            messages.success(request, f"Invoice {inv_number} created successfully! Grand Total: ₹{grand_total}")
            print_status = request.POST.get("print_status", "").strip().upper()
            redirect_url = f"/invoices/{invoice.id}/?autoprint=1"
            if print_status in ("PAID", "UNPAID"):
                redirect_url += f"&print_status={print_status}"
            return redirect(redirect_url)

        except Exception as e:
            messages.error(request, f"Error generating bill: {str(e)}")
            return redirect("billing:dashboard")

    return redirect("billing:dashboard")


# ==========================================
# INVOICES (View, Download PDF, Update Balance)
# ==========================================

def invoice_list(request):
    """
    Invoices page:
    - View receipts, download PDF, update payment (Cash / Online)
    - Filter by customer, view customer aggregate stats (Total Billed, Total Paid, Pending Balance)
    - Apply / Update discounts & offers with automatic recalculation of grand total and balance due
    """
    c_filter = get_client_filter(request)
    invoices = Invoice.objects.filter(c_filter, is_deleted=False).select_related("customer", "branch").prefetch_related("items", "payments").order_by("-created_at")
    search = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()
    payment_method = request.GET.get("method", "").strip()
    customer_id = request.GET.get("customer", "").strip()

    selected_customer = None
    customer_stats = None

    if customer_id:
        try:
            selected_customer = Customer.objects.filter(c_filter, is_deleted=False, pk=customer_id).first()
            if selected_customer:
                cust_query = Q(customer=selected_customer)
                if selected_customer.phone:
                    cust_query |= Q(customer_phone=selected_customer.phone)
                invoices = invoices.filter(cust_query)

                all_cust_invs = Invoice.objects.filter(c_filter, is_deleted=False).filter(cust_query)
                agg = all_cust_invs.aggregate(
                    total_billed=Sum("grand_total"),
                    total_paid=Sum("paid_amount"),
                    total_pending=Sum("balance_amount"),
                    invoice_count=Count("id")
                )
                customer_stats = {
                    "count": agg["invoice_count"] or 0,
                    "total_billed": agg["total_billed"] or Decimal("0.00"),
                    "total_paid": agg["total_paid"] or Decimal("0.00"),
                    "total_pending": agg["total_pending"] or Decimal("0.00"),
                }
        except Exception:
            pass

    if search:
        invoices = invoices.filter(
            Q(invoice_number__icontains=search)
            | Q(customer_name__icontains=search)
            | Q(customer_phone__icontains=search)
        )
    if status_filter:
        if status_filter == "Empty":
            invoices = invoices.filter(is_empty=True)
        else:
            invoices = invoices.filter(payment_status=status_filter, is_empty=False)
    if payment_method:
        invoices = invoices.filter(payment_method=payment_method)

    empty_bills_count = Invoice.objects.filter(c_filter, is_deleted=False, is_empty=True).count()
    customers = Customer.objects.filter(c_filter, is_deleted=False).order_by("name")

    context = {
        "invoices": invoices[:100],
        "empty_bills_count": empty_bills_count,
        "customers": customers,
        "selected_customer": selected_customer,
        "customer_stats": customer_stats,
        "search": search,
        "status_filter": status_filter,
        "payment_method": payment_method,
    }
    return render(request, "billing/invoices.html", context)


def invoice_detail(request, invoice_id):
    c_filter = get_client_filter(request)
    invoice = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=False).prefetch_related("items", "payments"), pk=invoice_id)
    company = CompanySettings.get_settings()
    profile = getattr(request.user, "profile", None) if request.user.is_authenticated else None
    if not profile and invoice.client and hasattr(invoice.client, "profile"):
        profile = invoice.client.profile

    paper_size = profile.print_paper_size if profile else "80mm"
    paper_width_mm = profile.effective_paper_width_mm if profile else Decimal("80.0")
    paper_height_mode = profile.print_paper_height_mode if profile else "auto"
    paper_height_mm = profile.effective_paper_height_mm if profile else None
    auto_expand = profile.print_auto_expand_height if profile else True
    font_scaling = profile.print_font_scaling if profile else "auto"
    dimensions_display = profile.paper_dimensions_display if profile else "80mm × Auto-Fit"
    print_status = request.GET.get("print_status") or request.GET.get("status")
    if print_status:
        print_status = print_status.strip().upper()
        if print_status not in ("PAID", "UNPAID"):
            print_status = None

    # Calculate GST Breakdown & Table items matching reference layout
    items_data = []
    gst_groups = {}
    total_qty = Decimal("0.00")
    total_taxable_value = Decimal("0.00")
    total_cgst_amount = Decimal("0.00")
    total_sgst_amount = Decimal("0.00")

    for idx, item in enumerate(invoice.items.all(), 1):
        qty = item.quantity if item.quantity is not None else Decimal("1.00")
        total_qty += qty
        tax_pct = item.tax_percent if item.tax_percent is not None else Decimal("0.00")
        hsn = item.hsn_code or (item.product.hsn_code if item.product and getattr(item.product, "hsn_code", None) else "") or "N/A"

        # Determine taxable amount & taxes
        if item.taxable_amount and item.taxable_amount > Decimal("0.00"):
            taxable_amt = item.taxable_amount
            taxable_rt = item.taxable_rate or (taxable_amt / qty if qty else item.unit_price)
            rate_incl = item.rate_incl_tax or (item.total_price / qty if qty else item.unit_price)
            cgst_amt = item.cgst_amount
            sgst_amt = item.sgst_amount
            cgst_rt = item.cgst_rate
            sgst_rt = item.sgst_rate
        else:
            if tax_pct > Decimal("0.00"):
                if invoice.tax_amount > Decimal("0.00") and invoice.subtotal < invoice.grand_total:
                    # tax exclusive unit price
                    taxable_amt = item.unit_price * qty
                    taxable_rt = item.unit_price
                    rate_incl = taxable_rt + (taxable_rt * tax_pct / Decimal("100.00"))
                    tot_tax = (taxable_amt * tax_pct) / Decimal("100.00")
                    half_tax = tot_tax / Decimal("2.0")
                    half_pct = tax_pct / Decimal("2.0")
                    cgst_amt = half_tax
                    sgst_amt = half_tax
                    cgst_rt = half_pct
                    sgst_rt = half_pct
                else:
                    # tax inclusive
                    taxable_amt = (item.total_price * Decimal("100.00")) / (Decimal("100.00") + tax_pct)
                    taxable_rt = taxable_amt / qty if qty else taxable_amt
                    rate_incl = item.unit_price
                    tot_tax = item.total_price - taxable_amt
                    half_tax = tot_tax / Decimal("2.0")
                    half_pct = tax_pct / Decimal("2.0")
                    cgst_amt = half_tax
                    sgst_amt = half_tax
                    cgst_rt = half_pct
                    sgst_rt = half_pct
            else:
                taxable_amt = item.total_price
                taxable_rt = item.unit_price
                rate_incl = item.unit_price
                cgst_amt = Decimal("0.00")
                sgst_amt = Decimal("0.00")
                cgst_rt = Decimal("0.00")
                sgst_rt = Decimal("0.00")

        total_taxable_value += taxable_amt
        total_cgst_amount += cgst_amt
        total_sgst_amount += sgst_amt

        items_data.append({
            "sl_no": idx,
            "product_name": item.product_name,
            "item_notes": getattr(item, "item_notes", "") or item.product_sku or "",
            "hsn_code": hsn,
            "quantity": qty,
            "unit": item.unit,
            "rate_incl_tax": rate_incl,
            "taxable_rate": taxable_rt,
            "taxable_amount": taxable_amt,
            "total_price": item.total_price,
            "tax_percent": tax_pct,
            "cgst_rate": cgst_rt,
            "cgst_amount": cgst_amt,
            "sgst_rate": sgst_rt,
            "sgst_amount": sgst_amt,
        })

        if hsn not in gst_groups:
            gst_groups[hsn] = {
                "hsn_code": hsn,
                "taxable_value": Decimal("0.00"),
                "cgst_rate": cgst_rt,
                "cgst_amount": Decimal("0.00"),
                "sgst_rate": sgst_rt,
                "sgst_amount": Decimal("0.00"),
                "total_tax": Decimal("0.00"),
            }
        gst_groups[hsn]["taxable_value"] += taxable_amt
        gst_groups[hsn]["cgst_amount"] += cgst_amt
        gst_groups[hsn]["sgst_amount"] += sgst_amt
        gst_groups[hsn]["total_tax"] += (cgst_amt + sgst_amt)

    total_tax_amount = total_cgst_amount + total_sgst_amount
    calculated_total = total_taxable_value + total_tax_amount
    round_off = invoice.grand_total - calculated_total

    tax_in_words = amount_to_words_inr(total_tax_amount, currency_name="INR")
    amount_in_words = amount_to_words_inr(invoice.grand_total, currency_name="INR")

    return render(request, "billing/invoice_detail.html", {
        "invoice": invoice,
        "company": company,
        "profile": profile,
        "print_status_override": print_status,
        "items_data": items_data,
        "gst_groups": list(gst_groups.values()),
        "total_qty": total_qty,
        "total_taxable_value": total_taxable_value,
        "total_cgst_amount": total_cgst_amount,
        "total_sgst_amount": total_sgst_amount,
        "total_tax_amount": total_tax_amount,
        "round_off": round_off,
        "tax_in_words": tax_in_words,
        "amount_in_words": amount_in_words,
        "total_in_words": amount_in_words,
        "print_paper_size": paper_size,
        "print_paper_width_mm": paper_width_mm,
        "print_paper_height_mode": paper_height_mode,
        "print_paper_height_mm": paper_height_mm,
        "print_auto_expand_height": auto_expand,
        "print_font_scaling": font_scaling,
        "print_dimensions_display": dimensions_display,
    })


def invoice_delete(request, invoice_id):
    """
    Converts a deleted invoice into an Empty Bill while retaining its exact invoice_number
    so the continuous invoice sequence never has gaps and the client can edit/refill it anytime.
    Restores all item quantities back to inventory stock.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")
    if request.method == "POST":
        c_filter = get_client_filter(request)
        invoice = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=False).prefetch_related("items"), pk=invoice_id)
        inv_number = invoice.invoice_number
        inv_uuid = str(invoice.invoice_uuid)
        user_name = request.user.username if request.user.is_authenticated else "Staff"

        # Restore inventory stock for all items in the bill
        for item in invoice.items.all():
            if item.product:
                p = item.product
                old_qty = p.stock_quantity
                new_qty = old_qty + item.quantity
                p.stock_quantity = new_qty
                p.save(update_fields=["stock_quantity", "updated_at"])
                StockLog.objects.create(
                    product=p,
                    change_type="BILLING_RESTORE",
                    quantity_change=item.quantity,
                    previous_quantity=old_qty,
                    new_quantity=new_qty,
                    invoice=invoice,
                    notes=f"Restored stock from emptied bill #{inv_number}",
                    created_by=user_name,
                )

        # Clear line items & payments, retain invoice_number & convert to Empty Bill
        invoice.items.all().delete()
        invoice.payments.all().delete()

        invoice.customer = None
        invoice.customer_name = "Empty Bill (Available)"
        invoice.customer_phone = ""
        invoice.customer_address = ""
        invoice.customer_gstin = ""
        invoice.subtotal = Decimal("0.00")
        invoice.tax_amount = Decimal("0.00")
        invoice.discount_amount = Decimal("0.00")
        invoice.grand_total = Decimal("0.00")
        invoice.paid_amount = Decimal("0.00")
        invoice.balance_amount = Decimal("0.00")
        invoice.taxable_subtotal = Decimal("0.00")
        invoice.cgst_total = Decimal("0.00")
        invoice.sgst_total = Decimal("0.00")
        invoice.igst_total = Decimal("0.00")
        invoice.round_off = Decimal("0.00")
        invoice.payment_method = "Cash"
        invoice.payment_status = "Pending"
        invoice.notes = "Empty Bill - Ready to Edit"
        invoice.is_empty = True
        invoice.is_deleted = False
        invoice.deleted_at = None
        invoice.save()

        log_activity(
            request,
            "EMPTY_BILL_CONVERT",
            f"User '{request.user.username}' emptied invoice #{inv_number} (UUID: {inv_uuid}). Invoice number retained for reuse; stock restored."
        )
        trigger_desktop_sync_safe()
        messages.success(
            request,
            f"Invoice #{inv_number} converted to Empty Bill! Stock restored and invoice number retained — click Edit anytime to reuse this bill."
        )
    return redirect("billing:invoice_list")


def invoice_edit(request, invoice_id):
    """
    Alter / Edit previous customer order & invoice (or fill an Empty Bill):
    - Modify bill date, GST mode, and customer details
    - Add, edit, or remove line items (catalog or custom products)
    - Change quantities (>500 supported), units, and prices
    - Restores previous stock and applies updated stock quantities
    - Automatically recalculates subtotal, inclusive CGST/SGST, grand total, and balance due
    """
    c_filter = get_client_filter(request)
    invoice = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=False).prefetch_related("items"), pk=invoice_id)
    products = Product.objects.filter(c_filter, is_active=True, is_deleted=False).order_by("name_tamil", "name")
    customers = Customer.objects.filter(c_filter, is_deleted=False).order_by("name")

    if request.method == "POST":
        was_empty = bool(invoice.is_empty)
        customer_id = request.POST.get("customer_id")
        customer_name = request.POST.get("customer_name", "").strip() or "Cash Customer"
        if customer_name == "Empty Bill (Available)":
            customer_name = "Cash Customer"
        customer_phone = request.POST.get("customer_phone", "").strip()
        customer_address = request.POST.get("customer_address", "").strip()
        bill_date_str = request.POST.get("bill_date", "").strip()
        payment_method = request.POST.get("payment_method", invoice.payment_method)
        notes = request.POST.get("notes", "").strip()
        if notes == "Empty Bill - Ready to Edit":
            notes = ""

        product_ids = request.POST.getlist("product_id[]")
        product_names = request.POST.getlist("product_name[]")
        units = request.POST.getlist("unit[]")
        unit_prices = request.POST.getlist("unit_price[]")
        quantities = request.POST.getlist("quantity[]")

        row_count = max(len(product_ids), len(product_names))
        has_valid_row = False
        for i in range(row_count):
            pid = str(product_ids[i]).strip() if i < len(product_ids) and product_ids[i] else ""
            cname = str(product_names[i]).strip() if i < len(product_names) and product_names[i] else ""
            q_val = parse_decimal(quantities[i] if i < len(quantities) else "1", "1")
            if q_val > Decimal("0.00") and ((pid and pid != "custom" and pid.isdigit()) or cname):
                has_valid_row = True
                break

        if not has_valid_row:
            messages.error(request, "Please select at least one valid product with quantity > 0.")
            return redirect("billing:invoice_edit", invoice_id=invoice.id)

        old_qty_by_prod = {}
        for old_item in invoice.items.all():
            if old_item.product_id:
                old_qty_by_prod[old_item.product_id] = old_qty_by_prod.get(old_item.product_id, Decimal("0.00")) + old_item.quantity

        edit_requested_by_prod = {}
        for i in range(len(product_ids)):
            pid = str(product_ids[i]).strip()
            if pid and pid.isdigit():
                q_val = parse_decimal(quantities[i] if i < len(quantities) else "1", "1")
                if q_val > Decimal("0.00"):
                    p_int = int(pid)
                    edit_requested_by_prod[p_int] = edit_requested_by_prod.get(p_int, Decimal("0.00")) + q_val

        for p_id, total_req in edit_requested_by_prod.items():
            check_p = Product.objects.filter(pk=p_id).first()
            if check_p:
                avail_after_restore = check_p.stock_quantity + old_qty_by_prod.get(p_id, Decimal("0.00"))
                if avail_after_restore <= Decimal("0.00"):
                    messages.error(
                        request,
                        f"Out of Stock: '{check_p.display_name}' has 0 {check_p.unit} available. Cannot update bill. (பொருள் கையிருப்பில் இல்லை)"
                    )
                    return redirect("billing:invoice_edit", invoice_id=invoice.id)
                elif total_req > avail_after_restore:
                    messages.error(
                        request,
                        f"Insufficient Stock: '{check_p.display_name}' has only {avail_after_restore} {check_p.unit} available, but {total_req} {check_p.unit} requested. (கையிருப்பு போதாது)"
                    )
                    return redirect("billing:invoice_edit", invoice_id=invoice.id)

        # 1. Restore previous stock for existing items
        user_name = request.user.username if request.user.is_authenticated else "Staff"
        for old_item in invoice.items.all():
            if old_item.product:
                p = old_item.product
                p_old_stock = p.stock_quantity
                p_new_stock = p_old_stock + old_item.quantity
                p.stock_quantity = p_new_stock
                p.save(update_fields=["stock_quantity", "updated_at"])

                StockLog.objects.create(
                    product=p,
                    change_type="BILLING_RESTORE",
                    quantity_change=old_item.quantity,
                    previous_quantity=p_old_stock,
                    new_quantity=p_new_stock,
                    invoice=invoice,
                    notes=f"Restored stock from edited invoice #{invoice.invoice_number}",
                    created_by=user_name,
                )

        # 2. Delete existing items to replace with updated items
        invoice.items.all().delete()

        # 3. Associate Customer
        cust_obj = None
        if customer_id:
            cust_obj = Customer.objects.filter(c_filter, is_deleted=False, pk=customer_id).first()
        elif customer_phone:
            client_user = invoice.client or (request.user if request.user.is_authenticated else None)
            cust_obj = Customer.objects.filter(
                phone=customer_phone,
                client=client_user,
                is_deleted=False
            ).first()
            if not cust_obj:
                cust_obj = Customer.objects.create(
                    phone=customer_phone,
                    client=client_user,
                    name=customer_name
                )

        invoice.customer = cust_obj
        invoice.customer_name = cust_obj.name if cust_obj else customer_name
        invoice.customer_phone = cust_obj.phone if cust_obj else customer_phone
        invoice.customer_address = customer_address or (cust_obj.address if (cust_obj and cust_obj.address) else "") or ""
        if bill_date_str:
            invoice.created_at = parse_bill_datetime(bill_date_str)
        invoice.payment_method = payment_method
        invoice.notes = notes

        # 4. Process updated line items
        is_gst_val = request.POST.get("is_gst_bill")
        if is_gst_val is not None:
            is_gst_bill = is_gst_val.strip().lower() in ("true", "1", "yes", "on")
        else:
            is_gst_bill = getattr(invoice, "is_gst_bill", True)
        invoice.is_gst_bill = is_gst_bill

        subtotal = Decimal("0.00")
        total_tax = Decimal("0.00")
        total_cgst = Decimal("0.00")
        total_sgst = Decimal("0.00")
        gross_total = Decimal("0.00")

        for i in range(row_count):
            pid = str(product_ids[i]).strip() if i < len(product_ids) and product_ids[i] else ""
            custom_name = str(product_names[i]).strip() if i < len(product_names) and product_names[i] else ""
            qty = parse_decimal(quantities[i] if i < len(quantities) else "1", "1")
            if qty <= 0:
                continue

            prod = Product.objects.filter(pk=int(pid)).first() if (pid and pid != "custom" and pid.isdigit()) else None
            if prod:
                unit = units[i] if i < len(units) and units[i] else prod.unit
                unit_price = parse_decimal(unit_prices[i] if i < len(unit_prices) else str(prod.price), str(prod.price))
                prod_tax_pct = (prod.tax_percent or Decimal("18.00")) if is_gst_bill else Decimal("0.00")
                item_title = prod.display_name
                item_sku = prod.sku
                hsn_code = getattr(prod, "hsn_code", "") or ""
            elif custom_name:
                unit = units[i] if i < len(units) and units[i] else "Pcs"
                unit_price = parse_decimal(unit_prices[i] if i < len(unit_prices) else "0.00", "0.00")
                prod_tax_pct = Decimal("18.00") if is_gst_bill else Decimal("0.00")
                item_title = custom_name
                item_sku = "CUSTOM"
                hsn_code = ""
            else:
                continue

            line_gross = unit_price * qty
            gross_total += line_gross

            if is_gst_bill and prod_tax_pct > Decimal("0.00"):
                taxable_amt = ((line_gross * Decimal("100.00")) / (Decimal("100.00") + prod_tax_pct)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                line_tax = line_gross - taxable_amt
                half_pct = (prod_tax_pct / Decimal("2.0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                cgst_amt = (line_tax / Decimal("2.0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                sgst_amt = line_tax - cgst_amt
                taxable_rt = (taxable_amt / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty else unit_price
            else:
                taxable_amt = line_gross
                line_tax = Decimal("0.00")
                half_pct = Decimal("0.00")
                cgst_amt = Decimal("0.00")
                sgst_amt = Decimal("0.00")
                taxable_rt = unit_price
                prod_tax_pct = Decimal("0.00")

            subtotal += taxable_amt
            total_tax += line_tax
            total_cgst += cgst_amt
            total_sgst += sgst_amt

            InvoiceItem.objects.create(
                invoice=invoice,
                product=prod,
                product_name=item_title,
                product_sku=item_sku,
                unit=unit,
                unit_price=unit_price,
                quantity=qty,
                tax_percent=prod_tax_pct,
                tax_amount=line_tax,
                discount_percent=Decimal("0.00"),
                total_price=line_gross,
                hsn_code=hsn_code,
                taxable_rate=taxable_rt,
                taxable_amount=taxable_amt,
                rate_incl_tax=unit_price,
                cgst_rate=half_pct,
                cgst_amount=cgst_amt,
                sgst_rate=half_pct,
                sgst_amount=sgst_amt,
            )

            if prod:
                p_old = prod.stock_quantity
                p_new = max(Decimal("0.00"), p_old - qty)
                prod.stock_quantity = p_new
                prod.save(update_fields=["stock_quantity", "updated_at"])

                StockLog.objects.create(
                    product=prod,
                    change_type="BILLING_SALE",
                    quantity_change=-qty,
                    previous_quantity=p_old,
                    new_quantity=p_new,
                    invoice=invoice,
                    notes=f"Updated item in bill #{invoice.invoice_number}",
                    created_by=user_name,
                )

        # 5. Update invoice financial figures
        old_total = invoice.grand_total
        max_discount = gross_total
        if invoice.discount_amount > max_discount:
            invoice.discount_amount = max_discount

        computed_grand = max(Decimal("0.00"), gross_total - invoice.discount_amount)
        manual_grand = request.POST.get("grand_total", "").strip()
        if manual_grand != "":
            invoice.grand_total = max(Decimal("0.00"), parse_decimal(manual_grand, str(computed_grand)))
        else:
            invoice.grand_total = computed_grand

        if computed_grand > Decimal("0.00") and invoice.grand_total != computed_grand:
            ratio = invoice.grand_total / computed_grand
            subtotal = (subtotal * ratio).quantize(Decimal("0.01"))
            total_tax = (total_tax * ratio).quantize(Decimal("0.01"))
            total_cgst = (total_tax / Decimal("2.0")).quantize(Decimal("0.01"))
            total_sgst = total_tax - total_cgst

        invoice.subtotal = subtotal
        invoice.taxable_subtotal = subtotal if is_gst_bill else invoice.grand_total
        invoice.tax_amount = total_tax if is_gst_bill else Decimal("0.00")
        invoice.cgst_total = total_cgst if is_gst_bill else Decimal("0.00")
        invoice.sgst_total = total_sgst if is_gst_bill else Decimal("0.00")

        manual_paid = request.POST.get("paid_amount", "").strip()
        if manual_paid != "":
            invoice.paid_amount = max(Decimal("0.00"), parse_decimal(manual_paid, str(invoice.paid_amount)))

        invoice.is_empty = False
        invoice.notes = (invoice.notes or "").replace("[CLOUD_SYNCED]", "").strip()
        invoice.save()

        return_msg = ""
        if old_total > invoice.grand_total and not was_empty:
            return_diff = old_total - invoice.grand_total
            return_msg = f" (Returned goods value: ₹{return_diff:.2f} safely returned to stock)"

        log_activity(
            request,
            "EMPTY_BILL_FILL" if was_empty else "INVOICE_EDIT",
            f"{'Filled empty bill' if was_empty else 'Altered/edited bill'} #{invoice.invoice_number} for customer '{invoice.customer_name}'. Grand Total: ₹{old_total} -> ₹{invoice.grand_total}{return_msg}. Paid: ₹{invoice.paid_amount}, Remaining Balance: ₹{invoice.balance_amount}"
        )

        trigger_desktop_sync_safe()

        messages.success(
            request,
            f"Invoice #{invoice.invoice_number} updated successfully! New Total: ₹{invoice.grand_total}, Remaining Due: ₹{invoice.balance_amount}"
        )
        return redirect("billing:invoice_detail", invoice_id=invoice.id)

    bill_date_val = timezone.localtime(invoice.created_at).strftime("%Y-%m-%d") if invoice.created_at else timezone.localdate().strftime("%Y-%m-%d")
    return render(request, "billing/invoice_edit.html", {
        "invoice": invoice,
        "products": products,
        "customers": customers,
        "bill_date_value": bill_date_val,
    })


def invoice_download_pdf(request, invoice_id):
    """Generates and serves downloadable PDF receipt with company branding and configured paper size"""
    c_filter = get_client_filter(request)
    invoice = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=False).prefetch_related("items"), pk=invoice_id)
    profile = getattr(request.user, "profile", None) if request.user.is_authenticated else None
    if not profile and invoice.client and hasattr(invoice.client, "profile"):
        profile = invoice.client.profile
    print_status = request.GET.get("print_status") or request.GET.get("status")
    if print_status:
        print_status = print_status.strip().upper()
        if print_status not in ("PAID", "UNPAID"):
            print_status = None
    pdf_bytes = generate_invoice_pdf(invoice, client_profile=profile, print_status_override=print_status)

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    filename = f"Receipt_{invoice.invoice_number}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def invoice_update_payment(request, invoice_id):
    """
    Records customer payment (Cash or Online Payment),
    updates paid_amount and recalculates remaining balance due.
    Logs activity directly into the cloud database.
    """
    if request.method == "POST":
        c_filter = get_client_filter(request)
        invoice = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=False), pk=invoice_id)
        amount_str = request.POST.get("amount", "0")
        pay_mode = request.POST.get("payment_method", "Cash")
        note = request.POST.get("notes", "").strip()

        try:
            pay_amt = Decimal(amount_str)
            if pay_amt <= 0:
                messages.error(request, "Payment amount must be greater than zero.")
                return redirect("billing:invoice_list")

            # Update paid amount on invoice
            invoice.paid_amount += pay_amt
            invoice.payment_method = pay_mode
            invoice.notes = (invoice.notes or "").replace("[CLOUD_SYNCED]", "").strip()
            invoice.save()  # Auto updates balance_amount and payment_status

            # Record audit transaction
            PaymentRecord.objects.create(
                invoice=invoice,
                amount=pay_amt,
                payment_method=pay_mode,
                notes=note or f"Payment received via {pay_mode}"
            )

            # Log payment activity to cloud database
            log_activity(
                request,
                "PAYMENT_UPDATE",
                f"Recorded payment of ₹{pay_amt} via {pay_mode} for invoice #{invoice.invoice_number} ({invoice.customer_name}). Remaining Balance: ₹{invoice.balance_amount}"
            )

            trigger_desktop_sync_safe()

            messages.success(
                request,
                f"Recorded ₹{pay_amt} via {pay_mode} for {invoice.invoice_number}. Remaining Balance: ₹{invoice.balance_amount}"
            )
        except Exception as e:
            messages.error(request, f"Error updating payment: {str(e)}")

    return redirect("billing:invoice_list")


def invoice_apply_discount(request, invoice_id):
    """
    Applies or updates an offer/discount on an existing invoice.
    Accepts discount_type ('amount' or 'percent'), discount_value, and offer_name.
    Automatically recalculates grand_total and balance_amount in Invoice.save().
    Logs activity directly to the cloud database.
    """
    if request.method == "POST":
        c_filter = get_client_filter(request)
        invoice = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=False), pk=invoice_id)
        discount_type = request.POST.get("discount_type", "amount")
        discount_val_str = request.POST.get("discount_value", "0").strip()
        offer_name = request.POST.get("offer_name", "").strip()

        try:
            discount_val = Decimal(discount_val_str)
            if discount_val < 0:
                messages.error(request, "Discount amount cannot be negative.")
                return redirect("billing:invoice_list")

            if discount_type == "percent":
                if discount_val > 100:
                    messages.error(request, "Discount percentage cannot exceed 100%.")
                    return redirect("billing:invoice_list")
                discount_amount = (invoice.subtotal * discount_val) / Decimal("100.00")
            else:
                discount_amount = discount_val

            max_discount = invoice.subtotal + invoice.tax_amount
            if discount_amount > max_discount:
                discount_amount = max_discount

            old_discount = invoice.discount_amount
            old_total = invoice.grand_total

            invoice.discount_amount = discount_amount.quantize(Decimal("0.01"))
            if offer_name:
                clean_notes = (invoice.notes or "").split("[Offer:")[0].strip()
                invoice.notes = f"{clean_notes} [Offer: {offer_name}]".strip() if clean_notes else f"[Offer: {offer_name}]"
            invoice.save()  # Auto updates grand_total, balance_amount, and payment_status

            log_activity(
                request,
                "DISCOUNT_APPLIED",
                f"Updated discount on invoice #{invoice.invoice_number} ({invoice.customer_name}): ₹{old_discount} -> ₹{invoice.discount_amount}. Grand Total: ₹{old_total} -> ₹{invoice.grand_total}, Remaining Balance: ₹{invoice.balance_amount}. Offer: '{offer_name or 'None'}'"
            )

            trigger_desktop_sync_safe()

            messages.success(
                request,
                f"Discount/Offer applied to {invoice.invoice_number}! New Total: ₹{invoice.grand_total}, Remaining Balance: ₹{invoice.balance_amount}"
            )
        except Exception as e:
            messages.error(request, f"Error applying discount: {str(e)}")

    return redirect("billing:invoice_list")


# ==========================================
# PRODUCTS (Add, Edit, Update, Remove)
# ==========================================

@never_cache
def product_list(request):
    """
    Products page:
    Add, Edit, Update, and Remove products anytime.
    Bilingual (Tamil primary, English optional).
    Units: KG, Pack, Box, Pcs, Ltr.
    """
    c_filter = get_client_filter(request)
    client_u = get_client_user(request)

    # Initial isolated product seeding for new clients with zero products
    if client_u and not is_admin_user(request.user):
        if not Product.objects.filter(client=client_u).exists():
            from billing.models import DeletedProduct
            if not DeletedProduct.objects.filter(client=client_u).exists():
                starter_prods = [
                    ("பொன்னி அரிசி", "Ponni Rice", "SKU-RICE-01", "KG", 55.00, 45.00, 1000, "Grocery"),
                    ("துவரம் பருப்பு", "Toor Dal", "SKU-DAL-01", "KG", 160.00, 140.00, 500, "Grocery"),
                    ("சர்க்கரை", "Sugar", "SKU-SUGAR-01", "KG", 42.00, 36.00, 800, "Grocery"),
                    ("காபி தூள்", "Filter Coffee Powder", "SKU-COFFEE-01", "Pack", 120.00, 95.00, 200, "Beverages"),
                    ("ஆப்பிள் பாக்ஸ்", "Apple Box", "SKU-APPLE-BOX", "Box", 1200.00, 950.00, 50, "Fruits"),
                ]
                for p_tam, p_eng, p_sku, p_unit, p_pr, p_cpr, p_stk, p_cat in starter_prods:
                    Product.objects.get_or_create(
                        sku=p_sku,
                        client=client_u,
                        defaults={
                            "name_tamil": p_tam,
                            "name": p_eng,
                            "unit": p_unit,
                            "price": p_pr,
                            "cost_price": p_cpr,
                            "stock_quantity": p_stk,
                            "category": p_cat,
                            "is_active": True,
                            "is_deleted": False,
                        }
                    )

    products = Product.objects.filter(c_filter, is_active=True, is_deleted=False).order_by("name_tamil", "name")
    search = request.GET.get("search", "").strip()
    category = request.GET.get("category", "").strip()

    if search:
        products = products.filter(
            Q(name_tamil__icontains=search)
            | Q(name__icontains=search)
            | Q(sku__icontains=search)
        )
    if category:
        products = products.filter(category=category)

    categories = get_available_categories(request)
    cat_counts_map = dict(
        Product.objects.filter(c_filter, is_active=True, is_deleted=False)
        .values("category")
        .annotate(cnt=Count("id"))
        .values_list("category", "cnt")
    )
    category_list_data = [
        {
            "name": cat_name,
            "product_count": cat_counts_map.get(cat_name, 0),
            "is_default": (cat_name.lower() == "general"),
        }
        for cat_name in categories
    ]

    suppliers = Supplier.objects.filter(c_filter, is_deleted=False).order_by("company_name")

    return render(request, "billing/products.html", {
        "products": products,
        "categories": categories,
        "category_list_data": category_list_data,
        "suppliers": suppliers,
        "search": search,
        "selected_category": category,
        "unit_choices": Product.UNIT_CHOICES,
    })


def category_add(request):
    """Add or restore a product category with persistent state"""
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        is_ajax = (
            request.headers.get("x-requested-with") == "XMLHttpRequest"
            or request.content_type == "application/json"
        )
        if not name:
            if is_ajax:
                return JsonResponse({"status": "error", "message": "Please enter a valid category name."}, status=400)
            messages.error(request, "Please enter a valid category name.")
        else:
            client_user = get_client_user(request)
            c_filter = get_client_filter(request)
            existing_cat = ProductCategory.objects.filter(c_filter, name__iexact=name).first()
            if existing_cat:
                if existing_cat.is_deleted:
                    existing_cat.is_deleted = False
                    existing_cat.deleted_at = None
                    existing_cat.save(update_fields=["is_deleted", "deleted_at"])
                    log_activity(
                        request,
                        "PRODUCT_ADD",
                        f"Restored product category '{name}'"
                    )
                    trigger_desktop_sync_safe()
                    msg = f"Category '{name}' restored successfully!"
                    if is_ajax:
                        return JsonResponse({"status": "success", "message": msg, "name": name, "id": existing_cat.id})
                    messages.success(request, msg)
                else:
                    if is_ajax:
                        return JsonResponse({"status": "info", "message": f"Category '{name}' already exists.", "name": name})
                    messages.info(request, f"Category '{name}' already exists.")
            else:
                cat = ProductCategory.objects.create(name=name, client=client_user, is_deleted=False)
                log_activity(
                    request,
                    "PRODUCT_ADD",
                    f"Created new product category '{name}'"
                )
                trigger_desktop_sync_safe()
                msg = f"Category '{name}' added successfully! You can now select it when adding products."
                if is_ajax:
                    return JsonResponse({"status": "success", "message": msg, "name": name, "id": cat.id})
                messages.success(request, msg)

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or ""
    if next_url and next_url.startswith("/"):
        return redirect(next_url)
    return redirect("billing:product_list")


def category_delete(request):
    """Permanently delete / tombstone a product category so it never resurrects, and reassign its products to 'General'"""
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        is_ajax = (
            request.headers.get("x-requested-with") == "XMLHttpRequest"
            or request.content_type == "application/json"
        )
        if not name:
            if is_ajax:
                return JsonResponse({"status": "error", "message": "Please specify a category name to remove."}, status=400)
            messages.error(request, "Please specify a valid category name to remove.")
        elif name.lower() == "general":
            msg = "The default 'General' category cannot be deleted as it is required as a fallback."
            if is_ajax:
                return JsonResponse({"status": "error", "message": msg}, status=400)
            messages.warning(request, msg)
        else:
            c_filter = get_client_filter(request)
            client_user = get_client_user(request)
            clean_name = name.strip()

            # Reassign all affected products under this scope to 'General'
            affected_count = Product.objects.filter(c_filter, category__iexact=clean_name).update(category="General")

            # Persistent tombstone soft-deletion in ProductCategory table
            matching_cats = ProductCategory.objects.filter(c_filter, name__iexact=clean_name)
            if matching_cats.exists():
                matching_cats.update(is_deleted=True, deleted_at=timezone.now())
            if client_user:
                ProductCategory.objects.get_or_create(
                    name=clean_name,
                    client=client_user,
                    defaults={"is_deleted": True, "deleted_at": timezone.now()}
                )
                ProductCategory.objects.filter(client=client_user, name__iexact=clean_name).update(
                    is_deleted=True,
                    deleted_at=timezone.now()
                )

            log_activity(
                request,
                "PRODUCT_DELETE",
                f"Removed category '{clean_name}' (reassigned {affected_count} product(s) to 'General')"
            )
            trigger_desktop_sync_safe()

            success_msg = f"Category '{clean_name}' removed permanently! ({affected_count} product(s) reassigned to 'General')"
            if is_ajax:
                return JsonResponse({
                    "status": "success",
                    "message": success_msg,
                    "name": clean_name,
                    "reassigned_count": affected_count,
                })
            messages.success(request, success_msg)

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or ""
    if next_url and next_url.startswith("/"):
        return redirect(next_url)
    return redirect("billing:product_list")


def _resolve_product_supplier(request, client_u):
    """Resolves or creates a Supplier from product add/edit POST fields."""
    c_filter = get_client_filter(request)
    supplier_id_str = request.POST.get("supplier_id", "").strip()
    supplier_name = request.POST.get("supplier_name", "").strip()
    supplier_gst = request.POST.get("supplier_gst", "").strip().upper()
    supplier_obj = None

    if supplier_id_str and supplier_id_str.isdigit():
        supplier_obj = Supplier.objects.filter(c_filter, pk=int(supplier_id_str), is_deleted=False).first()
        if supplier_obj:
            if not supplier_name:
                supplier_name = supplier_obj.company_name
            if not supplier_gst:
                supplier_gst = (supplier_obj.gstin or "").strip().upper()

    if supplier_name and not supplier_obj:
        supplier_obj = Supplier.objects.filter(c_filter, company_name__iexact=supplier_name, is_deleted=False).first()
        if not supplier_obj:
            supplier_obj = Supplier.objects.create(
                client=client_u,
                company_name=supplier_name,
                gstin=supplier_gst,
            )
        elif supplier_gst and not supplier_obj.gstin:
            supplier_obj.gstin = supplier_gst
            supplier_obj.save(update_fields=["gstin"])

    return supplier_obj, supplier_name, supplier_gst


@never_cache
def product_add(request):
    """Add a new product with Tamil & English names and Unit choices"""
    is_ajax = (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("accept", "")
        or request.content_type == "application/json"
    )
    if request.method == "POST":
        name_tamil = request.POST.get("name_tamil", "").strip()
        name = request.POST.get("name", "").strip()
        sku = request.POST.get("sku", "").strip()
        category = request.POST.get("category", "General").strip() or "General"
        unit = request.POST.get("unit", "KG").strip() or "KG"
        custom_unit = request.POST.get("custom_unit", "").strip()
        if unit == "Other" and custom_unit:
            unit = custom_unit[:20]
        elif unit == "Other":
            unit = "Unit"

        price = parse_decimal(request.POST.get("price"), "0.00")
        cost_price = parse_decimal(request.POST.get("cost_price"), "0.00")
        tax_str = request.POST.get("tax_percent")
        tax_percent = parse_decimal(tax_str, "18.00") if (tax_str is not None and tax_str.strip() != "") else Decimal("18.00")
        hsn_code = request.POST.get("hsn_code", "").strip()
        stock = parse_decimal(request.POST.get("stock_quantity"), "0.00")

        if not name_tamil and not name:
            if is_ajax:
                return JsonResponse({
                    "status": "error",
                    "message": "Please enter at least a Tamil or English product name (தமிழ் அல்லது ஆங்கிலப் பெயர் உள்ளிடவும்)."
                }, status=400)
            messages.error(request, "Please enter at least a Tamil or English product name.")
            return redirect("billing:product_list")

        if not sku:
            sku = f"SKU-{timezone.now().strftime('%y%m%d%H%M%S')}"

        c_filter = get_client_filter(request)
        client_u = get_client_user(request)
        supplier_obj, supplier_name, supplier_gst = _resolve_product_supplier(request, client_u)

        # Check if an active product already exists with this SKU
        if Product.objects.filter(c_filter, sku=sku, is_deleted=False).exists():
            if is_ajax:
                return JsonResponse({
                    "status": "error",
                    "message": f"An active product with SKU '{sku}' already exists."
                }, status=400)
            messages.error(request, f"An active product with SKU '{sku}' already exists.")
            return redirect("billing:product_list")

        # If a soft-deleted product with this SKU exists, reactivate and update it
        soft_deleted = Product.objects.filter(c_filter, sku=sku, is_deleted=True).first()
        if soft_deleted:
            prod = soft_deleted
            prod.name_tamil = name_tamil
            prod.name = name
            prod.client = client_u
            prod.category = category
            prod.unit = unit
            prod.price = price
            prod.cost_price = cost_price
            prod.tax_percent = tax_percent
            prod.hsn_code = hsn_code
            prod.supplier = supplier_obj
            prod.supplier_name = supplier_name
            prod.supplier_gst = supplier_gst
            prod.stock_quantity = stock
            prod.is_active = True
            prod.is_deleted = False
            prod.deleted_at = None
            prod.save()
        else:
            prod = Product.objects.create(
                name_tamil=name_tamil,
                name=name,
                client=client_u,
                sku=sku,
                category=category,
                unit=unit,
                price=price,
                cost_price=cost_price,
                tax_percent=tax_percent,
                hsn_code=hsn_code,
                supplier=supplier_obj,
                supplier_name=supplier_name,
                supplier_gst=supplier_gst,
                stock_quantity=stock,
                is_active=True,
                is_deleted=False,
            )

        # Clear any deletion tombstone for this SKU
        from billing.models import DeletedProduct
        del_prod_q = Q(sku=sku)
        if client_u:
            del_prod_q &= (Q(client=client_u) | Q(client__isnull=True))
        DeletedProduct.objects.filter(del_prod_q).delete()

        log_activity(
            request,
            "PRODUCT_ADD",
            f"Added product '{prod.display_name}' (SKU: {prod.sku}, Unit: {prod.unit}, Price: ₹{prod.price}, Stock: {prod.stock_quantity})"
        )
        trigger_desktop_sync_safe()

        if is_ajax:
            return JsonResponse({
                "status": "success",
                "message": f"Product '{name_tamil or name}' added successfully!",
                "product": {
                    "id": prod.id,
                    "name_tamil": prod.name_tamil or "",
                    "name": prod.name or "",
                    "display_name": prod.display_name,
                    "sku": prod.sku,
                    "category": prod.category,
                    "unit": prod.unit,
                    "price": f"{prod.price:.2f}",
                    "cost_price": f"{prod.cost_price:.2f}",
                    "tax_percent": f"{prod.tax_percent:.2f}",
                    "hsn_code": prod.hsn_code or "",
                    "supplier_id": prod.supplier_id or "",
                    "supplier_name": prod.supplier_name or "",
                    "supplier_gst": prod.supplier_gst or "",
                    "stock_quantity": f"{prod.stock_quantity:.2f}" if prod.stock_quantity % 1 else str(int(prod.stock_quantity)),
                }
            })

        messages.success(request, f"Product '{name_tamil or name}' added successfully!")

    return redirect("billing:product_list")


@never_cache
def product_edit(request, product_id):
    """Edit / Update product details (Price, Stock, Unit, Names) anytime"""
    is_ajax = (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("accept", "")
        or request.content_type == "application/json"
    )
    c_filter = get_client_filter(request)
    product = Product.objects.filter(c_filter, pk=product_id, is_deleted=False).first()
    if not product and is_admin_user(request.user):
        product = Product.objects.filter(pk=product_id, is_deleted=False).first()
    elif not product:
        product = Product.objects.filter(Q(client=request.user) | Q(client__isnull=True), pk=product_id, is_deleted=False).first()

    if not product:
        if is_ajax:
            return JsonResponse({"status": "error", "message": "Product not found or has already been removed."}, status=404)
        messages.error(request, "Product not found or has already been removed.")
        return redirect("billing:product_list")

    if request.method == "POST":
        product.name_tamil = request.POST.get("name_tamil", product.name_tamil).strip()
        product.name = request.POST.get("name", "").strip()
        product.category = request.POST.get("category", product.category).strip() or product.category
        
        unit = request.POST.get("unit", product.unit).strip() or product.unit
        custom_unit = request.POST.get("custom_unit", "").strip()
        if unit == "Other" and custom_unit:
            unit = custom_unit[:20]
        elif unit == "Other":
            unit = product.unit or "Unit"
        product.unit = unit
        product.price = parse_decimal(request.POST.get("price"), str(product.price))
        product.cost_price = parse_decimal(request.POST.get("cost_price"), str(product.cost_price))
        product.tax_percent = parse_decimal(request.POST.get("tax_percent"), str(product.tax_percent))
        product.hsn_code = request.POST.get("hsn_code", getattr(product, "hsn_code", "")).strip()
        supplier_obj, supplier_name, supplier_gst = _resolve_product_supplier(request, product.client or get_client_user(request))
        product.supplier = supplier_obj
        product.supplier_name = supplier_name
        product.supplier_gst = supplier_gst
        product.stock_quantity = parse_decimal(request.POST.get("stock_quantity"), str(product.stock_quantity))
        product.is_active = True
        product.is_deleted = False
        product.deleted_at = None
        product.save()

        # Clear any tombstone for this SKU
        from billing.models import DeletedProduct
        del_prod_q = Q(sku=product.sku)
        if product.client:
            del_prod_q &= (Q(client=product.client) | Q(client__isnull=True))
        DeletedProduct.objects.filter(del_prod_q).delete()

        log_activity(
            request,
            "PRODUCT_EDIT",
            f"Updated product '{product.display_name}' (SKU: {product.sku}, Unit: {product.unit}, Price: ₹{product.price}, Stock: {product.stock_quantity})"
        )
        trigger_desktop_sync_safe()

        if is_ajax:
            return JsonResponse({
                "status": "success",
                "message": f"Product '{product.display_name}' updated successfully!",
                "product": {
                    "id": product.id,
                    "name_tamil": product.name_tamil or "",
                    "name": product.name or "",
                    "display_name": product.display_name,
                    "sku": product.sku,
                    "category": product.category,
                    "unit": product.unit,
                    "price": f"{product.price:.2f}",
                    "cost_price": f"{product.cost_price:.2f}",
                    "tax_percent": f"{product.tax_percent:.2f}",
                    "hsn_code": product.hsn_code or "",
                    "supplier_id": product.supplier_id or "",
                    "supplier_name": product.supplier_name or "",
                    "supplier_gst": product.supplier_gst or "",
                    "stock_quantity": f"{product.stock_quantity:.2f}" if product.stock_quantity % 1 else str(int(product.stock_quantity)),
                }
            })

        messages.success(request, f"Product '{product.display_name}' updated successfully!")

    return redirect("billing:product_list")


@never_cache
def product_delete(request, product_id):
    """Moves product to Recycle Bin (3-day recovery window) and records tombstone without 404 crashes"""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    is_ajax = (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("accept", "")
        or request.content_type == "application/json"
    )
    if request.method == "POST":
        c_filter = get_client_filter(request)
        client_u = get_client_user(request)

        # Resilient lookup: check client filter, admin scope, or unassigned global products
        product = Product.objects.filter(c_filter, pk=product_id).first()
        if not product and is_admin_user(request.user):
            product = Product.objects.filter(pk=product_id).first()
        elif not product:
            product = Product.objects.filter(Q(client=request.user) | Q(client__isnull=True), pk=product_id).first()

        if not product:
            if is_ajax:
                return JsonResponse({"status": "info", "message": "Product has already been removed or does not exist.", "product_id": product_id})
            messages.info(request, "Product has already been removed or does not exist.")
            return redirect("billing:product_list")

        if product.is_deleted:
            # Already deleted! Ensure tombstone is recorded and return cleanly
            from billing.models import DeletedProduct
            DeletedProduct.objects.update_or_create(
                sku=product.sku,
                client=product.client or client_u,
                defaults={"name": product.display_name, "deleted_at": timezone.now()}
            )
            if is_ajax:
                return JsonResponse({"status": "info", "message": f"Product '{product.display_name}' is already in the Recycle Bin.", "product_id": product_id})
            messages.info(request, f"Product '{product.display_name}' is already in the Recycle Bin.")
            return redirect("billing:product_list")

        prod_name = product.display_name
        sku = product.sku
        owner = product.client or client_u

        # Soft delete: move to Recycle Bin
        product.is_active = False
        product.is_deleted = True
        product.deleted_at = timezone.now()
        product.save(update_fields=["is_active", "is_deleted", "deleted_at", "updated_at"])

        # Also mark all matching SKU instances under this scope as deleted
        scope_q = Q(client=owner) | Q(client__isnull=True) if owner else Q()
        Product.objects.filter(sku=sku).filter(scope_q).update(
            is_active=False,
            is_deleted=True,
            deleted_at=timezone.now(),
            updated_at=timezone.now()
        )

        # Record persistent tombstone so background sync never revives it
        from billing.models import DeletedProduct
        DeletedProduct.objects.update_or_create(
            sku=sku,
            client=owner,
            defaults={"name": prod_name, "deleted_at": timezone.now()}
        )

        log_activity(
            request,
            "RECYCLE_BIN_DELETE",
            f"User '{request.user.username}' moved product '{prod_name}' (SKU: {sku}) to Recycle Bin (3-day recovery)."
        )
        trigger_desktop_sync_safe()

        if is_ajax:
            return JsonResponse({
                "status": "success",
                "message": f"Product '{prod_name}' moved to Recycle Bin.",
                "product_id": product_id,
                "sku": sku
            })

        messages.success(request, f"Product '{prod_name}' moved to Recycle Bin (Deleted Items). Recoverable for 3 days.")

    return redirect("billing:product_list")


# ==========================================
# CUSTOMERS (Add & Alter / Edit Customers)
# ==========================================

def customer_add(request):
    """Add a new customer from dashboard or customers modal"""
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        phone = request.POST.get("phone", "").strip()
        email = request.POST.get("email", "").strip()
        address = request.POST.get("address", "").strip()
        gst = request.POST.get("gst_number", "").strip()
        notes = request.POST.get("notes", "").strip()

        if not name:
            messages.error(request, "Customer name is required.")
            return redirect(request.META.get("HTTP_REFERER", "billing:dashboard"))

        c_filter = get_client_filter(request)
        if phone and Customer.objects.filter(c_filter, is_deleted=False, phone=phone).exists():
            messages.warning(request, f"Customer with phone {phone} already exists.")
        else:
            cust = Customer.objects.create(
                name=name,
                client=get_client_user(request),
                phone=phone,
                email=email,
                address=address,
                gst_number=gst,
                notes=notes,
            )
            log_activity(
                request,
                "CUSTOMER_ADD",
                f"Added customer '{cust.name}' (Phone: {cust.phone or 'N/A'}, GST: {cust.gst_number or 'N/A'})"
            )
            trigger_desktop_sync_safe()
            messages.success(request, f"Customer '{name}' added successfully!")

    return redirect(request.META.get("HTTP_REFERER", "billing:dashboard"))


def customer_edit(request, customer_id):
    """Alter / Edit customer details"""
    c_filter = get_client_filter(request)
    customer = get_object_or_404(Customer.objects.filter(c_filter, is_deleted=False), pk=customer_id)

    if request.method == "POST":
        customer.name = request.POST.get("name", customer.name).strip()
        customer.phone = request.POST.get("phone", customer.phone).strip()
        customer.email = request.POST.get("email", customer.email).strip()
        customer.address = request.POST.get("address", customer.address).strip()
        customer.gst_number = request.POST.get("gst_number", customer.gst_number).strip()
        customer.notes = request.POST.get("notes", customer.notes).strip()
        customer.save()

        log_activity(
            request,
            "CUSTOMER_EDIT",
            f"Updated customer details for '{customer.name}' (Phone: {customer.phone or 'N/A'}, GST: {customer.gst_number or 'N/A'})"
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Customer '{customer.name}' updated successfully!")

    return redirect(request.META.get("HTTP_REFERER", "billing:dashboard"))


def admin_quick_unlock(request):
    """
    Allows Administrator (e.g. Mathan003) to instantly unlock and open the Admin Panel
    from any active POS terminal or client session.
    """
    if request.method != "POST":
        return redirect("billing:admin_panel")

    admin_username = request.POST.get("admin_username", "Mathan003").strip()
    admin_password = request.POST.get("admin_password", "")

    if not admin_password:
        messages.error(request, "Admin password is required to unlock the Admin Panel.")
        return redirect(request.META.get("HTTP_REFERER", "billing:dashboard"))

    user = authenticate(request, username=admin_username, password=admin_password)
    if not user:
        admin_obj = User.objects.filter(username=admin_username).first()
        if admin_obj and admin_obj.check_password(admin_password):
            user = admin_obj

    if not user:
        messages.error(request, "Invalid administrator password or username. Admin panel access denied.")
        return redirect(request.META.get("HTTP_REFERER", "billing:dashboard"))

    is_admin = user.is_superuser or (hasattr(user, "profile") and user.profile.role == "admin")
    if not is_admin:
        messages.error(request, f"User '{admin_username}' does not have Administrator privileges.")
        return redirect(request.META.get("HTTP_REFERER", "billing:dashboard"))

    # Switch session to administrator
    login(request, user)
    if not request.session.session_key:
        request.session.save()

    session_key = request.session.session_key
    sec_token = uuid.uuid4().hex[:12]
    request.session["sec_token"] = sec_token

    device_id = get_hardware_device_id() if is_desktop_environment(request) else (
        request.COOKIES.get("billing_device_id") or f"WEB-{uuid.uuid4().hex[:12].upper()}"
    )

    ActiveUserSession.objects.update_or_create(
        session_key=session_key[:40],
        defaults={
            "user": user,
            "device_info": f"Admin Direct Terminal ({device_id[:12]})",
            "ip_address": request.META.get("REMOTE_ADDR", "127.0.0.1"),
        }
    )

    log_activity(
        request,
        "LOGIN",
        f"Administrator '{user.username}' unlocked Admin Panel from active terminal session."
    )
    messages.success(request, f"Administrator unlocked successfully! Welcome, {user.username}.")
    response = redirect(f"/admin-panel/?sec={sec_token}")
    response.set_cookie("billing_device_id", device_id, max_age=365*24*3600*5)
    return response


# ==========================================
# ADMIN PANEL (Users Management & Activity Log)
# STRICTLY ADMIN-ONLY (@admin_required)
# ==========================================

@admin_required
def admin_panel(request):
    """
    Dedicated Admin Panel:
    1. Client Accounts Management (Add multiple clients, upload photo/avatar, phone, email, password, delete client)
    2. Shop Branches Management (Add, edit, delete branches before billing)
    3. Admin Users Management (Single device mode)
    4. Active Devices Monitor (Revoke/disconnect devices)
    5. Cloud Activity Logs (Search, filter by action or user, export as TXT)
    6. Company Profile & Receipt Branding
    Client users are strictly blocked and redirected by @admin_required and SessionSecurityMiddleware.
    """
    deleted_client_names = set(DeletedClient.objects.values_list("username", flat=True))
    users = User.objects.select_related("profile").prefetch_related("active_sessions").order_by("username")
    clients = [
        u for u in users
        if getattr(u, "profile", None)
        and u.profile.role == "client"
        and not getattr(u.profile, "is_deleted", False)
        and u.username not in deleted_client_names
    ]
    for c in clients:
        c.invoice_count = Invoice.objects.filter(client=c, is_deleted=False).count()
        c.customer_count = Customer.objects.filter(client=c, is_deleted=False).count()
        c.product_count = Product.objects.filter(client=c, is_deleted=False).count()
        c.sales_total = Invoice.objects.filter(client=c, is_deleted=False).aggregate(Sum("grand_total"))["grand_total__sum"] or Decimal("0.00")
    admin_users = [u for u in users if u.is_superuser or (getattr(u, "profile", None) and u.profile.role == "admin")]

    active_device_sessions = ActiveUserSession.objects.select_related("user", "user__profile").order_by("-last_activity")
    registered_devices = RegisteredDevice.objects.select_related("user", "user__profile").order_by("-last_login")
    pending_device_otps = RegisteredDevice.objects.filter(is_verified=False).exclude(otp_code="").select_related("user", "user__profile").order_by("-otp_created_at")

    log_qs = ActivityLog.objects.select_related("user").order_by("-created_at")
    action_filter = request.GET.get("action", "").strip()
    user_filter = request.GET.get("log_user", "").strip()
    search_log = request.GET.get("search_log", "").strip()

    if action_filter:
        log_qs = log_qs.filter(action_type=action_filter)
    if user_filter:
        log_qs = log_qs.filter(username__icontains=user_filter)
    if search_log:
        log_qs = log_qs.filter(
            Q(description__icontains=search_log) |
            Q(username__icontains=search_log) |
            Q(action_type__icontains=search_log)
        )

    action_types = ActivityLog.objects.values_list("action_type", flat=True).distinct()
    branches = Branch.objects.order_by("-is_default", "name")

    all_customers = Customer.objects.filter(is_deleted=False).select_related("client").order_by("-created_at")
    for cust in all_customers:
        cust.bill_count = Invoice.objects.filter(customer=cust, is_deleted=False).count()
        cust.total_spend = Invoice.objects.filter(customer=cust, is_deleted=False).aggregate(Sum("grand_total"))["grand_total__sum"] or Decimal("0.00")

    existing_backups = []
    try:
        backups_dir = getattr(settings, "BASE_DIR", Path(__file__).resolve().parent.parent).parent / "backups"
        if backups_dir.exists():
            for bkp in sorted(backups_dir.glob("*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
                size_mb = round(bkp.stat().st_size / (1024 * 1024), 2)
                existing_backups.append({
                    "name": bkp.name,
                    "size_mb": size_mb,
                    "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(bkp.stat().st_mtime)),
                })
    except Exception:
        pass

    context = {
        "admin_users": admin_users,
        "clients": clients,
        "branches": branches,
        "all_customers": all_customers,
        "active_device_sessions": active_device_sessions,
        "registered_devices": registered_devices,
        "pending_device_otps": pending_device_otps,
        "activity_logs": log_qs[:200],
        "total_log_count": ActivityLog.objects.count(),
        "action_types": action_types,
        "action_filter": action_filter,
        "user_filter": user_filter,
        "search_log": search_log,
        "company": CompanySettings.get_settings(),
        "software_updates": SoftwareUpdate.objects.order_by("-created_at"),
        "existing_backups": existing_backups,
        "smtp_connected": bool(getattr(settings, "EMAIL_HOST_PASSWORD", "")),
        "smtp_sender": getattr(settings, "EMAIL_HOST_USER", "billingpos27@gmail.com"),
        "smtp_receiver": getattr(settings, "ADMIN_OTP_EMAIL", "mathan9361m@gmail.com"),
    }
    return render(request, "billing/admin_panel.html", context)


@admin_required
def admin_user_create(request):
    """
    Admin adds a new user account (Client or Admin).
    Only Admin can create clients or admins.
    Supports username, password, business type (Grocery / Mobile Shop),
    device limit, shop details, bank details, and logo/avatar.
    """
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        shop_name = request.POST.get("shop_name", "").strip()
        shop_address = request.POST.get("shop_address", "").strip()
        business_type = request.POST.get("business_type", "grocery").strip()
        email = request.POST.get("email", "").strip()
        phone = request.POST.get("phone", "").strip()
        role = request.POST.get("role", "client").strip()
        access_mode = request.POST.get("access_mode", "online_offline").strip()
        bank_name = request.POST.get("bank_name", "").strip()
        account_number = request.POST.get("account_number", "").strip()
        ifsc_code = request.POST.get("ifsc_code", "").strip()
        device_limit_str = request.POST.get("device_limit", "5").strip()
        password = request.POST.get("password", "")
        password_confirm = request.POST.get("password_confirm", "")

        try:
            device_limit = int(device_limit_str)
        except Exception:
            device_limit = 5

        if not username or not password:
            messages.error(request, "Username and password are required.")
            return redirect("billing:admin_panel")

        if password != password_confirm:
            messages.error(request, "Passwords do not match.")
            return redirect("billing:admin_panel")

        # Remove from DeletedClient blacklist if admin intentionally creates this client
        DeletedClient.objects.filter(username=username).delete()

        is_admin_role = (role == "admin")
        existing_user = User.objects.filter(username=username).first()
        if existing_user:
            existing_prof = getattr(existing_user, "profile", None)
            if existing_prof and existing_prof.is_deleted:
                user = existing_user
                user.email = email
                user.set_password(password)
                user.first_name = first_name
                user.last_name = last_name
                user.is_active = True
                user.is_staff = is_admin_role
                user.save()
                profile = existing_prof
                profile.is_deleted = False
                profile.deleted_at = None
            else:
                messages.error(request, f"Username '{username}' already exists. Please choose a different username.")
                return redirect("billing:admin_panel")
        else:
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
                is_staff=is_admin_role,
            )
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.is_deleted = False
            profile.deleted_at = None
        profile.phone = phone
        profile.shop_name = shop_name
        profile.shop_address = shop_address
        profile.business_type = business_type
        profile.access_mode = access_mode
        profile.device_limit = max(2, device_limit) if (is_admin_role and username in ("Mathan003", "admin")) else (2 if is_admin_role else device_limit)
        profile.bank_name = bank_name
        profile.account_number = account_number
        profile.ifsc_code = ifsc_code
        profile.role = role
        profile.initial_password = password

        # Handle Client Profile Image (img) / Shop Logo upload
        if "client_image" in request.FILES:
            img_file = request.FILES["client_image"]
            try:
                img_data = img_file.read()
                b64_str = base64.b64encode(img_data).decode("utf-8")
                mime_type = img_file.content_type or "image/png"
                data_url = f"data:{mime_type};base64,{b64_str}"
                profile.avatar_base64 = data_url
                profile.shop_logo_base64 = data_url
            except Exception:
                pass

        profile.save()

        device_info_str = f"{profile.device_limit} Devices Allowed" if is_admin_role else f"Up to {profile.device_limit} Concurrent Devices Allowed"
        b_type_display = "Mobile & Computer Shop" if business_type == "mobile_computer" else "Grocery Shop"
        log_activity(
            request,
            "USER_CREATE",
            f"Created new {role.upper()} account '{username}' ({b_type_display}, Shop: {shop_name or 'N/A'}, Phone: {phone}, {device_info_str})"
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Client/User '{username}' created successfully! ({b_type_display}, {device_info_str})")

    return redirect("billing:admin_panel")


@admin_required
def admin_user_edit(request, user_id):
    """
    Admin updates a user's details (Name, Shop Name, Address, Business Type, Device Limit, Bank Details, Phone, Email, Role, Active Status, Profile Image).
    Client users cannot edit their own or any other user's details.
    """
    user = get_object_or_404(User, pk=user_id)

    if request.method == "POST":
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        shop_name = request.POST.get("shop_name", "").strip()
        shop_address = request.POST.get("shop_address", "").strip()
        business_type = request.POST.get("business_type", "grocery").strip()
        email = request.POST.get("email", "").strip()
        phone = request.POST.get("phone", "").strip()
        role = request.POST.get("role", "client").strip()
        access_mode = request.POST.get("access_mode", "").strip()
        bank_name = request.POST.get("bank_name", "").strip()
        account_number = request.POST.get("account_number", "").strip()
        ifsc_code = request.POST.get("ifsc_code", "").strip()
        device_limit_str = request.POST.get("device_limit", "5").strip()
        is_active = request.POST.get("is_active") == "1"

        try:
            device_limit = int(device_limit_str)
        except Exception:
            device_limit = 5

        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        user.is_active = is_active
        if role == "admin":
            user.is_staff = True
        else:
            if not user.is_superuser:
                user.is_staff = False
        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.phone = phone
        profile.shop_name = shop_name
        profile.shop_address = shop_address
        profile.business_type = business_type
        if access_mode in dict(UserProfile.ACCESS_MODES):
            profile.access_mode = access_mode
        profile.device_limit = max(2, device_limit) if (role == "admin" and user.username in ("Mathan003", "admin")) else (2 if role == "admin" else device_limit)
        profile.bank_name = bank_name
        profile.account_number = account_number
        profile.ifsc_code = ifsc_code
        profile.role = role

        # Update avatar/logo if uploaded
        if "client_image" in request.FILES:
            img_file = request.FILES["client_image"]
            try:
                img_data = img_file.read()
                b64_str = base64.b64encode(img_data).decode("utf-8")
                mime_type = img_file.content_type or "image/png"
                data_url = f"data:{mime_type};base64,{b64_str}"
                profile.avatar_base64 = data_url
                profile.shop_logo_base64 = data_url
            except Exception:
                pass

        profile.save()

        log_activity(
            request,
            "USER_EDIT",
            f"Admin '{request.user.username}' updated user account '{user.username}' (Shop: {profile.shop_name}, Business: {profile.business_type}, Limit: {profile.device_limit} devices)"
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"User account '{user.username}' updated successfully!")

    return redirect("billing:admin_panel")


@admin_required
def admin_client_delete(request, user_id):
    """
    Admin deletes a client account.
    Normal client users cannot delete clients.
    All active device sessions for this client are terminated immediately.
    """
    target_user = User.objects.filter(pk=user_id).first()
    if not target_user:
        messages.info(request, "This client account has already been deleted or does not exist.")
        return redirect("billing:admin_panel")

    if request.method == "POST":
        if target_user.id == request.user.id:
            messages.error(request, "Security violation: You cannot delete your currently logged-in administrator account.")
            return redirect("billing:admin_panel")
        if target_user.is_superuser:
            messages.error(request, "Security violation: Superuser accounts cannot be deleted.")
            return redirect("billing:admin_panel")

        uname = target_user.username
        # 1. Permanently register in DeletedClient blacklist to block sync/auto-seed revival
        DeletedClient.objects.get_or_create(username=uname)

        # 2. Invalidate all active device sessions for this user so they are immediately kicked out
        ActiveUserSession.objects.filter(user=target_user).delete()

        # 3. Deactivate all registered devices
        RegisteredDevice.objects.filter(user=target_user).update(is_active=False, is_verified=False)

        # 4. Deactivate user login and mark profile deleted (preserving business data safe & isolated)
        target_user.is_active = False
        target_user.save(update_fields=["is_active"])
        if hasattr(target_user, "profile"):
            target_user.profile.is_deleted = True
            target_user.profile.deleted_at = timezone.now()
            target_user.profile.save(update_fields=["is_deleted", "deleted_at", "updated_at"])

        log_activity(
            request,
            "USER_DELETE",
            f"Admin '{request.user.username}' deleted client account '{uname}' and terminated all associated device sessions."
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Client '{uname}' and all active device sessions deleted successfully.")

    return redirect("billing:admin_panel")


@admin_required
def admin_revoke_device_session(request, session_id):
    """
    Admin forcefully disconnects an active device session from the Admin Panel.
    Terminates the live session immediately so the client terminal is logged out.
    """
    if request.method == "POST":
        dev_session = ActiveUserSession.objects.filter(pk=session_id).first()
        if not dev_session:
            messages.warning(request, "Active session already disconnected or expired.")
            return redirect("billing:admin_panel")

        u_name = dev_session.user.username
        d_info = dev_session.device_info
        ip_addr = dev_session.ip_address
        s_key = dev_session.session_key
        target_user = dev_session.user

        # Expire web session
        try:
            from django.contrib.sessions.models import Session
            Session.objects.filter(session_key=s_key).delete()
        except Exception:
            pass

        # Deactivate matching RegisteredDevice so it does not immediately reconnect
        matching_devices = RegisteredDevice.objects.filter(user=target_user)
        for md in matching_devices:
            if (md.device_id[:12] in d_info) or (md.device_id[:12] in s_key) or (md.device_name in d_info):
                md.is_active = False
                md.is_verified = False
                md.save(update_fields=["is_active", "is_verified"])

        dev_session.delete()
        trigger_desktop_sync_safe()

        log_activity(
            request,
            "SESSION_REVOKE",
            f"Admin revoked device session for user '{u_name}' ({d_info[:35]} | IP: {ip_addr})"
        )
        messages.success(request, f"Disconnected active device session for '{u_name}'. That terminal will be logged out immediately.")

    return redirect("billing:admin_panel")


@login_required
def client_logout_device(request, session_id):
    """
    Allows a client to manually terminate/disconnect another active device/system from their account.
    Terminates the live session immediately so the other client terminal or browser is logged out.
    """
    if request.method == "POST":
        target_session = ActiveUserSession.objects.filter(pk=session_id).first()
        if not target_session:
            msg = "Device session already disconnected or expired."
            if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
                return JsonResponse({"status": "not_found", "message": msg})
            messages.warning(request, msg)
            return redirect(request.META.get("HTTP_REFERER", "/"))

        is_admin = request.user.is_superuser or (hasattr(request.user, "profile") and request.user.profile.role == "admin")
        if target_session.user != request.user and not is_admin:
            return HttpResponseForbidden("Permission denied.")

        d_info = target_session.device_info
        s_key = target_session.session_key
        ip_addr = target_session.ip_address
        target_user = target_session.user

        # Expire Django web session
        try:
            from django.contrib.sessions.models import Session
            Session.objects.filter(session_key=s_key).delete()
        except Exception:
            pass

        # Deactivate matching RegisteredDevice so it cannot immediately pull or push
        matching_devices = RegisteredDevice.objects.filter(user=target_user)
        for md in matching_devices:
            if (md.device_id[:12] in d_info) or (md.device_id[:12] in s_key) or (md.device_name in d_info):
                md.is_active = False
                md.save(update_fields=["is_active"])

        target_session.delete()
        trigger_desktop_sync_safe()

        log_activity(
            request,
            "DEVICE_LOGOUT",
            f"User '{request.user.username}' manually disconnected session ({d_info[:35]} | IP: {ip_addr})"
        )

        remaining = ActiveUserSession.objects.filter(user=request.user).count()
        clean_name = d_info.split("(")[0].strip() or "Device"
        msg = f"Device '{clean_name}' has been disconnected and logged out successfully. Slot freed!"

        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({
                "status": "success",
                "message": msg,
                "remaining_active": remaining,
            })

        messages.success(request, msg)

    return redirect(request.META.get("HTTP_REFERER", "/"))


@login_required
def client_logout_all_other_devices(request):
    """
    Disconnects all other active devices/systems for this user except the current one.
    """
    if request.method == "POST":
        sess_obj = getattr(request, "session", None)
        curr_key = str(getattr(sess_obj, "session_key", "") or (sess_obj.get("session_key", "") if hasattr(sess_obj, "get") else ""))[:40]
        curr_device_id = request.COOKIES.get("billing_device_id", "")
        
        all_user_sessions = ActiveUserSession.objects.filter(user=request.user)
        other_sessions = []
        for s in all_user_sessions:
            if curr_key and s.session_key == curr_key:
                continue
            if curr_device_id and (curr_device_id[:12] in s.device_info or curr_device_id[:12] in s.session_key):
                continue
            other_sessions.append(s)

        count = len(other_sessions)
        try:
            from django.contrib.sessions.models import Session
            for s in other_sessions:
                Session.objects.filter(session_key=s.session_key).delete()
                for md in RegisteredDevice.objects.filter(user=request.user):
                    if (md.device_id[:12] in s.device_info) or (md.device_id[:12] in s.session_key):
                        md.is_active = False
                        md.save(update_fields=["is_active"])
                s.delete()
        except Exception:
            pass

        trigger_desktop_sync_safe()

        log_activity(
            request,
            "DEVICE_LOGOUT_ALL",
            f"User '{request.user.username}' logged out {count} other system(s)."
        )

        msg = f"Successfully logged out {count} other active device(s)!" if count > 0 else "No other active devices found."
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({"status": "success", "message": msg, "logged_out_count": count})

        messages.success(request, msg)

    return redirect(request.META.get("HTTP_REFERER", "/"))


@login_required
def api_client_devices(request):
    """
    Returns active devices for the current logged-in client in JSON format.
    """
    sess_obj = getattr(request, "session", None)
    curr_session_key = str(getattr(sess_obj, "session_key", "") or (sess_obj.get("session_key", "") if hasattr(sess_obj, "get") else ""))[:40]
    curr_device_id = request.COOKIES.get("billing_device_id", "")
    devices = []
    for s in ActiveUserSession.objects.filter(user=request.user).order_by("-last_activity"):
        is_curr = False
        if curr_session_key and s.session_key == curr_session_key:
            is_curr = True
        elif curr_device_id and (curr_device_id[:12] in s.device_info or curr_device_id[:12] in s.session_key):
            is_curr = True

        devices.append({
            "id": s.id,
            "device_info": s.device_info,
            "ip_address": s.ip_address,
            "last_activity": s.last_activity.strftime("%d-%m-%Y %H:%M"),
            "is_current": is_curr,
            "is_desktop": "EXE" in s.device_info or "Desktop" in s.device_info or s.session_key.startswith("EXE-"),
        })

    profile = getattr(request.user, "profile", None)
    max_devices = profile.device_limit if (profile and profile.device_limit) else 5
    return JsonResponse({
        "status": "success",
        "devices": devices,
        "active_count": len(devices),
        "max_allowed": max_devices,
    })


@admin_required
def admin_revoke_registered_device(request, device_id):
    """
    Admin revokes an approved device slot to allow a new or replacement device.
    Frees up the device quota slot immediately and disconnects the client device.
    """
    if request.method == "POST":
        device = RegisteredDevice.objects.filter(pk=device_id).first()
        if not device:
            hw_id = request.POST.get("device_hw_id", "").strip()
            if hw_id:
                device = RegisteredDevice.objects.filter(device_id=hw_id).first()

        if not device:
            messages.warning(request, "Device slot already removed or not found.")
            return redirect("billing:admin_panel")

        u_name = device.user.username
        d_name = device.device_name
        d_id = device.device_id
        target_user = device.user

        # Mark device inactive & unverified so it cannot sync or reconnect
        device.is_active = False
        device.is_verified = False
        device.save(update_fields=["is_active", "is_verified"])

        # Disconnect active session only for this specific revoked device
        ActiveUserSession.objects.filter(session_key=f"EXE-{d_id}"[:40]).delete()
        ActiveUserSession.objects.filter(user=target_user, device_info__contains=d_id[:12]).delete()

        # Expire any web sessions matching this user and device
        try:
            from django.contrib.sessions.models import Session
            for s in ActiveUserSession.objects.filter(user=target_user):
                if (d_id[:12] in s.device_info) or (s.device_info == d_name):
                    Session.objects.filter(session_key=s.session_key).delete()
                    s.delete()
        except Exception:
            pass

        trigger_desktop_sync_safe()

        # Delete the device entry to free the slot
        device.delete()

        log_activity(
            request,
            "DEVICE_REVOKE",
            f"Admin revoked approved device '{d_name}' ({d_id[:12]}) for client '{u_name}'."
        )
        messages.success(request, f"Approved device '{d_name}' removed successfully. Slot is now free and client device has been logged out.")

    return redirect("billing:admin_panel")


@admin_required
def admin_approve_device_otp(request, device_id):
    """
    Admin one-click approval / acceptance of a pending client EXE device from the Admin Panel.
    Marks the device as verified, clears the OTP, activates it, and logs the action.
    """
    if request.method == "POST":
        device = RegisteredDevice.objects.filter(pk=device_id).first()
        if not device:
            messages.warning(request, "Device not found.")
            return redirect("billing:admin_panel")

        device.is_verified = True
        device.is_active = True
        otp_used = device.otp_code
        device.otp_code = ""
        device.save(update_fields=["is_verified", "is_active", "otp_code"])

        # Create or update active session in cloud DB so Admin can monitor and disconnect
        ActiveUserSession.objects.update_or_create(
            session_key=f"EXE-{device.device_id}"[:40],
            defaults={
                "user": device.user,
                "device_info": f"Desktop POS (EXE): {device.device_name} ({device.device_id[:12]})",
                "ip_address": device.ip_address,
                "last_activity": timezone.now(),
            }
        )

        log_activity(
            request,
            "DEVICE_VERIFY",
            f"Admin accepted and approved new device '{device.device_name}' ({device.device_id[:12]}) for client '{device.user.username}' (OTP: {otp_used})."
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Device '{device.device_name}' for client '{device.user.username}' has been accepted and activated!")

    return redirect("billing:admin_panel")


@admin_required
def admin_reject_device_otp(request, device_id):
    """
    Admin rejects and cancels a pending client EXE device activation request from the Admin Panel.
    Removes the device registration request and logs the rejection.
    """
    if request.method == "POST":
        device = RegisteredDevice.objects.filter(pk=device_id).first()
        if not device:
            messages.warning(request, "Device not found.")
            return redirect("billing:admin_panel")

        u_name = device.user.username
        d_name = device.device_name
        d_id = device.device_id
        otp_val = device.otp_code

        # Remove any lingering active session
        ActiveUserSession.objects.filter(session_key=f"EXE-{d_id}"[:40]).delete()
        device.delete()

        log_activity(
            request,
            "DEVICE_REJECT",
            f"Admin rejected device activation request for '{d_name}' ({d_id[:12]}) of client '{u_name}' (Cancelled OTP: {otp_val})."
        )
        trigger_desktop_sync_safe()
        messages.warning(request, f"Device activation request for '{d_name}' (Client: {u_name}) has been rejected.")

    return redirect("billing:admin_panel")


@admin_required
def admin_send_device_otp_email(request, device_id):
    """
    Manually triggers sending of 6-digit OTP to Admin Email ('mathan9361m@gmail.com')
    from the Website Admin Panel.
    """
    if request.method == "POST":
        device = RegisteredDevice.objects.filter(pk=device_id).first()
        if not device:
            messages.warning(request, "Device not found.")
            return redirect("billing:admin_panel")

        admin_otp_email = getattr(settings, "ADMIN_OTP_EMAIL", "mathan9361m@gmail.com")
        allowed, _, _ = RegisteredDevice.can_request_otp(device.user)
        if not allowed:
            messages.warning(
                request,
                f"Daily OTP limit reached (max 5 requests/day) for client '{device.user.username}'."
            )
            return redirect("billing:admin_panel")

        device.generate_otp(send_email=True)

        log_activity(
            request,
            "DEVICE_OTP",
            f"Admin triggered new OTP email dispatch to {admin_otp_email} for device '{device.device_name}' (Client: {device.user.username})."
        )
        messages.success(
            request,
            f"A fresh 6-Digit Verification OTP for '{device.device_name}' has been dispatched to {admin_otp_email}!"
        )

    return redirect("billing:admin_panel")



@admin_required
def admin_save_smtp_settings(request):
    """
    Connects/updates the Gmail SMTP App Password and OTP sender/receiver emails in .env
    without hardcoding credentials in Python source code.
    """
    if request.method == "POST":
        sender_email = request.POST.get("sender_email", "").strip() or "billingpos27@gmail.com"
        receiver_email = request.POST.get("receiver_email", "").strip() or "mathan9361m@gmail.com"
        raw_app_pw = request.POST.get("app_password", "").replace(" ", "").strip()
        action = request.POST.get("action", "save").strip()

        final_pw = raw_app_pw if raw_app_pw else getattr(settings, "EMAIL_HOST_PASSWORD", "")

        # Persist to backend/.env (and root .env when frozen)
        env_candidates = [Path(settings.BASE_DIR) / ".env"]
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            env_candidates.extend([exe_dir / "backend" / ".env", exe_dir / ".env"])
        else:
            env_candidates.append(Path(__file__).resolve().parent.parent / ".env")

        seen_paths = set()
        for env_path in env_candidates:
            try:
                resolved = str(env_path.resolve())
                if resolved in seen_paths or not env_path.parent.exists():
                    continue
                seen_paths.add(resolved)
                lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
                updates = {
                    "EMAIL_HOST_USER": sender_email,
                    "EMAIL_HOST_PASSWORD": final_pw,
                    "DEFAULT_FROM_EMAIL": f"MathanHub POS <{sender_email}>",
                    "ADMIN_OTP_EMAIL": receiver_email,
                }
                new_lines = []
                found_keys = set()
                for line in lines:
                    key = line.split("=", 1)[0].strip() if "=" in line and not line.strip().startswith("#") else ""
                    if key in updates:
                        new_lines.append(f"{key}={updates[key]}")
                        found_keys.add(key)
                    else:
                        new_lines.append(line)
                for k, v in updates.items():
                    if k not in found_keys:
                        new_lines.append(f"{k}={v}")
                env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            except Exception:
                pass

        settings.EMAIL_HOST_USER = sender_email
        settings.EMAIL_HOST_PASSWORD = final_pw
        settings.DEFAULT_FROM_EMAIL = f"MathanHub POS <{sender_email}>"
        settings.ADMIN_OTP_EMAIL = receiver_email

        if action == "test":
            if not final_pw:
                messages.error(request, "Please enter the 16-character Google App Password first before testing.")
            else:
                from .email_utils import send_otp_email
                ok = send_otp_email(
                    recipient_email=None,
                    otp_code="123456",
                    client_username=request.user.username,
                    device_name="SMTP Connection Test",
                    device_id="TEST-CONN",
                    ip_address=request.META.get("REMOTE_ADDR", "127.0.0.1"),
                    is_async=False,
                )
                if ok:
                    messages.success(request, f"SMTP Connected! Test OTP email sent from {sender_email} to {receiver_email}.")
                else:
                    messages.error(request, f"SMTP connection failed for {sender_email}. Please verify your 16-character Google App Password.")
        else:
            messages.success(request, f"OTP Email settings saved ({sender_email} -> {receiver_email}).")

    return redirect("/admin-panel/#devices-pane")


@admin_required
def admin_update_device_limit(request, user_id):
    """
    Admin quickly increases, decreases, or sets the allowed device quota for a client.
    Instantly updates UserProfile.device_limit and synchronizes to client desktop terminals.
    """
    user = User.objects.filter(pk=user_id).first()
    if not user:
        u_name = request.POST.get("username", "").strip()
        if u_name:
            user = User.objects.filter(username=u_name).first()

    if not user:
        messages.warning(request, "User account not found.")
        return redirect("billing:admin_panel")

    profile, _ = UserProfile.objects.get_or_create(user=user)

    if request.method == "POST":
        action = request.POST.get("action", "").strip()
        custom_limit = request.POST.get("device_limit", "").strip()
        current_limit = profile.device_limit or 5

        if action == "increase":
            new_limit = min(50, current_limit + 1)
        elif action == "decrease":
            new_limit = max(1, current_limit - 1)
        elif custom_limit:
            try:
                new_limit = max(1, min(50, int(custom_limit)))
            except Exception:
                new_limit = current_limit
        else:
            new_limit = current_limit

        profile.device_limit = new_limit
        profile.save(update_fields=["device_limit"])

        log_activity(
            request,
            "DEVICE_LIMIT_UPDATE",
            f"Admin '{request.user.username}' updated device limit for '{user.username}' from {current_limit} to {new_limit} devices."
        )

        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({
                "status": "success",
                "device_limit": new_limit,
                "message": f"Device limit updated to {new_limit} devices for '{user.username}'."
            })

        messages.success(request, f"Device limit for '{user.username}' updated to {new_limit} devices!")

        messages.success(request, f"Device limit for client '{user.username}' updated to {new_limit} devices!")

    return redirect("billing:admin_panel")


@admin_required
def admin_change_credentials(request):
    """
    Allows the logged-in administrator to securely update their username and password.
    Hashes passwords using Django's secure PBKDF2/SHA256 password hasher.
    Never stores plain text passwords in the database.
    """
    if request.method == "POST":
        new_username = request.POST.get("admin_username", "").strip()
        new_password = request.POST.get("new_password", "").strip()
        confirm_password = request.POST.get("confirm_password", "").strip()

        admin_user = request.user

        if new_username and new_username != admin_user.username:
            if User.objects.filter(username=new_username).exclude(pk=admin_user.pk).exists():
                messages.error(request, f"Username '{new_username}' is already in use by another account.")
                return redirect("billing:admin_panel")
            old_name = admin_user.username
            admin_user.username = new_username
            log_activity(
                request,
                "ADMIN_SECURITY",
                f"Administrator username updated from '{old_name}' to '{new_username}'"
            )

        if new_password:
            if len(new_password) < 6:
                messages.error(request, "New password must be at least 6 characters long.")
                return redirect("billing:admin_panel")
            if new_password != confirm_password:
                messages.error(request, "New password and confirmation password do not match.")
                return redirect("billing:admin_panel")

            admin_user.set_password(new_password)
            log_activity(
                request,
                "ADMIN_SECURITY",
                f"Administrator password changed securely for user '{admin_user.username}'"
            )

        admin_user.save()

        # Update session auth hash so the admin stays logged in after password change
        from django.contrib.auth import update_session_auth_hash
        update_session_auth_hash(request, admin_user)

        # Clear any plain text initial_password field
        prof, _ = UserProfile.objects.get_or_create(user=admin_user)
        prof.initial_password = ""
        prof.save(update_fields=["initial_password"])

        messages.success(request, f"Administrator credentials updated successfully! Username: {admin_user.username}")

    return redirect("billing:admin_panel")


@admin_required
def admin_user_password_change(request, user_id):
    """
    Admin resets or updates a user's password.
    Securely hashes password; never stores plain text in database.
    """
    user = get_object_or_404(User, pk=user_id)

    if request.method == "POST":
        new_password = request.POST.get("new_password", "")
        new_password_confirm = request.POST.get("new_password_confirm", "")

        if not new_password:
            messages.error(request, "Password cannot be empty.")
            return redirect("billing:admin_panel")

        if new_password != new_password_confirm:
            messages.error(request, "New passwords do not match.")
            return redirect("billing:admin_panel")

        user.set_password(new_password)
        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.initial_password = ""  # Never store plain text passwords
        profile.save(update_fields=["initial_password"])

        log_activity(
            request,
            "PASSWORD_CHANGE",
            f"Admin reset/changed password for user '{user.username}'"
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Password for user '{user.username}' changed successfully!")

    return redirect("billing:admin_panel")


@admin_required
def admin_wipe_client_database(request, client_id):
    """
    Admin wipes all database records (Invoices, Customers, Products, Purchases, Branches)
    for a specific client account, without deleting their user login credentials.
    """
    if request.method == "POST":
        target_client = get_object_or_404(User, pk=client_id)
        if target_client.is_superuser or (hasattr(target_client, "profile") and target_client.profile.role == "admin"):
            messages.error(request, "Security violation: Cannot wipe administrator data.")
            return redirect("billing:admin_panel")

        u_name = target_client.username
        inv_count = Invoice.objects.filter(client=target_client).count()
        cust_count = Customer.objects.filter(client=target_client).count()
        prod_count = Product.objects.filter(client=target_client).count()

        Invoice.objects.filter(client=target_client).delete()
        Customer.objects.filter(client=target_client).delete()
        Product.objects.filter(client=target_client).delete()
        Purchase.objects.filter(client=target_client).delete()
        Branch.objects.filter(client=target_client).delete()

        log_activity(
            request,
            "DATA_CLEANUP",
            f"Admin '{request.user.username}' wiped database for client '{u_name}': {inv_count} bills, {cust_count} customers, {prod_count} products deleted."
        )
        messages.success(
            request,
            f"Successfully wiped database for client '{u_name}'! ({inv_count} bills, {cust_count} customers, {prod_count} products cleared)."
        )

    return redirect("billing:admin_panel")


def client_delete_data(request):
    """
    Shop Data Deletion & Cleanup Tool:
    Allows deleting:
    1. Particular Date (single_date): Delete all bills issued on a specific single date
    2. Date to Date Range (date_range): Delete all bills between start_date and end_date
    3. Particular Customer (customer): Delete bills for customer or customer + all bills
    4. All Invoices (all_invoices): Delete all store bills & reset dashboard sales to 0
    5. Full Store Reset (wipe_all): Purge all bills and all customers
    Automatically restores inventory stock and propagates deletions to the desktop app.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")

    redirect_url = request.POST.get("next_url") or request.META.get("HTTP_REFERER") or "billing:dashboard"

    if request.method == "POST":
        delete_type = request.POST.get("delete_type", "").strip()
        c_filter = get_client_filter(request)
        user_name = request.user.username

        def _restore_and_delete_invoices(qs):
            now = timezone.now()
            count = 0
            for inv in qs.filter(is_deleted=False).prefetch_related("items"):
                for item in inv.items.all():
                    if item.product:
                        Product.objects.filter(pk=item.product.id).update(
                            stock_quantity=F("stock_quantity") + item.quantity
                        )
                inv.is_deleted = True
                inv.deleted_at = now
                inv.save(update_fields=["is_deleted", "deleted_at"])
                count += 1
            return count

        if delete_type == "single_date":
            single_date_str = request.POST.get("single_date", "").strip()
            if not single_date_str:
                messages.error(request, "Please choose a specific date to delete records.")
                return redirect(redirect_url)

            try:
                target_date = datetime.strptime(single_date_str, "%Y-%m-%d").date()
            except Exception as e:
                messages.error(request, f"Invalid date format: {e}")
                return redirect(redirect_url)

            s_dt, e_dt = get_date_bounds(target_date)
            invoices = Invoice.objects.filter(c_filter, created_at__gte=s_dt, created_at__lte=e_dt)
            inv_count = _restore_and_delete_invoices(invoices)

            log_activity(
                request,
                "DATA_CLEANUP",
                f"User '{user_name}' deleted {inv_count} invoice(s) for specific date {single_date_str}. Stock restored."
            )
            messages.success(request, f"Successfully deleted {inv_count} invoice(s) for date {single_date_str}. Inventory stock restored.")

        elif delete_type == "date_range":
            start_date_str = request.POST.get("start_date", "").strip()
            end_date_str = request.POST.get("end_date", "").strip()

            if not start_date_str or not end_date_str:
                messages.error(request, "Please specify both Start Date and End Date.")
                return redirect(redirect_url)

            try:
                start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
                end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()
            except Exception as e:
                messages.error(request, f"Invalid date format: {e}")
                return redirect(redirect_url)

            if start_date > end_date:
                messages.error(request, "Start date cannot be after end date.")
                return redirect(redirect_url)

            s_dt, e_dt = get_date_bounds(start_date, end_date)
            invoices = Invoice.objects.filter(
                c_filter,
                created_at__gte=s_dt,
                created_at__lte=e_dt
            )
            inv_count = _restore_and_delete_invoices(invoices)

            log_activity(
                request,
                "DATA_CLEANUP",
                f"User '{user_name}' deleted {inv_count} invoice(s) between {start_date_str} and {end_date_str}. Stock restored."
            )
            messages.success(request, f"Successfully deleted {inv_count} invoice(s) from {start_date_str} to {end_date_str}. Stock restored.")

        elif delete_type == "customer":
            customer_id = request.POST.get("customer_id", "").strip()
            delete_customer_profile = request.POST.get("delete_customer_profile") == "1"

            if not customer_id:
                messages.error(request, "Please select a customer to delete data.")
                return redirect(redirect_url)

            customer = Customer.objects.filter(c_filter, pk=customer_id).first()
            if not customer:
                messages.error(request, "Customer not found or unauthorized.")
                return redirect(redirect_url)

            cust_name = customer.name
            invoices = Invoice.objects.filter(c_filter, customer=customer)
            inv_count = _restore_and_delete_invoices(invoices)

            if delete_customer_profile:
                customer.is_deleted = True
                customer.deleted_at = timezone.now()
                customer.save(update_fields=["is_deleted", "deleted_at", "updated_at"])
                log_activity(
                    request,
                    "RECYCLE_BIN_DELETE",
                    f"User '{user_name}' moved customer '{cust_name}' and all {inv_count} associated invoice(s) to Recycle Bin (3-day recovery)."
                )
                messages.success(request, f"Customer '{cust_name}' and {inv_count} invoice(s) moved to Recycle Bin (3-day recovery).")
            else:
                log_activity(
                    request,
                    "RECYCLE_BIN_DELETE",
                    f"User '{user_name}' moved {inv_count} invoice(s) for customer '{cust_name}' to Recycle Bin. Pending balance cleared."
                )
                messages.success(request, f"Successfully moved {inv_count} bill(s) for '{cust_name}' to Recycle Bin. Customer balance reset to ₹0.00.")

        elif delete_type == "all_invoices":
            invoices = Invoice.objects.filter(c_filter, is_deleted=False)
            inv_count = _restore_and_delete_invoices(invoices)
            log_activity(
                request,
                "RECYCLE_BIN_DELETE",
                f"User '{user_name}' moved all {inv_count} store invoices to Recycle Bin (3-day recovery). Stock restored."
            )
            messages.success(request, f"Successfully moved {inv_count} store invoices to Recycle Bin (3-day recovery). Dashboard and sales reset to ₹0.00.")

        elif delete_type == "wipe_all":
            invoices = Invoice.objects.filter(c_filter, is_deleted=False)
            inv_count = _restore_and_delete_invoices(invoices)
            customers = Customer.objects.filter(c_filter, is_deleted=False)
            cust_count = customers.count()
            customers.update(is_deleted=True, deleted_at=timezone.now())
            log_activity(
                request,
                "RECYCLE_BIN_DELETE",
                f"User '{user_name}' moved {inv_count} invoices and {cust_count} customers to Recycle Bin (3-day recovery)."
            )
            messages.success(request, f"Moved {inv_count} invoices and {cust_count} customers to Recycle Bin (Recoverable for 3 days).")

        else:
            messages.error(request, "Invalid delete action specified.")

    return redirect(redirect_url)


@admin_required
def admin_export_activity_log_txt(request):
    """
    Exports the cloud database activity log as a clean, formatted TXT file.
    The primary store is the database; this serves on-demand text download for audits.
    """
    logs = ActivityLog.objects.order_by("-created_at")

    lines = []
    lines.append("=" * 105)
    lines.append("SMART BILLING POS - CLOUD AUDIT & ACTIVITY LOG REPORT")
    lines.append("=" * 105)
    lines.append(f"Exported At : {timezone.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")
    lines.append(f"Exported By : {request.user.username} ({request.user.get_full_name() or 'Administrator'})")
    lines.append(f"Total Logs  : {logs.count()}")
    lines.append("=" * 105)
    lines.append("")
    lines.append(f"{'TIMESTAMP':<20} | {'ACTION':<18} | {'USERNAME':<15} | {'IP ADDRESS':<16} | {'DETAILS'}")
    lines.append("-" * 105)

    for item in logs:
        ts = item.created_at.strftime("%Y-%m-%d %H:%M:%S")
        act = (item.action_type or "")[:18]
        uname = (item.username or "anonymous")[:15]
        ip = (item.ip_address or "-")[:16]
        desc = item.description or ""
        lines.append(f"{ts:<20} | {act:<18} | {uname:<15} | {ip:<16} | {desc}")

    lines.append("-" * 105)
    lines.append("END OF LOG REPORT")
    lines.append("=" * 105)

    content = "\r\n".join(lines)
    response = HttpResponse(content, content_type="text/plain; charset=utf-8")
    now_str = timezone.now().strftime("%Y%m%d_%H%M%S")
    response["Content-Disposition"] = f'attachment; filename="SmartBillingPOS_Activity_Log_{now_str}.txt"'

    log_activity(request, "LOG_EXPORT", f"Exported {logs.count()} activity log entries to TXT file")
    return response


# ==========================================
# CUSTOMER STATEMENTS (Date Range & Ledger)
# ==========================================

def get_customer_statement_data(customer, start_date, end_date):
    """
    Builds the financial statement ledger for a customer in a date range:
    - Calculates Opening Balance before start_date
    - Aggregates Invoices and PaymentRecords during the period
    - Computes running balances and Net Pending Due
    """
    cust_query = Q(customer=customer)
    if customer.phone:
        cust_query |= Q(customer_phone=customer.phone)

    start_dt, end_dt = get_date_bounds(start_date, end_date)

    # 1. Opening Balance prior to start_date
    prior_invoices = Invoice.objects.filter(cust_query, is_deleted=False, created_at__lt=start_dt)
    prior_billed = prior_invoices.aggregate(Sum("grand_total"))["grand_total__sum"] or Decimal("0.00")
    prior_paid = prior_invoices.aggregate(Sum("paid_amount"))["paid_amount__sum"] or Decimal("0.00")
    opening_balance = max(Decimal("0.00"), prior_billed - prior_paid)

    # 2. Invoices in date range
    range_invoices = Invoice.objects.filter(
        cust_query,
        is_deleted=False,
        created_at__gte=start_dt,
        created_at__lte=end_dt
    ).prefetch_related("items").order_by("created_at")

    # 3. Payments in date range
    range_payments = PaymentRecord.objects.filter(
        invoice__in=Invoice.objects.filter(cust_query, is_deleted=False),
        created_at__gte=start_dt,
        created_at__lte=end_dt
    ).select_related("invoice").order_by("created_at")

    # 4. Merge into chronological ledger
    events = []
    for inv in range_invoices:
        events.append({
            "date": inv.created_at,
            "type": "INVOICE",
            "ref": inv.invoice_number,
            "details": f"Bill ({inv.items.count()} items)",
            "debit": inv.grand_total,
            "credit": Decimal("0.00"),
        })

    for pay in range_payments:
        events.append({
            "date": pay.created_at,
            "type": "PAYMENT",
            "ref": pay.invoice.invoice_number if pay.invoice else "Direct Payment",
            "details": f"{pay.payment_method} {pay.notes or ''}".strip(),
            "debit": Decimal("0.00"),
            "credit": pay.amount,
        })

    events.sort(key=lambda x: x["date"])

    transactions = []
    total_billed = Decimal("0.00")
    total_paid = Decimal("0.00")
    running_balance = opening_balance

    for ev in events:
        total_billed += ev["debit"]
        total_paid += ev["credit"]
        running_balance += (ev["debit"] - ev["credit"])
        ev["balance"] = max(Decimal("0.00"), running_balance)
        transactions.append(ev)

    summary = {
        "opening_balance": opening_balance,
        "total_billed": total_billed,
        "total_paid": total_paid,
        "net_pending": max(Decimal("0.00"), running_balance),
        "invoice_count": range_invoices.count(),
    }
    return transactions, summary


def customer_statement_view(request, customer_id):
    """
    Renders customer account statement for selected date range (or default last 45 days)
    """
    c_filter = get_client_filter(request)
    customer = get_object_or_404(Customer.objects.filter(c_filter, is_deleted=False), pk=customer_id)
    today = timezone.now().date()
    default_start = today - timedelta(days=45)

    start_str = request.GET.get("start_date", "").strip()
    end_str = request.GET.get("end_date", "").strip()

    try:
        start_date = datetime.strptime(start_str, "%Y-%m-%d").date() if start_str else default_start
    except Exception:
        start_date = default_start

    try:
        end_date = datetime.strptime(end_str, "%Y-%m-%d").date() if end_str else today
    except Exception:
        end_date = today

    transactions, summary = get_customer_statement_data(customer, start_date, end_date)
    company = CompanySettings.get_settings()

    return render(request, "billing/customer_statement.html", {
        "customer": customer,
        "start_date": start_date.strftime("%Y-%m-%d"),
        "end_date": end_date.strftime("%Y-%m-%d"),
        "transactions": transactions,
        "summary": summary,
        "company": company,
    })


def customer_statement_pdf(request, customer_id):
    """
    Generates and downloads the Customer Account Statement as PDF
    """
    c_filter = get_client_filter(request)
    customer = get_object_or_404(Customer.objects.filter(c_filter, is_deleted=False), pk=customer_id)
    today = timezone.now().date()
    default_start = today - timedelta(days=45)

    start_str = request.GET.get("start_date", "").strip()
    end_str = request.GET.get("end_date", "").strip()

    try:
        start_date = datetime.strptime(start_str, "%Y-%m-%d").date() if start_str else default_start
    except Exception:
        start_date = default_start

    try:
        end_date = datetime.strptime(end_str, "%Y-%m-%d").date() if end_str else today
    except Exception:
        end_date = today

    transactions, summary = get_customer_statement_data(customer, start_date, end_date)
    pdf_bytes = generate_statement_pdf(customer, start_date, end_date, transactions, summary)

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    safe_name = "".join(c for c in customer.name if c.isalnum() or c in (" ", "_")).strip().replace(" ", "_")
    filename = f"Statement_{safe_name}_{start_date}_{end_date}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# ==========================================
# COMPANY PROFILE & 45-DAY DATA RETENTION
# ==========================================

@admin_required
def company_settings_update(request):
    """
    Admin updates Company Profile, Address, Contact, Logo and Watermark images.
    Converts image uploads to Base64 so they work offline and in standalone EXE seamlessly.
    """
    if request.method == "POST":
        company = CompanySettings.get_settings()
        company.company_name = request.POST.get("company_name", company.company_name).strip() or company.company_name
        company.address = request.POST.get("address", company.address).strip()
        company.phone = request.POST.get("phone", company.phone).strip()
        company.email = request.POST.get("email", company.email).strip()
        company.gst_number = request.POST.get("gst_number", company.gst_number).strip()
        try:
            company.auto_delete_days = int(request.POST.get("auto_delete_days", company.auto_delete_days or 45))
        except Exception:
            company.auto_delete_days = 45

        # Handle Logo File Upload -> Convert to portable Base64 Data URL
        logo_file = request.FILES.get("logo_file")
        if logo_file:
            content_type = logo_file.content_type or "image/png"
            b64_data = base64.b64encode(logo_file.read()).decode("utf-8")
            company.logo_base64 = f"data:{content_type};base64,{b64_data}"

        # Handle Watermark File Upload -> Convert to portable Base64 Data URL
        watermark_file = request.FILES.get("watermark_file")
        if watermark_file:
            content_type = watermark_file.content_type or "image/png"
            b64_data = base64.b64encode(watermark_file.read()).decode("utf-8")
            company.watermark_base64 = f"data:{content_type};base64,{b64_data}"

        company.save()

        log_activity(
            request,
            "COMPANY_UPDATE",
            f"Updated Company Profile & Branding: '{company.company_name}', Logo: {'Uploaded' if company.logo_base64 else 'Default'}, Watermark: {'Uploaded' if company.watermark_base64 else 'Default'}"
        )
        messages.success(request, f"Company branding & receipt profile updated successfully!")

    return redirect("billing:admin_panel")


@admin_required
def admin_lock_client_login(request):
    """
    Admin sets or clears the Single-Client Login Lock.
    When locked to a client username, only that client (and Admin) can log in.
    """
    if request.method == "POST":
        locked_username = request.POST.get("locked_client_username", "").strip()
        company = CompanySettings.get_settings()
        if locked_username:
            target_user = User.objects.filter(username=locked_username, is_active=True).first()
            if not target_user:
                messages.error(request, f"Client account '{locked_username}' not found.")
                return redirect("billing:admin_panel")
            company.locked_client_username = target_user.username
            company.save(update_fields=["locked_client_username", "updated_at"])
            log_activity(
                request,
                "CLIENT_LOGIN_LOCK",
                f"Admin locked software login exclusively to client '{target_user.username}'."
            )
            messages.success(
                request,
                f"Login Locked: Only client '{target_user.username}' (and Admin) can now log in."
            )
        else:
            company.locked_client_username = ""
            company.save(update_fields=["locked_client_username", "updated_at"])
            log_activity(
                request,
                "CLIENT_LOGIN_LOCK",
                "Admin unlocked software login (all active clients can now log in)."
            )
            messages.success(request, "Login Unlocked: All active client accounts can now log in.")
    return redirect("billing:admin_panel")


@admin_required
def run_45day_purge(request):
    """
    Admin triggers 45-day automatic customer data cleanup.
    """
    company = CompanySettings.get_settings()
    days = company.auto_delete_days or 45
    purged_count = purge_old_customer_data(days=days)
    log_activity(request, "DATA_CLEANUP", f"Admin triggered manual {days}-day data purge. Cleaned {purged_count} records.")
    messages.success(request, f"45-Day Cleanup complete: Purged {purged_count} old customer invoice records created more than {days} days ago.")
    return redirect("billing:admin_panel")


# ==========================================
# STOCK MANAGEMENT (Real-time Stock, Inward, Adjustment, Audit Ledger)
# ==========================================

def stock_management(request):
    """
    Stock Management section:
    - Real-time stock levels of all products
    - Inward Restock form
    - Manual stock adjustments
    - Audit ledger of all stock changes (sales, restocks, manual adjustments)
    - Low stock alerts
    - Export inventory to CSV
    """
    c_filter = get_client_filter(request)
    search = request.GET.get("search", "").strip()
    category = request.GET.get("category", "").strip()
    stock_status = request.GET.get("status", "").strip()

    products_qs = Product.objects.filter(c_filter, is_active=True, is_deleted=False).order_by("name_tamil", "name")

    if search:
        products_qs = products_qs.filter(
            Q(name_tamil__icontains=search) |
            Q(name__icontains=search) |
            Q(sku__icontains=search)
        )
    if category:
        products_qs = products_qs.filter(category=category)
    if stock_status == "low":
        products_qs = products_qs.filter(stock_quantity__lte=5, stock_quantity__gt=0)
    elif stock_status == "out":
        products_qs = products_qs.filter(stock_quantity__lte=0)
    elif stock_status == "ok":
        products_qs = products_qs.filter(stock_quantity__gt=5)

    all_active = Product.objects.filter(c_filter, is_active=True, is_deleted=False)
    total_sku_count = all_active.count()
    low_stock_count = all_active.filter(stock_quantity__lte=5, stock_quantity__gt=0).count()
    out_of_stock_count = all_active.filter(stock_quantity__lte=0).count()

    total_inventory_value = all_active.aggregate(
        val=Sum(F("cost_price") * F("stock_quantity"))
    )["val"] or Decimal("0.00")

    stock_logs = StockLog.objects.filter(product__in=all_active).select_related("product", "invoice").order_by("-created_at")[:100]
    categories = Product.objects.filter(c_filter, is_active=True, is_deleted=False).values_list("category", flat=True).distinct()

    return render(request, "billing/stock_management.html", {
        "products": products_qs,
        "total_sku_count": total_sku_count,
        "low_stock_count": low_stock_count,
        "out_of_stock_count": out_of_stock_count,
        "total_inventory_value": total_inventory_value,
        "stock_logs": stock_logs,
        "categories": categories,
        "search": search,
        "selected_category": category,
        "stock_status": stock_status,
        "all_products": all_active.order_by("name_tamil", "name"),
        "suppliers": Supplier.objects.filter(c_filter, is_deleted=False).order_by("company_name"),
    })


def stock_add_inward(request):
    """
    Adds inward stock / restock for a product with full Buyer / Supplier details.
    Updates stock_quantity, records Purchase and StockLog with Supplier, Invoice No, and Purchase Date.
    """
    if request.method == "POST":
        c_filter = get_client_filter(request)
        client_u = get_client_user(request)
        product_id = request.POST.get("product_id")
        qty_str = request.POST.get("quantity", "0").strip()
        cost_str = request.POST.get("cost_price", "").strip()
        notes = request.POST.get("notes", "").strip()

        # Buyer / Supplier details
        supplier_id = request.POST.get("supplier_id", "").strip()
        company_name = (
            request.POST.get("supplier_company_name", "").strip()
            or request.POST.get("company_name", "").strip()
            or request.POST.get("supplier_name", "").strip()
        )
        contact_person = request.POST.get("contact_person", "").strip()
        gstin = request.POST.get("gstin", "").strip().upper()
        mobile = request.POST.get("mobile", "").strip()
        email = request.POST.get("email", "").strip()
        billing_address = request.POST.get("billing_address", "").strip()
        state = request.POST.get("state", "Tamil Nadu").strip() or "Tamil Nadu"
        state_code = request.POST.get("state_code", "33").strip() or "33"
        supplier_invoice_no = request.POST.get("supplier_invoice_no", "").strip() or request.POST.get("invoice_number", "").strip()
        purchase_date_str = request.POST.get("purchase_date", "").strip()

        purchase_date = timezone.now().date()
        if purchase_date_str:
            try:
                from datetime import datetime
                purchase_date = datetime.strptime(purchase_date_str, "%Y-%m-%d").date()
            except Exception:
                pass

        try:
            qty = parse_decimal(qty_str, "0")
            if qty <= 0:
                messages.error(request, "Inward quantity must be greater than zero.")
                return redirect("billing:stock_management")

            product = get_object_or_404(Product.objects.filter(c_filter, is_deleted=False), pk=product_id)
            old_qty = product.stock_quantity
            new_qty = old_qty + qty
            product.stock_quantity = new_qty

            if cost_str:
                new_cost = parse_decimal(cost_str, str(product.cost_price))
                if new_cost > 0:
                    product.cost_price = new_cost

            product.save()

            # Associate or create Supplier
            supplier_obj = None
            if supplier_id and supplier_id.isdigit():
                supplier_obj = Supplier.objects.filter(c_filter, is_deleted=False, pk=int(supplier_id)).first()
            if not supplier_obj and company_name:
                supplier_obj = Supplier.objects.filter(c_filter, is_deleted=False, company_name__iexact=company_name).first()
                if not supplier_obj:
                    supplier_obj = Supplier.objects.create(
                        client=client_u,
                        company_name=company_name,
                        contact_person=contact_person,
                        gstin=gstin,
                        mobile=mobile,
                        email=email,
                        billing_address=billing_address,
                        state=state,
                        state_code=state_code,
                    )

            final_supplier_name = supplier_obj.company_name if supplier_obj else (company_name or "Stock Inward")

            StockLog.objects.create(
                product=product,
                change_type="RESTOCK",
                quantity_change=qty,
                previous_quantity=old_qty,
                new_quantity=new_qty,
                supplier=supplier_obj,
                supplier_name=final_supplier_name,
                supplier_invoice_no=supplier_invoice_no,
                notes=f"Supplier: {final_supplier_name}. Inv #{supplier_invoice_no or 'N/A'}. {notes}".strip(),
                created_by=request.user.username if request.user.is_authenticated else "Staff",
            )

            p_count = Purchase.objects.count() + 1
            Purchase.objects.create(
                purchase_number=f"PO-{timezone.now().strftime('%Y%m%d')}-{p_count:04d}",
                client=client_u,
                supplier=supplier_obj,
                supplier_name=final_supplier_name,
                supplier_company_name=supplier_obj.company_name if supplier_obj else company_name,
                contact_person=supplier_obj.contact_person if supplier_obj else contact_person,
                gstin=supplier_obj.gstin if supplier_obj else gstin,
                mobile=supplier_obj.mobile if supplier_obj else mobile,
                email=supplier_obj.email if supplier_obj else email,
                billing_address=supplier_obj.billing_address if supplier_obj else billing_address,
                state=supplier_obj.state if supplier_obj else state,
                state_code=supplier_obj.state_code if supplier_obj else state_code,
                invoice_number=supplier_invoice_no,
                purchase_date=purchase_date,
                total_amount=product.cost_price * qty if product.cost_price > 0 else Decimal("0.00"),
                payment_status="Paid",
                notes=f"Inward restock of {product.display_name} ({qty} {product.unit}) - Inv #{supplier_invoice_no or 'N/A'}",
            )

            log_activity(
                request,
                "STOCK_ADD",
                f"Added {qty} {product.unit} to '{product.display_name}'. Stock: {old_qty} -> {new_qty}. Supplier: {final_supplier_name} (Inv: {supplier_invoice_no or 'N/A'})"
            )

            messages.success(request, f"Added {qty} {product.unit} to '{product.display_name}'! New stock: {new_qty} {product.unit}")
        except Exception as e:
            messages.error(request, f"Error adding stock: {str(e)}")

    return redirect("billing:stock_management")


def stock_adjust_quantity(request, product_id):
    """
    Manually modifies or adjusts stock quantity for a product.
    Supports set, add, or subtract.
    """
    c_filter = get_client_filter(request)
    product = get_object_or_404(Product.objects.filter(c_filter, is_deleted=False), pk=product_id)

    if request.method == "POST":
        action = request.POST.get("adjustment_type", "set")
        val_str = request.POST.get("quantity", "0").strip()
        reason = request.POST.get("reason", "").strip()

        try:
            val = parse_decimal(val_str, "0")
            old_qty = product.stock_quantity

            if action == "set":
                new_qty = max(Decimal("0.00"), val)
                change = new_qty - old_qty
            elif action == "add":
                change = val
                new_qty = old_qty + change
            elif action == "subtract":
                change = -val
                new_qty = max(Decimal("0.00"), old_qty + change)
            else:
                new_qty = val
                change = new_qty - old_qty

            product.stock_quantity = new_qty
            product.save(update_fields=["stock_quantity", "updated_at"])

            StockLog.objects.create(
                product=product,
                change_type="MANUAL_ADJUSTMENT",
                quantity_change=change,
                previous_quantity=old_qty,
                new_quantity=new_qty,
                notes=f"Adjustment ({action}): {reason or 'Physical stock count verified'}",
                created_by=request.user.username if request.user.is_authenticated else "Staff",
            )

            log_activity(
                request,
                "STOCK_UPDATE",
                f"Adjusted stock for '{product.display_name}': {old_qty} -> {new_qty} ({change:+}). Reason: {reason or 'N/A'}"
            )

            messages.success(request, f"Stock for '{product.display_name}' updated to {new_qty} {product.unit}!")
        except Exception as e:
            messages.error(request, f"Error adjusting stock: {str(e)}")

    return redirect("billing:stock_management")


def stock_export_csv(request):
    """Exports active inventory list as a CSV file"""
    c_filter = get_client_filter(request)
    products = Product.objects.filter(c_filter, is_active=True, is_deleted=False).order_by("name_tamil", "name")

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    now_str = timezone.now().strftime("%Y%m%d_%H%M%S")
    response["Content-Disposition"] = f'attachment; filename="SmartBilling_Stock_Inventory_{now_str}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow([
        "Product SKU", "Tamil Name", "English Name", "Category",
        "Unit", "Selling Price (INR)", "Purchase Cost (INR)",
        "Stock Quantity", "Total Stock Value (INR)", "Status"
    ])

    for p in products:
        status = "Out of Stock" if p.stock_quantity <= 0 else ("Low Stock" if p.stock_quantity <= 5 else "In Stock")
        stock_val = (p.cost_price * p.stock_quantity).quantize(Decimal("0.01"))
        writer.writerow([
            p.sku,
            p.name_tamil,
            p.name,
            p.category,
            p.unit,
            f"{p.price:.2f}",
            f"{p.cost_price:.2f}",
            f"{p.stock_quantity:.2f}",
            f"{stock_val:.2f}",
            status
        ])

    return response


# ==========================================
# BUYER / SUPPLIER DETAILS MANAGEMENT
# ==========================================

def _get_supplier_report_data(request):
    """
    Shared helper for Supplier Directory, Product Buy & GST Report, and CSV/PDF exports.
    Computes total spend from both Purchase orders and linked Products (cost_price * stock_quantity),
    filtered optionally by supplier_id, start_date, end_date, and search.
    """
    c_filter = get_client_filter(request)
    search = request.GET.get("search", "").strip()
    supplier_id_str = request.GET.get("supplier_id", "").strip()
    start_date_str = request.GET.get("start_date", "").strip()
    end_date_str = request.GET.get("end_date", "").strip()

    from datetime import datetime
    start_date = None
    end_date = None
    if start_date_str:
        try:
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
        except ValueError:
            pass
    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()
        except ValueError:
            pass

    all_suppliers_qs = Supplier.objects.filter(c_filter, is_deleted=False).order_by("company_name")
    suppliers_qs = all_suppliers_qs
    if search:
        suppliers_qs = suppliers_qs.filter(
            Q(company_name__icontains=search) |
            Q(contact_person__icontains=search) |
            Q(gstin__icontains=search) |
            Q(mobile__icontains=search) |
            Q(email__icontains=search) |
            Q(state__icontains=search) |
            Q(billing_address__icontains=search)
        )

    selected_supplier = None
    if supplier_id_str and supplier_id_str.isdigit():
        selected_supplier = all_suppliers_qs.filter(pk=int(supplier_id_str)).first()

    # Build per-supplier spend and buy rows
    buy_rows = []
    total_purchases_spend = Decimal("0.00")
    total_purchases_count = 0

    suppliers_list = list(suppliers_qs)
    for s in suppliers_list:
        purch_qs = Purchase.objects.filter(c_filter, supplier=s, is_deleted=False)
        prod_qs = Product.objects.filter(c_filter, supplier=s, is_deleted=False)
        if start_date:
            purch_qs = purch_qs.filter(purchase_date__gte=start_date)
            prod_qs = prod_qs.filter(created_at__date__gte=start_date)
        if end_date:
            purch_qs = purch_qs.filter(purchase_date__lte=end_date)
            prod_qs = prod_qs.filter(created_at__date__lte=end_date)

        purch_cnt = purch_qs.count()
        purch_sum = purch_qs.aggregate(Sum("total_amount"))["total_amount__sum"] or Decimal("0.00")

        prod_list = list(prod_qs)
        prod_spend = sum(
            (Decimal(str(p.cost_price or 0)) * Decimal(str(p.stock_quantity or 0))).quantize(Decimal("0.01"))
            for p in prod_list
        )
        # Use Purchase total if purchases recorded, else fallback to linked product cost*stock
        s_spend = purch_sum if purch_sum > Decimal("0.00") else prod_spend
        s.purchases_count = purch_cnt
        s.products_count = len(prod_list)
        s.total_spend = s_spend

        total_purchases_count += purch_cnt
        total_purchases_spend += s_spend

        # Collect detailed buy & GST rows for selected supplier (or all suppliers if none selected)
        if selected_supplier is None or selected_supplier.id == s.id:
            if purch_cnt > 0:
                for p_ord in purch_qs.order_by("-purchase_date", "-created_at"):
                    amt = Decimal(str(p_ord.total_amount or 0)).quantize(Decimal("0.01"))
                    buy_rows.append({
                        "supplier_name": s.company_name,
                        "supplier_gst": s.gstin or "-",
                        "product_name": f"Purchase #{p_ord.purchase_number}" + (f" ({p_ord.notes})" if p_ord.notes else ""),
                        "hsn_code": "-",
                        "unit": "Order",
                        "qty": Decimal("1"),
                        "buy_rate": amt,
                        "taxable_value": amt,
                        "tax_percent": Decimal("0.00"),
                        "cgst": Decimal("0.00"),
                        "sgst": Decimal("0.00"),
                        "gst_amount": Decimal("0.00"),
                        "total_amount": amt,
                        "date": p_ord.purchase_date.strftime("%Y-%m-%d") if p_ord.purchase_date else "",
                        "invoice_no": p_ord.invoice_number or p_ord.purchase_number,
                    })
            for prod in prod_list:
                qty = Decimal(str(prod.stock_quantity or 0))
                rate = Decimal(str(prod.cost_price or 0))
                total_amt = (qty * rate).quantize(Decimal("0.01"))
                tax_pct = Decimal(str(prod.tax_percent or 0))
                if tax_pct > Decimal("0.00") and total_amt > Decimal("0.00"):
                    taxable = (total_amt / (Decimal("1.00") + tax_pct / Decimal("100.00"))).quantize(Decimal("0.01"))
                    gst_amt = (total_amt - taxable).quantize(Decimal("0.01"))
                    cgst = (gst_amt / Decimal("2.00")).quantize(Decimal("0.01"))
                    sgst = (gst_amt - cgst).quantize(Decimal("0.01"))
                else:
                    taxable = total_amt
                    gst_amt = Decimal("0.00")
                    cgst = Decimal("0.00")
                    sgst = Decimal("0.00")
                buy_rows.append({
                    "supplier_name": s.company_name,
                    "supplier_gst": s.gstin or prod.supplier_gst or "-",
                    "product_name": prod.display_name,
                    "hsn_code": prod.hsn_code or "-",
                    "unit": prod.unit,
                    "qty": qty,
                    "buy_rate": rate,
                    "taxable_value": taxable,
                    "tax_percent": tax_pct,
                    "cgst": cgst,
                    "sgst": sgst,
                    "gst_amount": gst_amt,
                    "total_amount": total_amt,
                    "date": prod.created_at.strftime("%Y-%m-%d") if prod.created_at else "",
                    "invoice_no": prod.sku,
                })

    report_totals = {
        "count": len(buy_rows),
        "total_qty": sum(r["qty"] for r in buy_rows),
        "total_taxable": sum(r["taxable_value"] for r in buy_rows),
        "total_cgst": sum(r["cgst"] for r in buy_rows),
        "total_sgst": sum(r["sgst"] for r in buy_rows),
        "total_gst": sum(r["gst_amount"] for r in buy_rows),
        "total_buy": sum(r["total_amount"] for r in buy_rows),
    }

    return {
        "suppliers": suppliers_list,
        "all_suppliers": all_suppliers_qs,
        "selected_supplier": selected_supplier,
        "buy_rows": buy_rows,
        "report_totals": report_totals,
        "total_suppliers_count": all_suppliers_qs.count(),
        "gst_suppliers_count": all_suppliers_qs.exclude(gstin="").count(),
        "total_purchases_count": total_purchases_count,
        "total_purchases_spend": total_purchases_spend,
        "search": search,
        "start_date": start_date_str,
        "end_date": end_date_str,
    }


@never_cache
def supplier_list(request):
    """
    Dedicated Buyer / Supplier Details Management & Purchase GST Report page.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")

    data = _get_supplier_report_data(request)
    return render(request, "billing/suppliers.html", data)


def supplier_export_csv(request):
    """Exports All Suppliers or a Particular Supplier's Details, Total Buy & GST Report as CSV."""
    if not request.user.is_authenticated:
        return redirect("billing:login")

    data = _get_supplier_report_data(request)
    sel = data["selected_supplier"]
    sup_label = sel.company_name.replace(" ", "_") if sel else "All_Suppliers"

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    now_str = timezone.now().strftime("%Y%m%d_%H%M%S")
    response["Content-Disposition"] = f'attachment; filename="Supplier_Report_{sup_label}_{now_str}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(["MATHANHUB POS - SUPPLIER DETAILS, BUY & GST REPORT"])
    writer.writerow(["Scope", sel.company_name if sel else "All Suppliers"])
    if data["start_date"] or data["end_date"]:
        writer.writerow(["Date Range", f"{data['start_date'] or 'Start'} to {data['end_date'] or 'Today'}"])
    writer.writerow([])

    writer.writerow(["SUPPLIER DIRECTORY & TOTAL BUY SUMMARY"])
    writer.writerow(["Supplier Name", "GSTIN", "Contact Person", "Mobile", "Email", "State", "Address", "Products", "Purchases", "Total Spend (INR)"])
    target_sups = [sel] if sel else data["suppliers"]
    for s in target_sups:
        writer.writerow([
            s.company_name,
            s.gstin or "-",
            s.contact_person or "-",
            s.mobile or "-",
            s.email or "-",
            f"{s.state} ({s.state_code})",
            s.billing_address or "-",
            getattr(s, "products_count", 0),
            getattr(s, "purchases_count", 0),
            f"{getattr(s, 'total_spend', Decimal('0.00')):.2f}",
        ])
    writer.writerow([])

    writer.writerow(["PRODUCT BUY LIST & GST BREAKDOWN"])
    writer.writerow(["Date", "Supplier", "Supplier GSTIN", "Product / Order", "HSN", "Qty", "Unit", "Buy Rate (INR)", "Taxable (INR)", "GST %", "CGST (INR)", "SGST (INR)", "Total GST (INR)", "Total Buy (INR)"])
    for r in data["buy_rows"]:
        writer.writerow([
            r["date"],
            r["supplier_name"],
            r["supplier_gst"],
            r["product_name"],
            r["hsn_code"],
            f"{r['qty']}",
            r["unit"],
            f"{r['buy_rate']:.2f}",
            f"{r['taxable_value']:.2f}",
            f"{r['tax_percent']:.2f}",
            f"{r['cgst']:.2f}",
            f"{r['sgst']:.2f}",
            f"{r['gst_amount']:.2f}",
            f"{r['total_amount']:.2f}",
        ])
    writer.writerow([])
    rt = data["report_totals"]
    writer.writerow(["TOTALS", "", "", "", "", "", "", "", f"{rt['total_taxable']:.2f}", "", f"{rt['total_cgst']:.2f}", f"{rt['total_sgst']:.2f}", f"{rt['total_gst']:.2f}", f"{rt['total_buy']:.2f}"])
    return response


def supplier_export_pdf(request):
    """Exports All Suppliers or a Particular Supplier's Details, Total Buy & GST Report as PDF."""
    if not request.user.is_authenticated:
        return redirect("billing:login")

    from .pdf_generator import pymupdf
    data = _get_supplier_report_data(request)
    sel = data["selected_supplier"]
    sup_label = sel.company_name.replace(" ", "_") if sel else "All_Suppliers"
    rt = data["report_totals"]

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 40

    def draw_line(text, size=10, bold=False, color=(0.1, 0.1, 0.1)):
        nonlocal page, y
        if y > 790:
            page = doc.new_page(width=595, height=842)
            y = 40
        font = "helv" if not bold else "hebo"
        page.insert_text((36, y), str(text)[:105], fontsize=size, fontname=font, color=color)
        y += size + 6

    draw_line("MATHANHUB POS - SUPPLIER BUY & GST REPORT", size=14, bold=True, color=(0.1, 0.25, 0.6))
    draw_line(f"Supplier: {sel.company_name if sel else 'All Suppliers'}   |   Date: {data['start_date'] or 'All'} to {data['end_date'] or 'Today'}", size=10)
    if sel:
        draw_line(f"GSTIN: {sel.gstin or '-'}  |  Mobile: {sel.mobile or '-'}  |  State: {sel.state} ({sel.state_code})", size=9)
        if sel.billing_address:
            draw_line(f"Address: {sel.billing_address}", size=9)
    y += 4
    draw_line(f"Total Buy: Rs.{rt['total_buy']:.2f}  |  Taxable: Rs.{rt['total_taxable']:.2f}  |  CGST: Rs.{rt['total_cgst']:.2f}  |  SGST: Rs.{rt['total_sgst']:.2f}  |  Total GST: Rs.{rt['total_gst']:.2f}", size=10, bold=True, color=(0.05, 0.45, 0.2))
    y += 6
    draw_line("Date       | Supplier             | Product                  | Qty   | Taxable   | GST%  | Total Buy", size=8, bold=True)
    draw_line("-" * 102, size=8)
    for r in data["buy_rows"]:
        line = f"{r['date']:<10} | {r['supplier_name'][:20]:<20} | {r['product_name'][:24]:<24} | {str(r['qty'])[:5]:<5} | {r['taxable_value']:>9.2f} | {r['tax_percent']:>5.1f} | {r['total_amount']:>9.2f}"
        draw_line(line, size=8)

    pdf_bytes = doc.tobytes()
    doc.close()

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    now_str = timezone.now().strftime("%Y%m%d_%H%M%S")
    response["Content-Disposition"] = f'attachment; filename="Supplier_Report_{sup_label}_{now_str}.pdf"'
    return response


@never_cache
def supplier_add(request):
    """Add a new Buyer / Supplier record"""
    if not request.user.is_authenticated:
        return redirect("billing:login")

    is_ajax = (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("accept", "")
        or request.content_type == "application/json"
    )
    if request.method == "POST":
        company_name = request.POST.get("company_name", "").strip()
        contact_person = request.POST.get("contact_person", "").strip()
        gstin = request.POST.get("gstin", "").strip().upper()
        mobile = request.POST.get("mobile", "").strip()
        email = request.POST.get("email", "").strip()
        billing_address = request.POST.get("billing_address", "").strip()
        state = request.POST.get("state", "Tamil Nadu").strip() or "Tamil Nadu"
        state_code = request.POST.get("state_code", "33").strip() or "33"

        if not company_name:
            if is_ajax:
                return JsonResponse({"status": "error", "message": "Company Name is required."}, status=400)
            messages.error(request, "Company Name is required.")
            return redirect("billing:supplier_list")

        c_filter = get_client_filter(request)
        client_u = get_client_user(request)

        # Check for existing supplier by company name
        existing = Supplier.objects.filter(c_filter, is_deleted=False, company_name__iexact=company_name).first()
        if existing:
            if contact_person and not existing.contact_person: existing.contact_person = contact_person
            if gstin and not existing.gstin: existing.gstin = gstin
            if mobile and not existing.mobile: existing.mobile = mobile
            if email and not existing.email: existing.email = email
            if billing_address and not existing.billing_address: existing.billing_address = billing_address
            existing.save()

            if is_ajax:
                return JsonResponse({
                    "status": "success",
                    "message": f"Supplier '{existing.company_name}' already exists (details updated).",
                    "supplier": {
                        "id": existing.id,
                        "company_name": existing.company_name,
                        "contact_person": existing.contact_person,
                        "gstin": existing.gstin,
                        "mobile": existing.mobile,
                        "email": existing.email,
                        "billing_address": existing.billing_address,
                        "state": existing.state,
                        "state_code": existing.state_code,
                    }
                })
            messages.info(request, f"Supplier '{existing.company_name}' already exists.")
            return redirect("billing:supplier_list")

        supplier = Supplier.objects.create(
            client=client_u,
            company_name=company_name,
            contact_person=contact_person,
            gstin=gstin,
            mobile=mobile,
            email=email,
            billing_address=billing_address,
            state=state,
            state_code=state_code,
        )

        log_activity(
            request,
            "SUPPLIER_ADD",
            f"Added supplier '{supplier.company_name}' (Contact: {supplier.contact_person}, GSTIN: {supplier.gstin}, Phone: {supplier.mobile})"
        )

        if is_ajax:
            return JsonResponse({
                "status": "success",
                "message": f"Supplier '{supplier.company_name}' added successfully!",
                "supplier": {
                    "id": supplier.id,
                    "company_name": supplier.company_name,
                    "contact_person": supplier.contact_person,
                    "gstin": supplier.gstin,
                    "mobile": supplier.mobile,
                    "email": supplier.email,
                    "billing_address": supplier.billing_address,
                    "state": supplier.state,
                    "state_code": supplier.state_code,
                }
            })

        messages.success(request, f"Supplier '{supplier.company_name}' added successfully!")
    return redirect("billing:supplier_list")


@never_cache
def supplier_edit(request, supplier_id):
    """Edit / Update an existing Buyer / Supplier record"""
    if not request.user.is_authenticated:
        return redirect("billing:login")

    is_ajax = (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("accept", "")
        or request.content_type == "application/json"
    )
    c_filter = get_client_filter(request)
    supplier = get_object_or_404(Supplier.objects.filter(c_filter, is_deleted=False), pk=supplier_id)

    if request.method == "POST":
        company_name = request.POST.get("company_name", "").strip()
        if not company_name:
            if is_ajax:
                return JsonResponse({"status": "error", "message": "Company Name cannot be empty."}, status=400)
            messages.error(request, "Company Name cannot be empty.")
            return redirect("billing:supplier_list")

        supplier.company_name = company_name
        supplier.contact_person = request.POST.get("contact_person", supplier.contact_person).strip()
        supplier.gstin = request.POST.get("gstin", supplier.gstin).strip().upper()
        supplier.mobile = request.POST.get("mobile", supplier.mobile).strip()
        supplier.email = request.POST.get("email", supplier.email).strip()
        supplier.billing_address = request.POST.get("billing_address", supplier.billing_address).strip()
        supplier.state = request.POST.get("state", supplier.state).strip() or supplier.state
        supplier.state_code = request.POST.get("state_code", supplier.state_code).strip() or supplier.state_code
        supplier.save()

        log_activity(
            request,
            "SUPPLIER_EDIT",
            f"Updated supplier '{supplier.company_name}' (Contact: {supplier.contact_person}, GSTIN: {supplier.gstin}, Phone: {supplier.mobile})"
        )

        if is_ajax:
            return JsonResponse({
                "status": "success",
                "message": f"Supplier '{supplier.company_name}' updated successfully!",
                "supplier": {
                    "id": supplier.id,
                    "company_name": supplier.company_name,
                    "contact_person": supplier.contact_person,
                    "gstin": supplier.gstin,
                    "mobile": supplier.mobile,
                    "email": supplier.email,
                    "billing_address": supplier.billing_address,
                    "state": supplier.state,
                    "state_code": supplier.state_code,
                }
            })

        messages.success(request, f"Supplier '{supplier.company_name}' updated successfully!")
        return redirect("billing:supplier_list")

    if is_ajax:
        return JsonResponse({
            "status": "success",
            "supplier": {
                "id": supplier.id,
                "company_name": supplier.company_name,
                "contact_person": supplier.contact_person,
                "gstin": supplier.gstin,
                "mobile": supplier.mobile,
                "email": supplier.email,
                "billing_address": supplier.billing_address,
                "state": supplier.state,
                "state_code": supplier.state_code,
            }
        })
    return redirect("billing:supplier_list")


@never_cache
def supplier_delete(request, supplier_id):
    """Soft delete a Buyer / Supplier record"""
    if not request.user.is_authenticated:
        return redirect("billing:login")

    if request.method == "POST":
        c_filter = get_client_filter(request)
        supplier = get_object_or_404(Supplier.objects.filter(c_filter, is_deleted=False), pk=supplier_id)
        supplier.is_deleted = True
        supplier.deleted_at = timezone.now()
        supplier.save()

        log_activity(request, "SUPPLIER_DELETE", f"Deleted supplier '{supplier.company_name}'")
        messages.success(request, f"Supplier '{supplier.company_name}' removed.")
    return redirect("billing:supplier_list")


def supplier_get_api(request, supplier_id):
    """API endpoint to fetch supplier details for auto-filling in stock entry forms"""
    if not request.user.is_authenticated:
        return JsonResponse({"status": "error", "message": "Unauthorized"}, status=401)
    c_filter = get_client_filter(request)
    supplier = get_object_or_404(Supplier.objects.filter(c_filter, is_deleted=False), pk=supplier_id)
    return JsonResponse({
        "status": "success",
        "supplier": {
            "id": supplier.id,
            "company_name": supplier.company_name,
            "contact_person": supplier.contact_person,
            "gstin": supplier.gstin,
            "mobile": supplier.mobile,
            "email": supplier.email,
            "billing_address": supplier.billing_address,
            "state": supplier.state,
            "state_code": supplier.state_code,
        }
    })


def supplier_get_all_api(request):
    """API endpoint to fetch all active suppliers for dropdowns"""
    if not request.user.is_authenticated:
        return JsonResponse({"status": "error", "message": "Unauthorized"}, status=401)
    c_filter = get_client_filter(request)
    suppliers = Supplier.objects.filter(c_filter, is_deleted=False).values(
        "id", "company_name", "contact_person", "gstin", "mobile", "email", "billing_address", "state", "state_code"
    ).order_by("company_name")
    return JsonResponse({
        "status": "success",
        "suppliers": list(suppliers)
    })


# ==========================================
# OWN SHOP BILLS (Comprehensive Shop Bills Ledger)
# ==========================================

def shop_bills(request):
    """
    Own Shop Bills section:
    - Deprecated: Redirects to Statements & Reports dashboard
    """
    query = request.GET.urlencode()
    if query:
        return redirect(f"/reports/?{query}")
    return redirect("billing:reports_dashboard")


def shop_bills_export_csv(request):
    """Deprecated: Redirects to reports_export_csv"""
    query = request.GET.urlencode()
    if query:
        return redirect(f"/reports/export-csv/?{query}")
    return redirect("billing:reports_export_csv")


# ==========================================
# CUSTOMER DIRECTORY & DOWNLOADS
# ==========================================

def customer_list(request):
    """
    Dedicated Customers Directory page:
    - View all customers with total billed, total paid, pending balances
    - Search by name, phone, email, address
    - Filter for customers with pending balances only
    - Single customer CSV ledger export & PDF statement
    - Bulk download ALL customers directory as CSV
    - Manual admin delete option
    """
    c_filter = get_client_filter(request)
    search = request.GET.get("search", "").strip()
    pending_only = request.GET.get("pending_only") == "1"

    customers_qs = Customer.objects.filter(c_filter, is_deleted=False).annotate(
        calc_billed=Sum("invoices__grand_total", filter=Q(invoices__is_deleted=False)),
        calc_paid=Sum("invoices__paid_amount", filter=Q(invoices__is_deleted=False)),
        calc_pending=Sum("invoices__balance_amount", filter=Q(invoices__is_deleted=False)),
        invoices_count=Count("invoices", filter=Q(invoices__is_deleted=False))
    ).order_by("name")

    if search:
        customers_qs = customers_qs.filter(
            Q(name__icontains=search) |
            Q(phone__icontains=search) |
            Q(email__icontains=search) |
            Q(gst_number__icontains=search) |
            Q(address__icontains=search)
        )

    if pending_only:
        customers_qs = customers_qs.filter(calc_pending__gt=0)

    all_custs = Customer.objects.filter(c_filter, is_deleted=False).annotate(
        calc_pending=Sum("invoices__balance_amount", filter=Q(invoices__is_deleted=False))
    )
    total_customers_count = all_custs.count()
    pending_custs_count = all_custs.filter(calc_pending__gt=0).count()
    total_pending_all = Invoice.objects.filter(c_filter, is_deleted=False).aggregate(Sum("balance_amount"))["balance_amount__sum"] or Decimal("0.00")

    return render(request, "billing/customer_list.html", {
        "customers": customers_qs,
        "total_customers_count": total_customers_count,
        "pending_custs_count": pending_custs_count,
        "total_pending_all": total_pending_all,
        "search": search,
        "pending_only": pending_only,
    })


def customer_delete(request, customer_id):
    """
    Moves customer to Recycle Bin / Deleted Items (3-day recovery window).
    Accessible to authenticated shop clients and administrators.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")
    if request.method == "POST":
        c_filter = get_client_filter(request)
        customer = get_object_or_404(Customer.objects.filter(c_filter, is_deleted=False), pk=customer_id)
        cust_name = customer.name
        cust_phone = customer.phone or "N/A"

        # Soft delete: move to Recycle Bin without wiping invoice relationships
        customer.is_deleted = True
        customer.deleted_at = timezone.now()
        customer.save(update_fields=["is_deleted", "deleted_at", "updated_at"])

        log_activity(
            request,
            "RECYCLE_BIN_DELETE",
            f"User '{request.user.username}' moved customer '{cust_name}' (Phone: {cust_phone}) to Recycle Bin (3-day recovery)."
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Customer record '{cust_name}' moved to Recycle Bin (Deleted Items). Recoverable for 3 days.")

    return redirect("billing:customer_list")


def customer_export_csv(request, customer_id):
    """Exports a single customer's transaction ledger / statement as CSV"""
    c_filter = get_client_filter(request)
    customer = get_object_or_404(Customer.objects.filter(c_filter, is_deleted=False), pk=customer_id)
    today = timezone.now().date()
    default_start = today - timedelta(days=90)

    start_str = request.GET.get("start_date", "").strip()
    end_str = request.GET.get("end_date", "").strip()

    try:
        start_date = datetime.strptime(start_str, "%Y-%m-%d").date() if start_str else default_start
    except Exception:
        start_date = default_start

    try:
        end_date = datetime.strptime(end_str, "%Y-%m-%d").date() if end_str else today
    except Exception:
        end_date = today

    transactions, summary = get_customer_statement_data(customer, start_date, end_date)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    safe_name = "".join(c for c in customer.name if c.isalnum() or c in (" ", "_")).strip().replace(" ", "_")
    response["Content-Disposition"] = f'attachment; filename="Ledger_{safe_name}_{start_date}_{end_date}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow([f"CUSTOMER ACCOUNT STATEMENT - {customer.name}"])
    writer.writerow([f"Phone: {customer.phone or 'N/A'}", f"Email: {customer.email or 'N/A'}", f"GST: {customer.gst_number or 'N/A'}"])
    writer.writerow([f"Period: {start_date} to {end_date}"])
    writer.writerow([])
    writer.writerow(["Opening Balance (INR)", f"{summary['opening_balance']:.2f}"])
    writer.writerow(["Total Billed (INR)", f"{summary['total_billed']:.2f}"])
    writer.writerow(["Total Paid (INR)", f"{summary['total_paid']:.2f}"])
    writer.writerow(["Net Pending Due (INR)", f"{summary['net_pending']:.2f}"])
    writer.writerow([])
    writer.writerow(["Date & Time", "Type", "Reference / Bill #", "Particulars", "Debit / Billed (INR)", "Credit / Paid (INR)", "Running Balance (INR)"])

    for tx in transactions:
        dt_str = tx["date"].strftime("%Y-%m-%d %H:%M")
        writer.writerow([
            dt_str,
            tx["type"],
            tx["ref"],
            tx["details"],
            f"{tx['debit']:.2f}",
            f"{tx['credit']:.2f}",
            f"{tx['balance']:.2f}",
        ])

    return response


def customers_export_all_csv(request):
    """Exports ALL customers directory summary to a CSV file"""
    c_filter = get_client_filter(request)
    customers_qs = Customer.objects.filter(c_filter, is_deleted=False).annotate(
        calc_billed=Sum("invoices__grand_total", filter=Q(invoices__is_deleted=False)),
        calc_paid=Sum("invoices__paid_amount", filter=Q(invoices__is_deleted=False)),
        calc_pending=Sum("invoices__balance_amount", filter=Q(invoices__is_deleted=False)),
        invoices_count=Count("invoices", filter=Q(invoices__is_deleted=False))
    ).order_by("name")

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    now_str = timezone.now().strftime("%Y%m%d_%H%M%S")
    response["Content-Disposition"] = f'attachment; filename="SmartBilling_All_Customers_{now_str}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow([
        "Customer Name", "Phone Number", "Email Address", "Address",
        "GST Number", "Total Invoices Count", "Total Billed (INR)",
        "Total Paid (INR)", "Pending Balance Due (INR)", "Customer Since"
    ])

    for c in customers_qs:
        dt_str = c.created_at.strftime("%Y-%m-%d")
        billed = c.calc_billed or Decimal("0.00")
        paid = c.calc_paid or Decimal("0.00")
        pending = c.calc_pending or Decimal("0.00")
        writer.writerow([
            c.name,
            c.phone or "",
            c.email or "",
            c.address or "",
            c.gst_number or "",
            c.invoices_count or 0,
            f"{billed:.2f}",
            f"{paid:.2f}",
            f"{pending:.2f}",
            dt_str
        ])

    return response


# ==========================================
# SHOP BRANCHES MANAGEMENT (Admin Only)
# ==========================================

@admin_required
def branch_add(request):
    """Admin adds a new shop branch"""
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        branch_code = request.POST.get("branch_code", "").strip()
        phone = request.POST.get("phone", "").strip()
        email = request.POST.get("email", "").strip()
        address = request.POST.get("address", "").strip()
        manager_name = request.POST.get("manager_name", "").strip()
        is_default = request.POST.get("is_default") == "1"

        if not name:
            messages.error(request, "Branch name is required.")
            return redirect("billing:admin_panel")

        if not branch_code:
            branch_code = f"BR-{timezone.now().strftime('%y%m%d%H%M')}"

        if Branch.objects.filter(branch_code=branch_code).exists():
            messages.error(request, f"Branch code '{branch_code}' already exists.")
            return redirect("billing:admin_panel")

        if is_default:
            Branch.objects.filter(is_default=True).update(is_default=False)

        branch = Branch.objects.create(
            name=name,
            branch_code=branch_code,
            phone=phone,
            email=email,
            address=address,
            manager_name=manager_name,
            is_default=is_default,
            is_active=True,
        )

        log_activity(
            request,
            "BRANCH_CREATE",
            f"Created new shop branch '{branch.name}' (Code: {branch.branch_code}, Manager: {manager_name or 'N/A'})"
        )
        messages.success(request, f"Shop Branch '{branch.name}' created successfully!")

    return redirect("billing:admin_panel")


@admin_required
def branch_edit(request, branch_id):
    """Admin edits shop branch details"""
    branch = get_object_or_404(Branch, pk=branch_id)

    if request.method == "POST":
        new_name = request.POST.get("name", branch.name).strip()
        new_code = request.POST.get("branch_code", branch.branch_code).strip()
        if not new_name:
            messages.error(request, "Branch name cannot be empty.")
            return redirect("billing:admin_panel")
        if not new_code:
            new_code = branch.branch_code
        if Branch.objects.filter(branch_code=new_code).exclude(pk=branch.id).exists():
            messages.error(request, f"Branch code '{new_code}' already exists.")
            return redirect("billing:admin_panel")
        branch.name = new_name
        branch.branch_code = new_code
        branch.phone = request.POST.get("phone", branch.phone).strip()
        branch.email = request.POST.get("email", branch.email).strip()
        branch.address = request.POST.get("address", branch.address).strip()
        branch.manager_name = request.POST.get("manager_name", branch.manager_name).strip()
        is_default = request.POST.get("is_default") == "1"
        is_active = request.POST.get("is_active") == "1"

        if is_default and not branch.is_default:
            Branch.objects.filter(is_default=True).update(is_default=False)

        branch.is_default = is_default
        branch.is_active = is_active
        branch.save()

        log_activity(
            request,
            "BRANCH_EDIT",
            f"Updated shop branch '{branch.name}' (Code: {branch.branch_code}, Manager: {branch.manager_name or 'N/A'}, Active: {branch.is_active})"
        )
        messages.success(request, f"Branch '{branch.name}' updated successfully!")

    return redirect("billing:admin_panel")


@admin_required
def branch_delete(request, branch_id):
    """Admin deletes or deactivates a shop branch"""
    if request.method == "POST":
        branch = get_object_or_404(Branch, pk=branch_id)
        b_name = branch.name

        if branch.is_default:
            messages.error(request, f"Cannot delete default branch '{b_name}'. Please assign another default branch first.")
            return redirect("billing:admin_panel")

        if branch.invoices.exists():
            branch.is_active = False
            branch.save(update_fields=["is_active", "updated_at"])
            msg = f"Branch '{b_name}' has existing bills and was deactivated to preserve invoice history."
        else:
            branch.delete()
            msg = f"Shop Branch '{b_name}' deleted successfully."

        log_activity(request, "BRANCH_DELETE", f"Admin removed/deactivated branch '{b_name}'")
        messages.success(request, msg)

    return redirect("billing:admin_panel")


# ==========================================
# STATEMENTS & REPORTS (DAILY / WEEKLY / MONTHLY / CUSTOM)
# ==========================================

def _get_filtered_report_data(request):
    """
    Helper to extract filtered invoices and compute summary KPIs for Statements & Reports.
    Supports ranges: today, yesterday, this_week, this_month, last_30_days, custom date range.
    """
    today = timezone.now().date()
    range_filter = request.GET.get("range", "this_week").strip()
    start_date_str = request.GET.get("start_date", "").strip()
    end_date_str = request.GET.get("end_date", "").strip()
    branch_id = request.GET.get("branch", "").strip()
    status_filter = request.GET.get("status", "").strip()
    method_filter = request.GET.get("method", "").strip()
    search = request.GET.get("search", "").strip()

    if range_filter == "today":
        start_date = today
        end_date = today
        period_label = f"Today ({today.strftime('%d %b %Y')})"
    elif range_filter == "yesterday":
        start_date = today - timedelta(days=1)
        end_date = today - timedelta(days=1)
        period_label = f"Yesterday ({start_date.strftime('%d %b %Y')})"
    elif range_filter == "this_week":
        start_date = today - timedelta(days=today.weekday())
        end_date = today
        period_label = f"This Week ({start_date.strftime('%d %b')} - {end_date.strftime('%d %b %Y')})"
    elif range_filter == "this_month":
        start_date = today.replace(day=1)
        end_date = today
        period_label = f"This Month ({today.strftime('%B %Y')})"
    elif range_filter == "last_30_days":
        start_date = today - timedelta(days=30)
        end_date = today
        period_label = f"Last 30 Days ({start_date.strftime('%d %b')} - {end_date.strftime('%d %b %Y')})"
    elif range_filter == "custom" or start_date_str or end_date_str:
        range_filter = "custom"
        try:
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date() if start_date_str else today - timedelta(days=7)
        except Exception:
            start_date = today - timedelta(days=7)
        try:
            end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date() if end_date_str else today
        except Exception:
            end_date = today
        period_label = f"{start_date.strftime('%d %b %Y')} to {end_date.strftime('%d %b %Y')}"
    else:
        range_filter = "this_week"
        start_date = today - timedelta(days=today.weekday())
        end_date = today
        period_label = f"This Week ({start_date.strftime('%d %b')} - {end_date.strftime('%d %b %Y')})"

    c_filter = get_client_filter(request)
    period_start_dt, period_end_dt = get_date_bounds(start_date, end_date)
    bills_qs = Invoice.objects.filter(
        c_filter,
        is_deleted=False,
        is_empty=False,
        created_at__gte=period_start_dt,
        created_at__lte=period_end_dt
    ).select_related("customer", "branch").prefetch_related("items", "payments").order_by("-created_at")

    if branch_id:
        bills_qs = bills_qs.filter(branch_id=branch_id)
    if status_filter:
        bills_qs = bills_qs.filter(payment_status=status_filter)
    if method_filter:
        bills_qs = bills_qs.filter(payment_method=method_filter)
    if search:
        bills_qs = bills_qs.filter(
            Q(invoice_number__icontains=search) |
            Q(customer_name__icontains=search) |
            Q(customer_phone__icontains=search)
        )

    gst_bills_qs = bills_qs.filter(is_gst_bill=True)
    nongst_bills_qs = bills_qs.filter(is_gst_bill=False)
    gst_split = {
        "gst_count": gst_bills_qs.count(),
        "gst_total": gst_bills_qs.aggregate(Sum("grand_total"))["grand_total__sum"] or Decimal("0.00"),
        "nongst_count": nongst_bills_qs.count(),
        "nongst_total": nongst_bills_qs.aggregate(Sum("grand_total"))["grand_total__sum"] or Decimal("0.00"),
    }

    gst_filter = request.GET.get("gst_filter", "").strip().lower()
    if gst_filter == "gst":
        bills_qs = gst_bills_qs
    elif gst_filter == "nongst":
        bills_qs = nongst_bills_qs

    aggregates = bills_qs.aggregate(
        total_sales=Sum("grand_total"),
        total_paid=Sum("paid_amount"),
        total_pending=Sum("balance_amount"),
        total_discount=Sum("discount_amount"),
        bills_count=Count("id")
    )

    paid_count = bills_qs.filter(payment_status="paid").count()
    part_count = bills_qs.filter(payment_status="partially_paid").count()
    unpaid_count = bills_qs.filter(payment_status="unpaid").count()

    cash_total = bills_qs.filter(payment_method="cash").aggregate(Sum("grand_total"))["grand_total__sum"] or Decimal("0.00")
    online_total = bills_qs.filter(payment_method="online").aggregate(Sum("grand_total"))["grand_total__sum"] or Decimal("0.00")

    summary = {
        "count": aggregates["bills_count"] or 0,
        "total_sales": aggregates["total_sales"] or Decimal("0.00"),
        "total_paid": aggregates["total_paid"] or Decimal("0.00"),
        "total_pending": aggregates["total_pending"] or Decimal("0.00"),
        "total_discount": aggregates["total_discount"] or Decimal("0.00"),
        "paid_count": paid_count,
        "partial_count": part_count,
        "unpaid_count": unpaid_count,
        "cash_total": cash_total,
        "online_total": online_total,
    }

    # -------------------------------------------------------------------------
    # Customer Footfall & Visits Analytics (வாடிக்கையாளர்கள் வருகை)
    # Today, Week, Month, Year, and Date-to-Date Range
    # -------------------------------------------------------------------------
    def _compute_customer_footfall(qs):
        # Registered customers
        reg_count = qs.values("customer_id").distinct().exclude(customer_id=None).count()
        # Walk-in customers with contact phone
        walkin_phone_count = qs.filter(customer_id=None).exclude(customer_phone="").values("customer_phone").distinct().count()
        # Walk-in customers without phone
        walkin_anon_count = qs.filter(customer_id=None, customer_phone="").count()
        total_unique = reg_count + walkin_phone_count + (1 if walkin_anon_count > 0 else 0)
        total_bills = qs.count()
        return {
            "total_customers": total_unique if total_unique > 0 else total_bills,
            "total_bills": total_bills,
            "registered": reg_count,
            "walkin": walkin_phone_count + walkin_anon_count,
        }

    # 1. Today
    t_start, t_end = get_date_bounds(today)
    today_bills = Invoice.objects.filter(c_filter, is_deleted=False, created_at__gte=t_start, created_at__lte=t_end)
    today_footfall = _compute_customer_footfall(today_bills)

    # 2. This Week
    week_start = today - timedelta(days=today.weekday())
    w_start, w_end = get_date_bounds(week_start, today)
    week_bills = Invoice.objects.filter(c_filter, is_deleted=False, created_at__gte=w_start, created_at__lte=w_end)
    week_footfall = _compute_customer_footfall(week_bills)

    # 3. This Month
    month_start = today.replace(day=1)
    m_start, m_end = get_date_bounds(month_start, today)
    month_bills = Invoice.objects.filter(c_filter, is_deleted=False, created_at__gte=m_start, created_at__lte=m_end)
    month_footfall = _compute_customer_footfall(month_bills)

    # 4. This Year
    year_start = today.replace(month=1, day=1)
    y_start, y_end = get_date_bounds(year_start, today)
    year_bills = Invoice.objects.filter(c_filter, is_deleted=False, created_at__gte=y_start, created_at__lte=y_end)
    year_footfall = _compute_customer_footfall(year_bills)

    # 5. Selected Period / Date-to-Date Range
    range_footfall = _compute_customer_footfall(bills_qs)
    total_sales_val = aggregates["total_sales"] or Decimal("0.00")
    avg_spend = (total_sales_val / range_footfall["total_customers"]) if range_footfall["total_customers"] > 0 else Decimal("0.00")
    range_footfall["avg_spend"] = avg_spend

    customer_footfall = {
        "today": today_footfall,
        "week": week_footfall,
        "month": month_footfall,
        "year": year_footfall,
        "range": range_footfall,
    }

    return {
        "range_filter": range_filter,
        "start_date": start_date,
        "end_date": end_date,
        "period_label": period_label,
        "branch_id": branch_id,
        "status_filter": status_filter,
        "method_filter": method_filter,
        "search": search,
        "gst_filter": gst_filter,
        "gst_split": gst_split,
        "bills_qs": bills_qs,
        "summary": summary,
        "customer_footfall": customer_footfall,
    }


def reports_dashboard_view(request):
    """
    Dedicated Statements & Reports Dashboard:
    - Provides Daily, Weekly, Monthly, and Custom Range revenue and invoice statements.
    - KPI cards: Total Sales, Customer Paid, Pending Balance, Bills Count, Cash/Online splits.
    - Side Section: Customer Footfall Analytics (Today, Week, Month, Year, Date-to-Date).
    - Export buttons: Download CSV and Download PDF.
    """
    data = _get_filtered_report_data(request)
    branches = Branch.objects.filter(is_active=True).order_by("-is_default", "name")

    return render(request, "billing/reports.html", {
        "bills": data["bills_qs"][:300],
        "summary": data["summary"],
        "customer_footfall": data["customer_footfall"],
        "branches": branches,
        "range_filter": data["range_filter"],
        "start_date": data["start_date"].strftime("%Y-%m-%d"),
        "end_date": data["end_date"].strftime("%Y-%m-%d"),
        "period_label": data["period_label"],
        "selected_branch": data["branch_id"],
        "status_filter": data["status_filter"],
        "method_filter": data["method_filter"],
        "search": data["search"],
        "gst_filter": data["gst_filter"],
        "gst_split": data["gst_split"],
    })


def reports_export_csv(request):
    """Exports filtered Statements & Reports data as Excel-compatible CSV (with UTF-8 BOM)"""
    data = _get_filtered_report_data(request)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    now_str = timezone.now().strftime("%Y%m%d_%H%M%S")
    response["Content-Disposition"] = f'attachment; filename="SmartBilling_Sales_Report_{data["range_filter"]}_{now_str}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(["SMARTBILLING POS - STATEMENTS & SALES REPORT"])
    writer.writerow([f"Period: {data['period_label']}"])
    writer.writerow([])
    writer.writerow(["SUMMARY METRICS"])
    writer.writerow(["Total Bills Generated", data["summary"]["count"]])
    writer.writerow(["Total Sales Amount (INR)", f"{data['summary']['total_sales']:.2f}"])
    writer.writerow(["Total Customer Paid (INR)", f"{data['summary']['total_paid']:.2f}"])
    writer.writerow(["Total Pending Due (INR)", f"{data['summary']['total_pending']:.2f}"])
    writer.writerow(["Total Discount (INR)", f"{data['summary']['total_discount']:.2f}"])
    writer.writerow(["Cash Revenue (INR)", f"{data['summary']['cash_total']:.2f}"])
    writer.writerow(["Online Revenue (INR)", f"{data['summary']['online_total']:.2f}"])
    writer.writerow([])
    writer.writerow([
        "Invoice Number", "Date & Time", "Branch", "Customer Name",
        "Customer Phone", "Subtotal (INR)", "Tax (INR)", "Discount (INR)",
        "Grand Total (INR)", "Paid Amount (INR)", "Balance Due (INR)",
        "Payment Method", "Payment Status"
    ])

    for b in data["bills_qs"]:
        writer.writerow([
            b.invoice_number,
            b.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            b.branch_name,
            b.customer_name,
            b.customer_phone,
            f"{b.subtotal:.2f}",
            f"{b.tax_amount:.2f}",
            f"{b.discount_amount:.2f}",
            f"{b.grand_total:.2f}",
            f"{b.paid_amount:.2f}",
            f"{b.balance_amount:.2f}",
            b.payment_method.capitalize(),
            b.payment_status.replace("_", " ").title(),
        ])

    log_activity(
        request,
        "REPORT_EXPORT",
        f"Exported sales report CSV for period '{data['period_label']}' ({data['summary']['count']} bills)"
    )
    return response


def reports_export_pdf(request):
    """Exports filtered Statements & Reports data as high-quality PDF report with PyMuPDF"""
    data = _get_filtered_report_data(request)
    company = CompanySettings.get_settings()
    client_profile = getattr(request.user, "profile", None) if request.user.is_authenticated else None

    title = f"Statements & Sales Report - {data['period_label']}"
    pdf_bytes = generate_sales_report_pdf(
        title=title,
        period_label=data["period_label"],
        summary=data["summary"],
        invoices=data["bills_qs"][:500],
        company=company,
        client_profile=client_profile,
    )

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    now_str = timezone.now().strftime("%Y%m%d_%H%M%S")
    response["Content-Disposition"] = f'attachment; filename="SmartBilling_Sales_Report_{data["range_filter"]}_{now_str}.pdf"'

    log_activity(
        request,
        "REPORT_EXPORT",
        f"Exported sales report PDF for period '{data['period_label']}' ({data['summary']['count']} bills)"
    )
    return response


# ==========================================
# CLIENT PROFILE & BRANCHES MANAGEMENT
# ==========================================

def client_profile_view(request):
    """
    Client Profile:
    - Allows client to manage business information: Shop Name, Shop Address, Phone, Email,
      Bank Name, Account Number, IFSC Code, Shop Logo, and Branches.
    - Username and Password CANNOT be edited from Client Panel (locked/read-only).
    - Business Type is locked/read-only (set by Admin).
    - All input fields have clean placeholder text only.
    """
    if not request.user.is_authenticated:
        return redirect(f"/login/?next={request.path}")

    profile = getattr(request.user, "profile", None)
    if not profile:
        profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method == "POST":
        shop_name = request.POST.get("shop_name", "").strip()
        shop_address = request.POST.get("shop_address", "").strip()
        phone = request.POST.get("phone", "").strip()
        email = request.POST.get("email", "").strip()
        bank_name = request.POST.get("bank_name", "").strip()
        account_number = request.POST.get("account_number", "").strip()
        ifsc_code = request.POST.get("ifsc_code", "").strip()
        gst_number = request.POST.get("gst_number", "").strip().upper()

        invoice_prefix = request.POST.get("invoice_prefix", "").strip().upper()
        state_name = request.POST.get("state_name", "").strip()
        state_code = request.POST.get("state_code", "").strip()
        bank_branch = request.POST.get("bank_branch", "").strip()

        profile.shop_name = shop_name
        profile.shop_address = shop_address
        profile.phone = phone
        profile.bank_name = bank_name
        profile.account_number = account_number
        profile.ifsc_code = ifsc_code
        profile.gst_number = gst_number
        if invoice_prefix:
            profile.invoice_prefix = invoice_prefix
        if state_name:
            profile.state_name = state_name
        if state_code:
            profile.state_code = state_code
        if bank_branch:
            profile.bank_branch = bank_branch

        if request.user.is_superuser or profile.role == "admin":
            comp = CompanySettings.get_settings()
            comp.company_name = shop_name or comp.company_name
            comp.address = shop_address or comp.address
            comp.phone = phone or comp.phone
            comp.bank_name = bank_name or comp.bank_name
            comp.account_number = account_number or comp.account_number
            comp.ifsc_code = ifsc_code or comp.ifsc_code
            if gst_number:
                comp.gst_number = gst_number
            if invoice_prefix:
                comp.invoice_prefix = invoice_prefix
            if state_name:
                comp.state_name = state_name
            if state_code:
                comp.state_code = state_code
            if bank_branch:
                comp.bank_branch = bank_branch
            comp.save()

        if email:
            request.user.email = email
            request.user.save(update_fields=["email"])

        # Handle Shop Logo upload
        logo_file = request.FILES.get("shop_logo")
        if logo_file:
            profile.shop_logo_image = logo_file
            try:
                logo_file.seek(0)
                b64_content = base64.b64encode(logo_file.read()).decode("utf-8")
                mime_type = logo_file.content_type or "image/png"
                profile.shop_logo_base64 = f"data:{mime_type};base64,{b64_content}"
            except Exception:
                pass

        # Bill Paper Size & Print Configuration
        print_paper_size = request.POST.get("print_paper_size", "").strip()
        if print_paper_size:
            profile.print_paper_size = print_paper_size
            if print_paper_size == "custom":
                profile.print_custom_width_mm = parse_decimal(request.POST.get("print_custom_width_mm", "80.0"), "80.0")
            else:
                preset_widths = {
                    "58mm": Decimal("58.0"),
                    "80mm": Decimal("80.0"),
                    "100mm": Decimal("100.0"),
                    "a5": Decimal("148.0"),
                    "a4": Decimal("210.0"),
                }
                profile.print_custom_width_mm = preset_widths.get(print_paper_size, Decimal("80.0"))

        print_paper_height_mode = request.POST.get("print_paper_height_mode", "").strip()
        if print_paper_height_mode in ["auto", "fixed"]:
            profile.print_paper_height_mode = print_paper_height_mode
            if print_paper_height_mode == "fixed":
                h_str = request.POST.get("print_custom_height_mm", "").strip()
                profile.print_custom_height_mm = parse_decimal(h_str, "210.0") if h_str else Decimal("210.0")
            else:
                profile.print_custom_height_mm = None

        profile.print_auto_expand_height = (request.POST.get("print_auto_expand_height") in ["on", "true", "1"])
        print_font_scaling = request.POST.get("print_font_scaling", "").strip()
        if print_font_scaling:
            profile.print_font_scaling = print_font_scaling

        profile.save()

        log_activity(
            request,
            "PRINT_CONFIG_UPDATE",
            f"User '{request.user.username}' updated business profile and print settings (Paper: {profile.print_paper_size}, {profile.paper_dimensions_display})"
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Shop Profile & Bill Paper Size ({profile.print_paper_size.upper()} - {profile.paper_dimensions_display}) updated successfully!")
        return redirect("billing:client_profile")

    # Fetch branches associated with this client or shared default Main Branch
    if request.user.is_superuser or profile.role == "admin":
        branches = Branch.objects.filter(is_active=True).order_by("-is_default", "name")
    else:
        has_own_default = Branch.objects.filter(client=request.user, is_default=True, is_active=True).exists()
        if has_own_default:
            branches = Branch.objects.filter(client=request.user, is_active=True).order_by("-is_default", "name")
        else:
            branches = Branch.objects.filter(
                Q(client=request.user) | Q(client__isnull=True, is_default=True),
                is_active=True,
            ).order_by("-is_default", "name")

    c_filter = get_client_filter(request)
    recycle_bin_count = (
        Invoice.objects.filter(c_filter, is_deleted=True).count() +
        Customer.objects.filter(c_filter, is_deleted=True).count() +
        Product.objects.filter(c_filter, is_deleted=True).count() +
        SavedReport.objects.filter(c_filter, is_deleted=True).count()
    )

    return render(request, "billing/client_profile.html", {
        "profile": profile,
        "branches": branches,
        "recycle_bin_count": recycle_bin_count,
    })


def client_branch_add(request):
    """Client adds a branch under their account"""
    if not request.user.is_authenticated:
        return redirect(f"/login/?next={request.path}")

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        branch_code = request.POST.get("branch_code", "").strip()
        phone = request.POST.get("phone", "").strip()
        email = request.POST.get("email", "").strip()
        address = request.POST.get("address", "").strip()
        manager_name = request.POST.get("manager_name", "").strip()

        if not name:
            messages.error(request, "Branch name is required.")
            return redirect("billing:client_profile")

        if not branch_code:
            branch_code = f"BR-{timezone.now().strftime('%y%m%d%H%M%S')}"
            suffix_n = 1
            while Branch.objects.filter(branch_code=branch_code).exists():
                branch_code = f"BR-{timezone.now().strftime('%y%m%d%H%M%S')}-{suffix_n}"
                suffix_n += 1

        if Branch.objects.filter(branch_code=branch_code).exists():
            messages.error(request, f"Branch code '{branch_code}' already exists.")
            return redirect("billing:client_profile")

        branch = Branch.objects.create(
            name=name,
            branch_code=branch_code,
            client=request.user,
            phone=phone,
            email=email,
            address=address,
            manager_name=manager_name,
            is_active=True,
        )

        log_activity(
            request,
            "BRANCH_CREATE",
            f"Client '{request.user.username}' added sub branch '{branch.name}' (Code: {branch.branch_code})"
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Sub Branch '{branch.name}' added successfully!")

    return redirect("billing:client_profile")


def client_branch_edit(request, branch_id):
    """Client edits Main Branch or Sub Branch name, address, phone, manager, and optional code."""
    if not request.user.is_authenticated:
        return redirect(f"/login/?next={request.path}")

    is_admin = request.user.is_superuser or (
        hasattr(request.user, "profile") and request.user.profile.role == "admin"
    )
    if is_admin:
        branch = get_object_or_404(Branch, pk=branch_id)
    else:
        branch = Branch.objects.filter(
            Q(pk=branch_id) & (Q(client=request.user) | Q(client__isnull=True))
        ).first()
        if not branch:
            messages.error(request, "Branch not found or you do not have permission to edit it.")
            return redirect("billing:client_profile")

    if request.method == "POST":
        new_name = request.POST.get("name", branch.name).strip()
        new_code = request.POST.get("branch_code", branch.branch_code).strip()
        new_phone = request.POST.get("phone", branch.phone).strip()
        new_email = request.POST.get("email", branch.email).strip()
        new_address = request.POST.get("address", branch.address).strip()
        new_manager = request.POST.get("manager_name", branch.manager_name).strip()

        if not new_name:
            messages.error(request, "Branch name cannot be empty.")
            return redirect("billing:client_profile")

        if not new_code:
            new_code = branch.branch_code

        # If a client edits the shared/global default Main Branch (client=None) on a multi-client DB,
        # clone a client-owned default branch so other tenants remain isolated.
        has_other_clients = UserProfile.objects.filter(role="client", is_deleted=False).exclude(user=request.user).exists()
        if not is_admin and branch.client is None and has_other_clients:
            clone_code = new_code if new_code != branch.branch_code else f"MAIN-{request.user.id}"
            if Branch.objects.filter(branch_code=clone_code).exists():
                clone_code = f"MAIN-{request.user.id}-{timezone.now().strftime('%H%M%S')}"
            branch = Branch.objects.create(
                name=new_name,
                branch_code=clone_code,
                client=request.user,
                phone=new_phone,
                email=new_email,
                address=new_address,
                manager_name=new_manager,
                is_default=branch.is_default,
                is_active=True,
            )
        else:
            if Branch.objects.filter(branch_code=new_code).exclude(pk=branch.id).exists():
                messages.error(request, f"Branch code '{new_code}' is already used by another branch.")
                return redirect("billing:client_profile")
            branch.name = new_name
            branch.branch_code = new_code
            branch.phone = new_phone
            branch.email = new_email
            branch.address = new_address
            branch.manager_name = new_manager
            if not is_admin and branch.client is None:
                branch.client = request.user
            branch.save()

        # Update recent branch_name references if unchanged or trigger cloud sync
        trigger_desktop_sync_safe()
        log_activity(
            request,
            "BRANCH_EDIT",
            f"Updated branch '{branch.name}' (Code: {branch.branch_code}, Address: {branch.address})"
        )
        messages.success(request, f"Branch '{branch.name}' updated successfully!")

    return redirect("billing:client_profile")


def client_branch_delete(request, branch_id):
    """Client deletes a sub-branch (default Main Branch cannot be deleted)."""
    if not request.user.is_authenticated:
        return redirect(f"/login/?next={request.path}")

    if request.method == "POST":
        is_admin = request.user.is_superuser or (
            hasattr(request.user, "profile") and request.user.profile.role == "admin"
        )
        if is_admin:
            branch = get_object_or_404(Branch, pk=branch_id)
        else:
            branch = Branch.objects.filter(
                Q(pk=branch_id) & (Q(client=request.user) | Q(client__isnull=True))
            ).first()
            if not branch:
                messages.error(request, "Branch not found or you do not have permission to delete it.")
                return redirect("billing:client_profile")

        b_name = branch.name
        if branch.is_default:
            messages.error(request, f"Cannot delete default branch '{b_name}'.")
            return redirect("billing:client_profile")

        if branch.invoices.exists():
            branch.is_active = False
            branch.save(update_fields=["is_active", "updated_at"])
            messages.info(request, f"Branch '{b_name}' has existing bills and was deactivated.")
        else:
            branch.delete()
            messages.success(request, f"Branch '{b_name}' deleted successfully.")

        log_activity(request, "BRANCH_DELETE", f"User '{request.user.username}' deleted/deactivated branch '{b_name}'")

    return redirect("billing:client_profile")


# ==========================================
# SOFTWARE UPDATES MANAGEMENT
# ==========================================

@admin_required
def admin_publish_software_update(request):
    """Admin publishes a new software update for all clients"""
    if request.method == "POST":
        version = request.POST.get("version", "").strip()
        title = request.POST.get("title", "").strip()
        release_notes = request.POST.get("release_notes", "").strip()

        if not version:
            messages.error(request, "Update version (e.g. v2.5.0) is required.")
            return redirect("billing:admin_panel")

        update_obj, created = SoftwareUpdate.objects.update_or_create(
            version=version,
            defaults={
                "title": title or f"SmartBilling POS {version}",
                "release_notes": release_notes,
                "is_published": True,
                "published_at": timezone.now(),
            }
        )

        log_activity(
            request,
            "UPDATE_PUBLISH",
            f"Admin published software update '{update_obj.version}': {update_obj.title}"
        )
        messages.success(request, f"Software Update {update_obj.version} successfully published to all clients!")

    return redirect("billing:admin_panel")


def client_apply_software_update(request):
    """
    Client applies/acknowledges software update:
    - Does NOT disrupt active billing or reset current invoice forms.
    - Updates session state and returns JSON for AJAX calls or redirects back.
    - If running in desktop app and pending update is ready, schedules seamless detached restart.
    """
    latest = SoftwareUpdate.get_latest_update()
    version = latest.version if latest else "v2.5.0"
    request.session["applied_update_version"] = version

    is_desktop = os.getenv("IS_DESKTOP_APP") == "True" or is_desktop_environment(request)
    restarting = False
    if is_desktop:
        try:
            try:
                from auto_updater import get_auto_updater
            except ImportError:
                from windows_app.auto_updater import get_auto_updater
            updater = get_auto_updater()
            if updater:
                if updater.is_update_ready():
                    restarting = True
                    updater.schedule_restart()
                else:
                    updater.trigger_check()
        except Exception:
            pass

    msg = (
        f"Software updated to {version}! Desktop app is restarting smoothly to finalize upgrade."
        if restarting else
        f"Software updated to {version} successfully."
    )

    if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
        return JsonResponse({
            "status": "success",
            "message": msg,
            "version": version,
            "is_desktop": is_desktop,
            "restarting": restarting,
        })

    messages.success(request, msg)
    return redirect(request.META.get("HTTP_REFERER", "/"))


def client_reject_software_update(request):
    """
    Client rejects / postpones software update:
    - Sets rejected_update_version in session and cookie so update banner is dismissed.
    - Does NOT force update or interrupt active billing session.
    - Returns JSON for AJAX calls or redirects back.
    """
    latest = SoftwareUpdate.get_latest_update()
    version = latest.version if latest else "v2.5.0"
    request.session["rejected_update_version"] = version

    msg = f"Update {version} postponed. You can update later from Settings."

    if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
        response = JsonResponse({
            "status": "rejected",
            "message": msg,
            "version": version,
        })
        response.set_cookie(f"rejected_update_{version}", "1", max_age=86400 * 7)
        return response

    messages.info(request, msg)
    response = redirect(request.META.get("HTTP_REFERER", "/"))
    response.set_cookie(f"rejected_update_{version}", "1", max_age=86400 * 7)
    return response


@admin_required
def admin_download_all_data(request):
    """
    Exports and downloads all database records (Customers, Products, Invoices, Items, Branches, Settings)
    as a complete, structured JSON backup file.
    """
    import json

    customers = []
    for c in Customer.objects.all():
        customers.append({
            "id": c.id,
            "name": c.name,
            "phone": c.phone,
            "email": c.email,
            "address": c.address,
            "gst_number": c.gst_number,
            "notes": c.notes,
            "total_billed": str(c.total_billed),
            "total_pending": str(c.total_pending),
            "created_at": str(c.created_at),
        })

    products = list(Product.objects.values(
        "id", "sku", "name", "name_tamil", "category", "unit", "price", "cost_price",
        "stock_quantity", "tax_percent", "is_active", "created_at"
    ))
    invoices = []
    for inv in Invoice.objects.prefetch_related("items", "payments").all().order_by("created_at"):
        items = list(inv.items.values(
            "product_sku", "product_name", "unit_price", "quantity", "tax_percent", "tax_amount", "discount_percent", "total_price"
        ))
        payments = list(inv.payments.values(
            "amount", "payment_method", "notes", "created_at"
        ))
        invoices.append({
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "invoice_uuid": inv.invoice_uuid,
            "customer_name": inv.customer_name,
            "customer_phone": inv.customer_phone,
            "subtotal": str(inv.subtotal),
            "discount_amount": str(inv.discount_amount),
            "grand_total": str(inv.grand_total),
            "paid_amount": str(inv.paid_amount),
            "balance_amount": str(inv.balance_amount),
            "payment_status": inv.payment_status,
            "source": inv.source,
            "created_at": str(inv.created_at),
            "items": items,
            "payments": payments,
        })
    branches = list(Branch.objects.values("id", "name", "branch_code", "address", "phone", "is_default", "is_active"))
    comp = CompanySettings.get_settings()
    company_data = {
        "company_name": comp.company_name,
        "phone": comp.phone,
        "email": comp.email,
        "address": comp.address,
        "gst_number": comp.gst_number,
        "bank_name": comp.bank_name,
        "account_number": comp.account_number,
        "ifsc_code": comp.ifsc_code,
    }

    backup_payload = {
        "export_timestamp": timezone.now().isoformat(),
        "exported_by": request.user.username,
        "system": "MathanHub Cloud & POS",
        "company": company_data,
        "branches": branches,
        "products": products,
        "customers": customers,
        "invoices": invoices,
        "stats": {
            "total_products": len(products),
            "total_customers": len(customers),
            "total_invoices": len(invoices),
        }
    }

    filename = f"mathanhub_full_backup_{timezone.now().strftime('%Y%m%d_%H%M%S')}.json"
    response = HttpResponse(
        json.dumps(backup_payload, indent=2, default=str),
        content_type="application/json"
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    log_activity(request, "DATA_BACKUP", f"Admin '{request.user.username}' downloaded full database backup ({filename}).")
    return response


@admin_required
def admin_delete_customer_or_data(request, customer_id):
    """
    Admin deletes a customer or deletes all bills for that customer.
    Supports:
    - 'bills_only': clears all invoices for customer, restores inventory, sets balance to 0
    - 'full': permanently deletes customer and all associated bills
    """
    customer = get_object_or_404(Customer, pk=customer_id)
    cust_name = customer.name
    action_type = request.POST.get("action_type", "full")

    if request.method == "POST":
        now = timezone.now()
        invoices = Invoice.objects.filter(customer=customer, is_deleted=False)
        inv_count = invoices.count()

        # Restore stock for invoice items
        for inv in invoices.prefetch_related("items"):
            for item in inv.items.all():
                if item.product:
                    Product.objects.filter(pk=item.product.id).update(
                        stock_quantity=F("stock_quantity") + item.quantity
                    )
            inv.is_deleted = True
            inv.deleted_at = now
            inv.save(update_fields=["is_deleted", "deleted_at"])

        if action_type == "full":
            customer.is_deleted = True
            customer.deleted_at = now
            customer.save(update_fields=["is_deleted", "deleted_at", "updated_at"])
            log_activity(
                request,
                "RECYCLE_BIN_DELETE",
                f"Admin '{request.user.username}' moved customer '{cust_name}' and {inv_count} bills to Recycle Bin (3-day recovery)."
            )
            messages.success(request, f"Customer '{cust_name}' and all {inv_count} bills moved to Recycle Bin (3-day recovery).")
        else:
            log_activity(
                request,
                "RECYCLE_BIN_DELETE",
                f"Admin '{request.user.username}' moved all {inv_count} bills for customer '{cust_name}' to Recycle Bin (3-day recovery)."
            )
            messages.success(request, f"All {inv_count} bills for customer '{cust_name}' moved to Recycle Bin (Profile retained, recoverable for 3 days).")

        trigger_desktop_sync_safe()
        return redirect("billing:admin_panel")


def sync_status_view(request):
    """Returns live AIC Cloud synchronization status and configuration details."""
    pos_cfg = get_desktop_pos_config() or {}
    configured_url = (pos_cfg.get("server_url") or os.environ.get("CLOUD_SERVER_URL", "")).strip().rstrip("/")
    enable_cloud_sync = bool(pos_cfg.get("enable_cloud_sync", True))
    is_desktop = is_desktop_environment()

    data = {
        "is_online": False,
        "is_syncing": False,
        "server_url": configured_url,
        "cloud_configured": bool(configured_url),
        "enable_cloud_sync": enable_cloud_sync,
        "last_sync_time": None,
        "last_sync_status": "not_configured" if not configured_url else "idle",
        "last_error": None,
        "last_error_time": None,
        "pending_count": 0,
        "pending_invoices": [],
        "is_desktop": is_desktop,
    }

    try:
        import windows_app.sync_manager as sm
        mgr = getattr(sm, "_sync_manager_instance", None)
        if mgr:
            mgr_status = mgr.get_status_dict()
            data.update(mgr_status)
            if not data.get("server_url"):
                data["server_url"] = configured_url
            data["cloud_configured"] = bool(data.get("server_url"))
    except Exception:
        pass

    if is_desktop and data["pending_count"] == 0:
        try:
            pending_qs = Invoice.objects.filter(is_deleted=False).exclude(notes__contains="[CLOUD_SYNCED]").order_by("-created_at")
            data["pending_count"] = pending_qs.count()
            data["pending_invoices"] = [
                {
                    "invoice_number": p_inv.invoice_number,
                    "customer_name": p_inv.customer_name or "Cash Customer",
                    "grand_total": str(p_inv.grand_total),
                    "created_at": p_inv.created_at.strftime("%Y-%m-%d %H:%M") if p_inv.created_at else "",
                    "client": p_inv.client.username if p_inv.client else "Main",
                }
                for p_inv in pending_qs[:15]
            ]
        except Exception:
            pass

    if request.user.is_authenticated:
        profile = getattr(request.user, "profile", None)
        is_admin = is_admin_user(request.user)
        data["is_admin"] = is_admin
        data["username"] = request.user.username
        if is_admin:
            admin_limit = profile.device_limit if (profile and profile.device_limit) else (2 if request.user.username in ("Mathan003", "admin") else 1)
            if request.user.username == "Mathan003":
                admin_limit = max(2, admin_limit)
            sess_cnt = ActiveUserSession.objects.filter(user=request.user).count()
            data["active_devices_count"] = min(admin_limit, max(sess_cnt, 1))
            data["max_allowed_devices"] = admin_limit
        else:
            local_sess = ActiveUserSession.objects.filter(user=request.user).count()
            local_reg = RegisteredDevice.objects.filter(user=request.user, is_active=True, is_verified=True).count()
            effective_limit = profile.device_limit if (profile and profile.device_limit) else 5
            effective_active = min(max(local_sess, local_reg, 1), effective_limit)
            data["active_devices_count"] = effective_active
            data["max_allowed_devices"] = effective_limit
    else:
        data["is_admin"] = False

    return JsonResponse(data)


def sync_trigger_view(request):
    """Triggers immediate background AIC Cloud sync (Push & Pull)."""
    pos_cfg = get_desktop_pos_config() or {}
    configured_url = (pos_cfg.get("server_url") or os.environ.get("CLOUD_SERVER_URL", "")).strip().rstrip("/")
    if not configured_url:
        return JsonResponse({
            "status": "not_configured",
            "message": "AIC Cloud URL is not configured yet. Ask an Administrator to login and set the Cloud URL.",
        })

    try:
        from windows_app.sync_manager import get_sync_manager
        mgr = get_sync_manager(server_url=configured_url)
        mgr.server_url = configured_url
        if not mgr.running:
            mgr.start()
        mgr.trigger_sync()
        return JsonResponse({
            "status": "triggered",
            "server_url": configured_url,
            "message": "AIC Cloud sync triggered successfully.",
        })
    except Exception as e:
        return JsonResponse({
            "status": "error",
            "server_url": configured_url,
            "message": f"Sync worker unavailable: {e}",
        }, status=500)


def sync_server_config_view(request):
    """
    Gets or updates the Private AIC Cloud server URL on a client device.
    CRITICAL SECURITY RULE:
      Configuring or changing the AIC Cloud URL on any client device requires an
      Administrator to be logged in OR to provide valid Administrator credentials
      for verification (locally or against the target AIC Cloud Server /api/sync/auth/).
    """
    import json as _json
    pos_cfg = get_desktop_pos_config() or {}
    configured_url = (pos_cfg.get("server_url") or os.environ.get("CLOUD_SERVER_URL", "")).strip().rstrip("/")

    if request.method != "POST":
        return JsonResponse({
            "status": "success",
            "server_url": configured_url,
            "enable_cloud_sync": bool(pos_cfg.get("enable_cloud_sync", True)),
            "is_admin": bool(request.user.is_authenticated and is_admin_user(request.user)),
            "admin_required": True,
        })

    is_json_req = (
        (request.content_type and "application/json" in request.content_type.lower())
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )

    if is_json_req and request.body:
        try:
            payload = _json.loads(request.body.decode("utf-8"))
        except Exception:
            payload = {}
    else:
        payload = request.POST

    new_url = str(payload.get("server_url", "") or "").strip().rstrip("/")
    enable_raw = payload.get("enable_cloud_sync", True)
    if isinstance(enable_raw, str):
        enable_cloud_sync = enable_raw.strip().lower() not in ("0", "false", "no", "off")
    else:
        enable_cloud_sync = bool(enable_raw)

    admin_username = str(payload.get("admin_username", "") or "").strip()
    admin_password = str(payload.get("admin_password", "") or "")

    # 1. Verify Administrator authorization
    authorized_admin = None
    if request.user.is_authenticated and is_admin_user(request.user) and not admin_username:
        authorized_admin = request.user.username
    elif admin_username and admin_password:
        # Try local Administrator credentials first
        local_admin = authenticate(request, username=admin_username, password=admin_password)
        if local_admin and local_admin.is_active and is_admin_user(local_admin):
            authorized_admin = local_admin.username
        elif new_url.startswith(("http://", "https://")):
            # Verify Administrator credentials against the Private AIC Cloud server itself
            try:
                import requests as _req
                auth_resp = _req.post(
                    f"{new_url}/api/sync/auth/",
                    json={"username": admin_username, "password": admin_password},
                    timeout=6.0,
                )
                if auth_resp.status_code == 200:
                    auth_data = auth_resp.json()
                    remote_role = (auth_data.get("user", {}).get("role") or auth_data.get("role") or "").lower()
                    if auth_data.get("status") == "success" and (
                        remote_role == "admin" or admin_username in ("Mathan003", "admin")
                    ):
                        authorized_admin = admin_username
            except Exception:
                pass

    if not authorized_admin:
        err_msg = "Administrator login is required on this device to configure or connect the Private AIC Cloud URL."
        if is_json_req:
            return JsonResponse({
                "status": "error",
                "error": "ADMIN_AUTH_REQUIRED",
                "message": err_msg,
            }, status=403)
        messages.error(request, err_msg)
        return redirect(request.META.get("HTTP_REFERER") or "billing:sync_status")

    if new_url and not new_url.startswith(("http://", "https://")):
        err_msg = "Cloud Server URL must start with http:// or https://"
        if is_json_req:
            return JsonResponse({"status": "error", "message": err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect(request.META.get("HTTP_REFERER") or "billing:sync_status")

    save_desktop_pos_config({
        "server_url": new_url,
        "enable_cloud_sync": enable_cloud_sync,
    })
    os.environ["CLOUD_SERVER_URL"] = new_url

    try:
        import windows_app.sync_manager as sm
        import windows_app.auto_updater as au
        if getattr(sm, "_sync_manager_instance", None):
            mgr = sm._sync_manager_instance
            mgr.server_url = new_url
            if new_url and enable_cloud_sync:
                mgr.start()
                mgr.trigger_sync()
        if getattr(au, "_updater_instance", None):
            au._updater_instance.server_url = new_url
    except Exception:
        pass

    if request.user.is_authenticated:
        log_activity(
            request,
            "CLOUD_CONFIG_UPDATE",
            f"Admin '{authorized_admin}' updated AIC Cloud URL to '{new_url or '(Cleared/Offline)'}' (sync={enable_cloud_sync}).",
        )

    ok_msg = f"Private AIC Cloud URL saved ({new_url or 'Cleared'}) by Admin '{authorized_admin}'."
    if is_json_req:
        return JsonResponse({
            "status": "success",
            "server_url": new_url,
            "enable_cloud_sync": enable_cloud_sync,
            "authorized_by": authorized_admin,
            "message": ok_msg,
        })
    messages.success(request, ok_msg)
    return redirect(request.META.get("HTTP_REFERER") or "billing:sync_status")


def sync_status_page(request):
    """Renders the Private AIC Cloud Synchronization Monitor & Configuration page."""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    c_filter = get_client_filter(request)
    sync_logs_qs = SyncLog.objects.order_by("-created_at")
    return render(request, "billing/sync_status.html", {
        "total_syncs": sync_logs_qs.count(),
        "windows_invoices": Invoice.objects.filter(c_filter, source="windows_app", is_deleted=False).count(),
        "last_sync": sync_logs_qs.first(),
        "sync_logs": sync_logs_qs[:50],
    })


# ======================================================
# DELETED ITEMS / RECYCLE BIN (3-DAY RECOVERY LIFECYCLE)
# ======================================================

def _format_time_left(deleted_at):
    if not deleted_at:
        return "Expired"
    expires_at = deleted_at + timedelta(days=3)
    remaining = expires_at - timezone.now()
    total_seconds = int(remaining.total_seconds())
    if total_seconds <= 0:
        return "Expired (Pending cleanup)"
    hours = total_seconds // 3600
    days = hours // 24
    rem_hours = hours % 24
    if days > 0:
        return f"{days}d {rem_hours}h remaining"
    mins = (total_seconds % 3600) // 60
    if hours > 0:
        return f"{hours}h {mins}m remaining"
    return f"{mins}m remaining"


def recycle_bin_view(request):
    """
    Deleted Items / Recycle Bin:
    Displays customer data, bills, products, and reports soft-deleted within the last 3 days.
    Purges any expired records (>3 days old) automatically on load.
    Multi-tenant isolation: clients see only their own deleted items.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")

    # 1. Trigger automated 3-day cleanup routine
    purge_expired_deleted_items()

    c_filter = get_client_filter(request)
    active_tab = request.GET.get("tab", "all").strip().lower()
    if active_tab not in ["all", "invoices", "customers", "products", "reports"]:
        active_tab = "all"

    # Query soft-deleted items
    deleted_invoices = list(Invoice.objects.filter(c_filter, is_deleted=True).prefetch_related("items").order_by("-deleted_at"))
    for inv in deleted_invoices:
        inv.time_left_str = _format_time_left(inv.deleted_at)

    deleted_customers = list(Customer.objects.filter(c_filter, is_deleted=True).order_by("-deleted_at"))
    for cust in deleted_customers:
        cust.time_left_str = _format_time_left(cust.deleted_at)

    deleted_products = list(Product.objects.filter(c_filter, is_deleted=True).order_by("-deleted_at"))
    for prod in deleted_products:
        prod.time_left_str = _format_time_left(prod.deleted_at)

    deleted_reports = list(SavedReport.objects.filter(c_filter, is_deleted=True).order_by("-deleted_at"))
    for rep in deleted_reports:
        rep.time_left_str = _format_time_left(rep.deleted_at)

    invoices_count = len(deleted_invoices)
    customers_count = len(deleted_customers)
    products_count = len(deleted_products)
    reports_count = len(deleted_reports)
    total_deleted = invoices_count + customers_count + products_count + reports_count

    return render(request, "billing/recycle_bin.html", {
        "active_tab": active_tab,
        "deleted_invoices": deleted_invoices,
        "deleted_customers": deleted_customers,
        "deleted_products": deleted_products,
        "deleted_reports": deleted_reports,
        "invoices_count": invoices_count,
        "customers_count": customers_count,
        "products_count": products_count,
        "reports_count": reports_count,
        "total_deleted": total_deleted,
    })


def recycle_bin_restore(request, item_type, item_id):
    """
    Restores a soft-deleted item back to active records.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")

    item_type = str(item_type).lower().strip()
    if request.method == "POST":
        c_filter = get_client_filter(request)

        if item_type == "invoice":
            inv = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=True).prefetch_related("items"), pk=item_id)
            # Re-deduct catalog stock upon restoration
            for item in inv.items.all():
                if item.product:
                    Product.objects.filter(pk=item.product.id).update(
                        stock_quantity=F("stock_quantity") - item.quantity
                    )
            inv.is_deleted = False
            inv.deleted_at = None
            inv.save(update_fields=["is_deleted", "deleted_at"])

            log_activity(
                request,
                "RECYCLE_BIN_RESTORE",
                f"User '{request.user.username}' restored Invoice #{inv.invoice_number} from Recycle Bin."
            )
            trigger_desktop_sync_safe()
            messages.success(request, f"Invoice #{inv.invoice_number} was restored successfully to active bills.")

        elif item_type == "customer":
            cust = get_object_or_404(Customer.objects.filter(c_filter, is_deleted=True), pk=item_id)
            cust.is_deleted = False
            cust.deleted_at = None
            cust.save(update_fields=["is_deleted", "deleted_at", "updated_at"])

            log_activity(
                request,
                "RECYCLE_BIN_RESTORE",
                f"User '{request.user.username}' restored Customer '{cust.name}' from Recycle Bin."
            )
            trigger_desktop_sync_safe()
            messages.success(request, f"Customer '{cust.name}' was restored successfully to active customers.")

        elif item_type == "product":
            prod = get_object_or_404(Product.objects.filter(c_filter, is_deleted=True), pk=item_id)
            prod.is_deleted = False
            prod.is_active = True
            prod.deleted_at = None
            prod.save(update_fields=["is_deleted", "is_active", "deleted_at", "updated_at"])

            from billing.models import DeletedProduct
            del_prod_q = Q(sku=prod.sku)
            if prod.client:
                del_prod_q &= (Q(client=prod.client) | Q(client__isnull=True))
            DeletedProduct.objects.filter(del_prod_q).delete()

            log_activity(
                request,
                "RECYCLE_BIN_RESTORE",
                f"User '{request.user.username}' restored Product '{prod.display_name}' from Recycle Bin."
            )
            trigger_desktop_sync_safe()
            messages.success(request, f"Product '{prod.display_name}' was restored successfully to inventory.")

        elif item_type == "report":
            rep = get_object_or_404(SavedReport.objects.filter(c_filter, is_deleted=True), pk=item_id)
            rep.is_deleted = False
            rep.deleted_at = None
            rep.save(update_fields=["is_deleted", "deleted_at"])

            log_activity(
                request,
                "RECYCLE_BIN_RESTORE",
                f"User '{request.user.username}' restored Report '{rep.report_name}' from Recycle Bin."
            )
            messages.success(request, f"Report '{rep.report_name}' was restored successfully.")

    tab = "invoices" if item_type == "invoice" else ("customers" if item_type == "customer" else ("products" if item_type == "product" else "reports"))
    return redirect(f"/recycle-bin/?tab={tab}")


def recycle_bin_permanent_delete(request, item_type, item_id):
    """
    Permanently and immediately deletes a single item from the Recycle Bin before the 3-day expiry.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")

    if request.method == "POST":
        c_filter = get_client_filter(request)
        item_type = str(item_type).lower().strip()

        if item_type == "invoice":
            inv = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=True), pk=item_id)
            inv_number = inv.invoice_number
            inv.items.all().delete()
            inv.payments.all().delete()
            inv.delete()
            log_activity(
                request,
                "RECYCLE_BIN_PURGE",
                f"User '{request.user.username}' permanently deleted Invoice #{inv_number}."
            )
            messages.success(request, f"Invoice #{inv_number} was permanently deleted.")

        elif item_type == "customer":
            cust = get_object_or_404(Customer.objects.filter(c_filter, is_deleted=True), pk=item_id)
            name = cust.name
            cust.delete()
            log_activity(
                request,
                "RECYCLE_BIN_PURGE",
                f"User '{request.user.username}' permanently deleted Customer record '{name}'."
            )
            messages.success(request, f"Customer record '{name}' was permanently deleted.")

        elif item_type == "product":
            prod = get_object_or_404(Product.objects.filter(c_filter, is_deleted=True), pk=item_id)
            name = prod.display_name
            sku = prod.sku
            client_u = prod.client

            from billing.models import DeletedProduct
            DeletedProduct.objects.update_or_create(
                sku=sku,
                client=client_u,
                defaults={"name": name, "deleted_at": timezone.now()}
            )
            prod.delete()
            log_activity(
                request,
                "RECYCLE_BIN_PURGE",
                f"User '{request.user.username}' permanently deleted Product '{name}'."
            )
            messages.success(request, f"Product '{name}' was permanently deleted.")

        elif item_type == "report":
            rep = get_object_or_404(SavedReport.objects.filter(c_filter, is_deleted=True), pk=item_id)
            name = rep.report_name
            rep.delete()
            log_activity(
                request,
                "RECYCLE_BIN_PURGE",
                f"User '{request.user.username}' permanently deleted Report '{name}'."
            )
            messages.success(request, f"Report '{name}' was permanently deleted.")

        trigger_desktop_sync_safe()

    return redirect("billing:recycle_bin")


def recycle_bin_empty(request):
    """
    Permanently purges ALL soft-deleted items currently in the Recycle Bin for the client.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")

    if request.method == "POST":
        c_filter = get_client_filter(request)
        invs = Invoice.objects.filter(c_filter, is_deleted=True)
        for inv in invs:
            inv.items.all().delete()
            inv.payments.all().delete()
        invs.delete()

        from billing.models import DeletedProduct
        for p in Product.objects.filter(c_filter, is_deleted=True):
            DeletedProduct.objects.update_or_create(
                sku=p.sku,
                client=p.client,
                defaults={"name": p.display_name, "deleted_at": timezone.now()}
            )

        Customer.objects.filter(c_filter, is_deleted=True).delete()
        Product.objects.filter(c_filter, is_deleted=True).delete()
        SavedReport.objects.filter(c_filter, is_deleted=True).delete()

        log_activity(
            request,
            "RECYCLE_BIN_PURGE",
            f"User '{request.user.username}' emptied the Recycle Bin permanently."
        )
        trigger_desktop_sync_safe()
        messages.success(request, "Recycle Bin was emptied successfully. All deleted records permanently purged.")

    return redirect("billing:recycle_bin")


# ==========================================
# PRODUCT RETURNS & RESTOCKING MANAGEMENT
# ==========================================

def return_search_invoices(request):
    """
    AJAX endpoint to search customer invoices for product return.
    Filters by customer_id and/or query (invoice number or customer details).
    """
    if not request.user.is_authenticated:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)

    c_filter = get_client_filter(request)
    invoices = Invoice.objects.filter(c_filter, is_deleted=False)

    customer_id = request.GET.get("customer_id", "").strip()
    if customer_id:
        invoices = invoices.filter(customer_id=customer_id)

    query = request.GET.get("q", "").strip()
    if query:
        invoices = invoices.filter(
            Q(invoice_number__icontains=query)
            | Q(customer_name__icontains=query)
            | Q(customer_phone__icontains=query)
        )

    invoices = invoices.select_related("customer").order_by("-created_at")[:30]

    data = []
    for inv in invoices:
        data.append({
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "customer_name": inv.customer_name,
            "customer_phone": inv.customer_phone or "",
            "created_at": inv.created_at.strftime("%d-%m-%Y %I:%M %p"),
            "grand_total": float(inv.grand_total),
            "paid_amount": float(inv.paid_amount),
            "balance_amount": float(inv.balance_amount),
            "payment_method": inv.payment_method,
            "payment_status": inv.payment_status,
        })

    return JsonResponse({"success": True, "invoices": data})


def return_get_invoice_items(request):
    """
    AJAX endpoint returning purchased line items for a chosen invoice,
    including already returned quantities and remaining returnable quantities.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)

    c_filter = get_client_filter(request)
    invoice_id = request.GET.get("invoice_id")
    if not invoice_id:
        return JsonResponse({"success": False, "error": "Invoice ID required"}, status=400)

    invoice = get_object_or_404(
        Invoice.objects.filter(c_filter, is_deleted=False).prefetch_related("items__returns"),
        pk=invoice_id
    )

    items_data = []
    for item in invoice.items.all():
        already_ret = float(item.returned_quantity)
        remain_ret = float(item.remaining_returnable_quantity)
        items_data.append({
            "id": item.id,
            "product_id": item.product_id,
            "product_name": item.product_name,
            "sku": item.product_sku,
            "unit": item.unit,
            "unit_price": float(item.unit_price),
            "purchased_quantity": float(item.quantity),
            "total_price": float(item.total_price),
            "already_returned": already_ret,
            "remaining_returnable": remain_ret,
            "can_return": remain_ret > 0,
        })

    inv_data = {
        "id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "customer_name": invoice.customer_name,
        "customer_phone": invoice.customer_phone or "",
        "created_at": invoice.created_at.strftime("%d-%m-%Y %I:%M %p"),
        "grand_total": float(invoice.grand_total),
        "paid_amount": float(invoice.paid_amount),
        "balance_amount": float(invoice.balance_amount),
        "payment_method": invoice.payment_method,
        "payment_status": invoice.payment_status,
    }

    return JsonResponse({"success": True, "invoice": inv_data, "items": items_data})


def return_process(request):
    """
    Processes a product return:
    1. Validates return quantity does not exceed original purchased or remaining returnable quantity.
    2. Calculates refundable value based on original invoice item price * return_quantity.
    3. Adjusts customer pending balance or calculates remaining refund amount based on invoice payment method & outstanding balance.
    4. Automatically restocks inventory by +return_quantity and logs StockLog.
    5. Saves ProductReturn audit record.
    6. Returns real-time JSON or redirects with success message.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"success": False, "error": "Authentication required"}, status=401)

    if request.method != "POST":
        return redirect("billing:dashboard")

    c_filter = get_client_filter(request)
    invoice_id = request.POST.get("invoice_id")
    item_id = request.POST.get("invoice_item_id")
    qty_str = request.POST.get("return_quantity", "1").strip()
    reason = request.POST.get("reason", "").strip()

    invoice = get_object_or_404(Invoice.objects.filter(c_filter, is_deleted=False), pk=invoice_id)
    item = get_object_or_404(InvoiceItem.objects.filter(invoice=invoice), pk=item_id)

    try:
        return_qty = Decimal(qty_str)
        if return_qty <= Decimal("0.00"):
            raise ValueError("Return quantity must be greater than zero.")
    except Exception as e:
        msg = f"Invalid return quantity: {str(e)}"
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": msg}, status=400)
        messages.error(request, msg)
        return redirect("billing:dashboard")

    max_returnable = item.remaining_returnable_quantity
    if return_qty > max_returnable:
        msg = f"Cannot return {return_qty} {item.unit}. Maximum remaining returnable quantity is {max_returnable} {item.unit}."
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": msg}, status=400)
        messages.error(request, msg)
        return redirect("billing:dashboard")

    with transaction.atomic():
        # Calculate refund value
        refund_amount = round(return_qty * item.unit_price, 2)

        # Balance Adjustment vs Cash Refund calculation
        if invoice.balance_amount >= refund_amount:
            # Customer has enough balance due on this bill; wipe off that portion of due!
            balance_reduced = refund_amount
            cash_refunded = Decimal("0.00")
            adj_type = "BALANCE_DUE_REDUCTION"
            invoice.balance_amount -= balance_reduced
            invoice.grand_total = max(Decimal("0.00"), invoice.grand_total - refund_amount)
        elif invoice.balance_amount > Decimal("0.00"):
            # Customer has partial due; wipe out due completely and refund remainder cash/payment!
            balance_reduced = invoice.balance_amount
            cash_refunded = refund_amount - balance_reduced
            adj_type = "PARTIAL_ADJUSTMENT"
            invoice.balance_amount = Decimal("0.00")
            invoice.paid_amount = max(Decimal("0.00"), invoice.paid_amount - cash_refunded)
            invoice.grand_total = max(Decimal("0.00"), invoice.grand_total - refund_amount)
        else:
            # Bill was fully paid; full refund issued to customer!
            balance_reduced = Decimal("0.00")
            cash_refunded = refund_amount
            adj_type = "CASH_REFUND"
            invoice.paid_amount = max(Decimal("0.00"), invoice.paid_amount - cash_refunded)
            invoice.grand_total = max(Decimal("0.00"), invoice.grand_total - refund_amount)

        # Update invoice payment status
        if invoice.balance_amount == Decimal("0.00"):
            invoice.payment_status = "Paid"
        elif invoice.paid_amount > Decimal("0.00"):
            invoice.payment_status = "Partial"
        else:
            invoice.payment_status = "Pending"
        invoice.save()

        # Stock Restoration & StockLog
        product_obj = item.product
        new_stock = None
        user_name = request.user.username if request.user.is_authenticated else "Operator"
        if product_obj:
            old_stock = product_obj.stock_quantity
            new_stock = old_stock + return_qty
            product_obj.stock_quantity = new_stock
            product_obj.save(update_fields=["stock_quantity", "updated_at"])

            try:
                StockLog.objects.create(
                    product=product_obj,
                    change_type="PRODUCT_RETURN",
                    quantity_change=return_qty,
                    previous_quantity=old_stock,
                    new_quantity=new_stock,
                    invoice=invoice,
                    notes=f"Customer return: {return_qty} {item.unit} from invoice #{invoice.invoice_number}",
                    created_by=user_name,
                )
            except Exception:
                pass

        # Create ProductReturn audit record
        ret_number = ProductReturn.generate_return_number()
        ret_record = ProductReturn.objects.create(
            return_number=ret_number,
            client=invoice.client,
            customer=invoice.customer,
            customer_name=invoice.customer_name,
            customer_phone=invoice.customer_phone,
            invoice=invoice,
            invoice_item=item,
            product=product_obj,
            product_name=item.product_name,
            product_sku=item.product_sku,
            unit=item.unit,
            unit_price=item.unit_price,
            return_quantity=return_qty,
            refund_amount=refund_amount,
            balance_reduced=balance_reduced,
            cash_refunded=cash_refunded,
            adjustment_type=adj_type,
            reason=reason or "Customer product return",
            created_by=user_name,
        )

        # Negative payment record if cash was refunded
        if cash_refunded > Decimal("0.00"):
            PaymentRecord.objects.create(
                invoice=invoice,
                amount=-cash_refunded,
                payment_method=invoice.payment_method,
                notes=f"Refund payout for returned item ({ret_number})"
            )

        # Audit log
        log_activity(
            request,
            "PRODUCT_RETURN",
            f"Processed return #{ret_number} for bill #{invoice.invoice_number} ({invoice.customer_name}). "
            f"Returned {return_qty} {item.unit} of '{item.product_name}'. Total Refund: ₹{refund_amount} "
            f"(Balance Adjusted: ₹{balance_reduced}, Cash Refunded: ₹{cash_refunded})."
        )

        trigger_desktop_sync_safe()

    success_msg = (
        f"Return #{ret_number} confirmed! Restocked {return_qty} {item.unit} of '{item.product_name}'. "
        + (f"Deducted ₹{balance_reduced} from customer pending balance. " if balance_reduced > 0 else "")
        + (f"Refunded ₹{cash_refunded} to customer." if cash_refunded > 0 else "")
    )

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({
            "success": True,
            "message": success_msg,
            "return_number": ret_number,
            "refund_amount": float(refund_amount),
            "balance_reduced": float(balance_reduced),
            "cash_refunded": float(cash_refunded),
            "new_stock": float(new_stock) if new_stock is not None else None,
            "invoice_balance": float(invoice.balance_amount),
            "invoice_grand_total": float(invoice.grand_total),
        })

    messages.success(request, success_msg)
    return redirect("billing:dashboard")


def return_cancel(request, return_id):
    """
    Safely cancels/reverses a product return:
    - Decrements the restored stock.
    - Restores the invoice balance and grand total.
    - Soft-deletes the ProductReturn record.
    """
    if not request.user.is_authenticated:
        return redirect("billing:login")

    if request.method == "POST":
        c_filter = get_client_filter(request)
        ret_record = get_object_or_404(
            ProductReturn.objects.filter(c_filter, is_deleted=False).select_related("invoice", "product"),
            pk=return_id
        )

        with transaction.atomic():
            invoice = ret_record.invoice
            # Reverse invoice adjustments
            invoice.grand_total += ret_record.refund_amount
            invoice.balance_amount += ret_record.balance_reduced
            invoice.paid_amount += ret_record.cash_refunded
            if invoice.balance_amount == Decimal("0.00"):
                invoice.payment_status = "Paid"
            elif invoice.paid_amount > Decimal("0.00"):
                invoice.payment_status = "Partial"
            else:
                invoice.payment_status = "Pending"
            invoice.save()

            # Reverse stock restoration
            if ret_record.product:
                old_stock = ret_record.product.stock_quantity
                new_stock = max(Decimal("0.00"), old_stock - ret_record.return_quantity)
                ret_record.product.stock_quantity = new_stock
                ret_record.product.save(update_fields=["stock_quantity", "updated_at"])

                StockLog.objects.create(
                    product=ret_record.product,
                    change_type="MANUAL_ADJUSTMENT",
                    quantity_change=-ret_record.return_quantity,
                    previous_quantity=old_stock,
                    new_quantity=new_stock,
                    invoice=invoice,
                    notes=f"Reversed product return #{ret_record.return_number}",
                    created_by=request.user.username,
                )

            # Soft delete return record
            ret_record.is_deleted = True
            ret_record.save(update_fields=["is_deleted"])

            log_activity(
                request,
                "PRODUCT_RETURN_CANCEL",
                f"Reversed product return #{ret_record.return_number} for bill #{invoice.invoice_number}."
            )
            trigger_desktop_sync_safe()
            messages.success(request, f"Product return #{ret_record.return_number} was successfully reversed.")

    return redirect("billing:dashboard")


@admin_required
def admin_backup_database(request):
    """
    Creates an offline timestamped backup of the local SQLite database and serves it as a downloadable file.
    """
    import shutil
    from django.http import FileResponse

    db_path = getattr(settings, "DATABASES", {}).get("default", {}).get("NAME")
    if not db_path or not Path(db_path).exists():
        messages.error(request, "Database file not found.")
        return redirect("billing:admin_panel")

    backups_dir = Path(settings.BASE_DIR).parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_filename = f"billing_local_backup_{ts}.sqlite3"
    backup_file_path = backups_dir / backup_filename

    shutil.copy2(db_path, backup_file_path)

    log_activity(
        request,
        "DB_BACKUP",
        f"Administrator created database backup: {backup_filename}"
    )

    if request.GET.get("download") == "1":
        return FileResponse(open(backup_file_path, "rb"), as_attachment=True, filename=backup_filename)

    messages.success(request, f"Database backup created successfully: {backup_filename}")
    return redirect("billing:admin_panel")


@admin_required
def admin_restore_database(request):
    """
    Restores the local database from an uploaded .sqlite3 file or a selected backup.
    Takes a pre-restore safety snapshot before applying the restore.
    """
    import shutil
    import sqlite3
    import time

    if request.method == "POST":
        uploaded_file = request.FILES.get("backup_file")
        selected_backup = request.POST.get("selected_backup_filename", "").strip()

        db_path = Path(getattr(settings, "DATABASES", {}).get("default", {}).get("NAME"))
        backups_dir = Path(settings.BASE_DIR).parent / "backups"
        backups_dir.mkdir(parents=True, exist_ok=True)

        source_file = None

        if uploaded_file:
            temp_path = backups_dir / f"temp_upload_{int(time.time())}.sqlite3"
            with open(temp_path, "wb") as f:
                for chunk in uploaded_file.chunks():
                    f.write(chunk)
            source_file = temp_path
        elif selected_backup:
            chosen = backups_dir / selected_backup
            if chosen.exists() and chosen.is_file():
                source_file = chosen

        if not source_file or not source_file.exists():
            messages.error(request, "Please select or upload a valid .sqlite3 database backup file.")
            return redirect("billing:admin_panel")

        # Validate that the file is a valid SQLite database with required tables
        try:
            conn = sqlite3.connect(str(source_file))
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [row[0] for row in cur.fetchall()]
            conn.close()
            if "billing_invoice" not in tables or "billing_product" not in tables or "auth_user" not in tables:
                messages.error(request, "Invalid backup file: Missing essential billing tables.")
                return redirect("billing:admin_panel")
        except Exception as e:
            messages.error(request, f"Corrupted or invalid SQLite backup file: {e}")
            return redirect("billing:admin_panel")

        # 1. Pre-restore safety backup of current database
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        pre_restore_snap = backups_dir / f"pre_restore_safety_{ts}.sqlite3"
        try:
            shutil.copy2(db_path, pre_restore_snap)
        except Exception:
            pass

        # 2. Restore database file
        try:
            from django.db import connection
            connection.close()
            shutil.copy2(source_file, db_path)

            # Keep parent copy in sync
            root_db = Path(settings.BASE_DIR).parent / "billing_local.sqlite3"
            if root_db.resolve() != db_path.resolve():
                shutil.copy2(source_file, root_db)

            log_activity(
                request,
                "DB_RESTORE",
                f"Administrator restored database from: {source_file.name}"
            )
            messages.success(request, f"Database successfully restored from '{source_file.name}'! All records reloaded.")
        except Exception as err:
            messages.error(request, f"Error restoring database: {err}")

    return redirect("billing:admin_panel")


# ==========================================
# PURCHASE DATA & SUPPLIER LEDGER MODULE
# ==========================================

def _get_filtered_purchases(request):
    """Shared filter & KPI aggregation helper for Purchase list, CSV, and PDF exports."""
    c_filter = get_client_filter(request)
    qs = Purchase.objects.filter(c_filter, is_deleted=False).select_related("supplier").prefetch_related("items", "items__product").order_by("-purchase_date", "-created_at")

    search = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()
    method_filter = request.GET.get("method", "").strip()
    start_date_str = request.GET.get("start_date", "").strip()
    end_date_str = request.GET.get("end_date", "").strip()

    if search:
        qs = qs.filter(
            Q(purchase_number__icontains=search)
            | Q(supplier_name__icontains=search)
            | Q(supplier_company_name__icontains=search)
            | Q(mobile__icontains=search)
            | Q(gstin__icontains=search)
            | Q(invoice_number__icontains=search)
        )
    if status_filter:
        qs = qs.filter(payment_status=status_filter)
    if method_filter:
        qs = qs.filter(payment_method=method_filter)

    if start_date_str:
        try:
            s_dt = datetime.strptime(start_date_str, "%Y-%m-%d").date()
            qs = qs.filter(purchase_date__gte=s_dt)
        except Exception:
            pass
    if end_date_str:
        try:
            e_dt = datetime.strptime(end_date_str, "%Y-%m-%d").date()
            qs = qs.filter(purchase_date__lte=e_dt)
        except Exception:
            pass

    agg = qs.aggregate(
        total_amount=Sum("total_amount"),
        total_paid=Sum("paid_amount"),
        total_pending=Sum("balance_amount"),
        count=Count("id"),
    )

    today = timezone.localdate()
    month_total = Purchase.objects.filter(
        c_filter, is_deleted=False, purchase_date__gte=today.replace(day=1), purchase_date__lte=today
    ).aggregate(total=Sum("total_amount"))["total"] or Decimal("0.00")

    summary = {
        "count": agg["count"] or 0,
        "total_amount": agg["total_amount"] or Decimal("0.00"),
        "total_paid": agg["total_paid"] or Decimal("0.00"),
        "total_pending": agg["total_pending"] or Decimal("0.00"),
        "month_total": month_total,
    }
    return {
        "purchases_qs": qs,
        "summary": summary,
        "search": search,
        "status_filter": status_filter,
        "method_filter": method_filter,
        "start_date": start_date_str,
        "end_date": end_date_str,
    }


def _populate_purchase_items(request, purchase, update_stock=False, user_name="Staff"):
    """Parses line items from POST, saves PurchaseItem rows, and returns (subtotal, tax_amount, item_count)."""
    product_ids = request.POST.getlist("product_id[]")
    item_names = request.POST.getlist("item_name[]")
    units = request.POST.getlist("unit[]")
    unit_prices = request.POST.getlist("unit_price[]")
    quantities = request.POST.getlist("quantity[]")
    tax_percents = request.POST.getlist("tax_percent[]")

    row_count = max(len(product_ids), len(item_names))
    subtotal = Decimal("0.00")
    total_tax = Decimal("0.00")
    added = 0

    for i in range(row_count):
        pid = str(product_ids[i]).strip() if i < len(product_ids) and product_ids[i] else ""
        custom_name = str(item_names[i]).strip() if i < len(item_names) and item_names[i] else ""
        qty = parse_decimal(quantities[i] if i < len(quantities) else "1", "1")
        if qty <= Decimal("0.00"):
            continue

        prod = Product.objects.filter(pk=int(pid)).first() if (pid and pid.isdigit()) else None
        if prod:
            title = custom_name or prod.display_name
            sku = prod.sku
            unit = (units[i].strip() if i < len(units) and units[i] else "") or prod.unit
            rate = parse_decimal(unit_prices[i] if i < len(unit_prices) else str(prod.cost_price or prod.price), str(prod.cost_price or "0.00"))
            tax_pct = parse_decimal(tax_percents[i] if i < len(tax_percents) else str(prod.tax_percent), "0.00")
        elif custom_name:
            title = custom_name
            sku = ""
            unit = (units[i].strip() if i < len(units) and units[i] else "") or "Pcs"
            rate = parse_decimal(unit_prices[i] if i < len(unit_prices) else "0.00", "0.00")
            tax_pct = parse_decimal(tax_percents[i] if i < len(tax_percents) else "0.00", "0.00")
        else:
            continue

        line_sub = rate * qty
        line_tax = (line_sub * tax_pct) / Decimal("100.00") if tax_pct > Decimal("0.00") else Decimal("0.00")
        line_total = line_sub + line_tax
        subtotal += line_sub
        total_tax += line_tax
        added += 1

        PurchaseItem.objects.create(
            purchase=purchase,
            product=prod,
            item_name=title,
            item_sku=sku,
            unit=unit,
            unit_price=rate,
            quantity=qty,
            tax_percent=tax_pct,
            tax_amount=line_tax,
            total_price=line_total,
        )

        if update_stock and prod:
            old_qty = prod.stock_quantity
            new_qty = old_qty + qty
            prod.stock_quantity = new_qty
            if rate > Decimal("0.00"):
                prod.cost_price = rate
            prod.save(update_fields=["stock_quantity", "cost_price", "updated_at"])
            StockLog.objects.create(
                product=prod,
                change_type="RESTOCK",
                quantity_change=qty,
                previous_quantity=old_qty,
                new_quantity=new_qty,
                supplier=purchase.supplier,
                supplier_name=purchase.supplier_company_name or purchase.supplier_name,
                supplier_invoice_no=purchase.invoice_number,
                notes=f"Purchase #{purchase.purchase_number} from {purchase.supplier_company_name or purchase.supplier_name}",
                created_by=user_name,
            )

    return subtotal, total_tax, added


def purchase_list(request):
    """Professional Purchase Data & Supplier Payables Dashboard."""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    c_filter = get_client_filter(request)
    filtered = _get_filtered_purchases(request)
    products = Product.objects.filter(c_filter, is_active=True, is_deleted=False).order_by("name_tamil", "name")
    suppliers = Supplier.objects.filter(c_filter, is_deleted=False).order_by("company_name")
    return render(request, "billing/purchases.html", {
        "purchases": filtered["purchases_qs"][:200],
        "summary": filtered["summary"],
        "search": filtered["search"],
        "status_filter": filtered["status_filter"],
        "method_filter": filtered["method_filter"],
        "start_date": filtered["start_date"],
        "end_date": filtered["end_date"],
        "products": products,
        "suppliers": suppliers,
        "today_date_str": timezone.localdate().strftime("%Y-%m-%d"),
    })


def purchase_add(request):
    """Creates a new professional supplier Purchase Bill with optional automatic stock inward."""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    if request.method == "POST":
        c_filter = get_client_filter(request)
        client_user = get_client_user(request)
        supplier_id = request.POST.get("supplier_id", "").strip()
        sup_obj = Supplier.objects.filter(c_filter, is_deleted=False, pk=int(supplier_id)).first() if supplier_id.isdigit() else None

        supplier_name = request.POST.get("supplier_name", "").strip() or (sup_obj.company_name if sup_obj else "Vendor")
        supplier_phone = request.POST.get("supplier_phone", "").strip() or (sup_obj.mobile if sup_obj else "")
        supplier_gstin = request.POST.get("supplier_gstin", "").strip() or (sup_obj.gstin if sup_obj else "")
        supplier_address = request.POST.get("supplier_address", "").strip() or (sup_obj.billing_address if sup_obj else "")
        invoice_ref = request.POST.get("invoice_ref", "").strip()
        purchase_date_str = request.POST.get("purchase_date", "").strip()
        try:
            pur_date = datetime.strptime(purchase_date_str[:10], "%Y-%m-%d").date() if purchase_date_str else timezone.localdate()
        except Exception:
            pur_date = timezone.localdate()
        payment_method = request.POST.get("payment_method", "Cash")
        discount_amount = parse_decimal(request.POST.get("discount_amount", "0"), "0.00")
        manual_total_str = request.POST.get("total_amount", "").strip()
        paid_amount_str = request.POST.get("paid_amount", "").strip()
        notes = request.POST.get("notes", "").strip()
        update_stock = request.POST.get("update_stock") in ("1", "true", "on", "yes")
        custom_po_num = request.POST.get("purchase_number", "").strip()

        with transaction.atomic():
            po_num = custom_po_num or Purchase.generate_purchase_number(user=client_user)
            if Purchase.objects.filter(purchase_number=po_num).exists():
                po_num = Purchase.generate_purchase_number(user=client_user)

            purchase = Purchase.objects.create(
                purchase_number=po_num,
                client=client_user,
                supplier=sup_obj,
                supplier_name=supplier_name,
                supplier_company_name=supplier_name,
                contact_person=sup_obj.contact_person if sup_obj else "",
                mobile=supplier_phone,
                email=sup_obj.email if sup_obj else "",
                gstin=supplier_gstin,
                billing_address=supplier_address,
                state=sup_obj.state if sup_obj else "Tamil Nadu",
                state_code=sup_obj.state_code if sup_obj else "33",
                invoice_number=invoice_ref,
                purchase_date=pur_date,
                payment_method=payment_method,
                payment_status="Pending",
                notes=notes,
                created_at=parse_bill_datetime(purchase_date_str),
            )

            subtotal, total_tax, added_items = _populate_purchase_items(
                request, purchase, update_stock=update_stock, user_name=request.user.username
            )

            if added_items > 0:
                computed_total = max(Decimal("0.00"), subtotal + total_tax - discount_amount)
                total_amount = parse_decimal(manual_total_str, str(computed_total)) if manual_total_str else computed_total
            else:
                total_amount = max(Decimal("0.00"), parse_decimal(manual_total_str, "0.00"))
                subtotal = total_amount

            if payment_method == "Credit":
                paid_amount = parse_decimal(paid_amount_str, "0.00") if paid_amount_str else Decimal("0.00")
            elif paid_amount_str != "":
                paid_amount = parse_decimal(paid_amount_str, str(total_amount))
            else:
                paid_amount = total_amount

            purchase.subtotal = subtotal
            purchase.tax_amount = total_tax
            purchase.discount_amount = discount_amount
            purchase.total_amount = total_amount
            purchase.paid_amount = paid_amount
            purchase.save()

        log_activity(
            request,
            "PURCHASE_ADD",
            f"Recorded Purchase #{purchase.purchase_number} from '{purchase.supplier_name}'. Total: ₹{purchase.total_amount}, Paid: ₹{purchase.paid_amount}, Balance: ₹{purchase.balance_amount}"
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Purchase #{purchase.purchase_number} recorded successfully! Total: ₹{purchase.total_amount:.2f}")
    return redirect("billing:purchase_list")


def purchase_edit(request, purchase_id):
    """Updates an existing Purchase record, supplier details, amounts, and items."""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    c_filter = get_client_filter(request)
    purchase = get_object_or_404(Purchase.objects.filter(c_filter, is_deleted=False), pk=purchase_id)

    if request.method == "POST":
        sup_name = request.POST.get("supplier_name", "").strip() or purchase.supplier_name
        purchase.supplier_name = sup_name
        purchase.supplier_company_name = sup_name
        purchase.mobile = request.POST.get("supplier_phone", "").strip()
        purchase.gstin = request.POST.get("supplier_gstin", "").strip()
        purchase.billing_address = request.POST.get("supplier_address", "").strip()
        purchase.invoice_number = request.POST.get("invoice_ref", "").strip()
        purchase.payment_method = request.POST.get("payment_method", purchase.payment_method)
        purchase_date_str = request.POST.get("purchase_date", "").strip()
        if purchase_date_str:
            try:
                purchase.purchase_date = datetime.strptime(purchase_date_str[:10], "%Y-%m-%d").date()
            except Exception:
                pass
            purchase.created_at = parse_bill_datetime(purchase_date_str)
        discount_amount = parse_decimal(request.POST.get("discount_amount", "0"), "0.00")
        manual_total_str = request.POST.get("total_amount", "").strip()
        paid_amount_str = request.POST.get("paid_amount", "").strip()
        purchase.notes = request.POST.get("notes", "").strip()

        with transaction.atomic():
            if request.POST.getlist("item_name[]") or request.POST.getlist("product_id[]"):
                purchase.items.all().delete()
                subtotal, total_tax, added_items = _populate_purchase_items(
                    request, purchase, update_stock=False, user_name=request.user.username
                )
            else:
                subtotal, total_tax, added_items = purchase.subtotal, purchase.tax_amount, 0

            if added_items > 0:
                computed_total = max(Decimal("0.00"), subtotal + total_tax - discount_amount)
                total_amount = parse_decimal(manual_total_str, str(computed_total)) if manual_total_str else computed_total
            else:
                total_amount = max(Decimal("0.00"), parse_decimal(manual_total_str, str(purchase.total_amount)))
                subtotal = total_amount

            paid_amount = parse_decimal(paid_amount_str, str(purchase.paid_amount)) if paid_amount_str != "" else purchase.paid_amount

            purchase.subtotal = subtotal
            purchase.tax_amount = total_tax
            purchase.discount_amount = discount_amount
            purchase.total_amount = total_amount
            purchase.paid_amount = paid_amount
            purchase.save()

        log_activity(
            request,
            "PURCHASE_EDIT",
            f"Updated Purchase #{purchase.purchase_number} ({purchase.supplier_name}). Total: ₹{purchase.total_amount}, Paid: ₹{purchase.paid_amount}"
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Purchase #{purchase.purchase_number} updated successfully!")
    return redirect("billing:purchase_list")


def purchase_pay(request, purchase_id):
    """Records a payment toward an unpaid/partial supplier Purchase Bill."""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    if request.method == "POST":
        c_filter = get_client_filter(request)
        purchase = get_object_or_404(Purchase.objects.filter(c_filter, is_deleted=False), pk=purchase_id)
        pay_amt = parse_decimal(request.POST.get("amount", "0"), "0.00")
        pay_method = request.POST.get("payment_method", purchase.payment_method)
        pay_note = request.POST.get("notes", "").strip()

        if pay_amt > Decimal("0.00"):
            purchase.paid_amount += pay_amt
            purchase.payment_method = pay_method
            if pay_note:
                purchase.notes = f"{purchase.notes}\nPaid ₹{pay_amt} via {pay_method} ({pay_note})".strip()
            purchase.save()
            log_activity(
                request,
                "PURCHASE_EDIT",
                f"Recorded supplier payment of ₹{pay_amt} for Purchase #{purchase.purchase_number} via {pay_method}."
            )
            trigger_desktop_sync_safe()
            messages.success(request, f"Recorded ₹{pay_amt:.2f} payment for Purchase #{purchase.purchase_number}.")
        else:
            messages.error(request, "Payment amount must be greater than 0.")
    return redirect("billing:purchase_list")


def purchase_delete(request, purchase_id):
    """Soft-deletes a Purchase bill to the Recycle Bin."""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    if request.method == "POST":
        c_filter = get_client_filter(request)
        purchase = get_object_or_404(Purchase.objects.filter(c_filter, is_deleted=False), pk=purchase_id)
        purchase.is_deleted = True
        purchase.deleted_at = timezone.now()
        purchase.save(update_fields=["is_deleted", "deleted_at", "updated_at"])
        log_activity(
            request,
            "PURCHASE_DELETE",
            f"Moved Purchase #{purchase.purchase_number} ({purchase.supplier_name}) to Recycle Bin."
        )
        trigger_desktop_sync_safe()
        messages.success(request, f"Purchase #{purchase.purchase_number} deleted.")
    return redirect("billing:purchase_list")


def purchase_export_csv(request):
    """Exports filtered Purchase Ledger as Excel-compatible CSV (UTF-8 BOM)."""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    filtered = _get_filtered_purchases(request)
    purchases = filtered["purchases_qs"]

    response = HttpResponse(content_type="text/csv; charset=utf-8-sig")
    response["Content-Disposition"] = f'attachment; filename="purchases_{timezone.localdate().strftime("%Y%m%d")}.csv"'
    writer = csv.writer(response)
    writer.writerow([
        "Purchase No", "Date", "Supplier Name", "Supplier Phone", "Supplier GSTIN",
        "Supplier Invoice Ref", "Subtotal", "Tax", "Discount", "Total Amount",
        "Paid Amount", "Balance Due", "Payment Mode", "Status", "Notes"
    ])
    for pur in purchases:
        writer.writerow([
            pur.purchase_number,
            pur.purchase_date.strftime("%Y-%m-%d") if pur.purchase_date else (timezone.localtime(pur.created_at).strftime("%Y-%m-%d") if pur.created_at else ""),
            pur.supplier_company_name or pur.supplier_name,
            pur.mobile,
            pur.gstin,
            pur.invoice_number,
            f"{pur.subtotal:.2f}",
            f"{pur.tax_amount:.2f}",
            f"{pur.discount_amount:.2f}",
            f"{pur.total_amount:.2f}",
            f"{pur.paid_amount:.2f}",
            f"{pur.balance_amount:.2f}",
            pur.payment_method,
            pur.payment_status,
            pur.notes,
        ])
    return response


def purchase_export_pdf(request):
    """Exports filtered Purchase Register & Payables Statement as A4 PDF."""
    if not request.user.is_authenticated:
        return redirect("billing:login")
    filtered = _get_filtered_purchases(request)
    purchases = list(filtered["purchases_qs"][:500])
    company = CompanySettings.get_settings()
    profile = getattr(request.user, "profile", None)
    period_label = "All Purchases"
    if filtered["start_date"] or filtered["end_date"]:
        period_label = f"{filtered['start_date'] or 'Start'} to {filtered['end_date'] or 'Today'}"
    pdf_bytes = generate_purchase_report_pdf(purchases, company, filtered["summary"], period_label=period_label, user_profile=profile)
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="Purchase_Report_{timezone.localdate().strftime("%Y%m%d")}.pdf"'
    return response



