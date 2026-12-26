from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework.schemas import get_schema_view
from rest_framework.renderers import JSONOpenAPIRenderer
from . import views, api_views

app_name = "billing"

router = DefaultRouter()
router.register(r"products", api_views.ProductViewSet, basename="api-products")
router.register(r"customers", api_views.CustomerViewSet, basename="api-customers")
router.register(r"invoices", api_views.InvoiceViewSet, basename="api-invoices")

urlpatterns = [
    # Authentication (Login only, Max 5 concurrent sessions)
    path("login/", views.login_view, name="login"),
    path("login/resend-otp/", views.resend_device_otp, name="resend_device_otp"),
    path("logout/", views.logout_view, name="logout"),

    # Dashboard & Dedicated Quick Billing Terminal & Client Data Cleanup
    path("", views.dashboard, name="dashboard"),
    path("client-module/", views.client_module_view, name="client_module"),
    path("client-module/status/", views.client_quick_status_api, name="client_quick_status_api"),
    path("billing/", views.billing_page, name="billing_page"),
    path("quick-bill/", views.quick_bill_create, name="quick_bill_create"),
    path("delete-data/", views.client_delete_data, name="client_delete_data"),

    # Invoices & Receipts & Payments & Offers/Discounts & Edit/Alter
    path("invoices/", views.invoice_list, name="invoice_list"),
    path("invoices/create/", views.billing_page, name="invoice_create"),
    path("invoices/<int:invoice_id>/", views.invoice_detail, name="invoice_detail"),
    path("invoices/<int:invoice_id>/edit/", views.invoice_edit, name="invoice_edit"),
    path("invoices/<int:invoice_id>/delete/", views.invoice_delete, name="invoice_delete"),
    path("invoices/<int:invoice_id>/download/", views.invoice_download_pdf, name="invoice_download_pdf"),
    path("invoices/<int:invoice_id>/pay/", views.invoice_update_payment, name="invoice_update_payment"),
    path("invoices/<int:invoice_id>/discount/", views.invoice_apply_discount, name="invoice_apply_discount"),

    # Product Returns & Exchanges & Inventory Restocking
    path("returns/search-invoices/", views.return_search_invoices, name="return_search_invoices"),
    path("returns/invoice-items/", views.return_get_invoice_items, name="return_invoice_items"),
    path("returns/invoice-items/get/", views.return_get_invoice_items, name="return_get_invoice_items"),
    path("returns/process/", views.return_process, name="return_process"),
    path("returns/cancel/<int:return_id>/", views.return_cancel, name="return_cancel"),

    # Recycle Bin / Deleted Items (3-Day Recovery Lifecycle)
    path("recycle-bin/", views.recycle_bin_view, name="recycle_bin"),
    path("recycle-bin/restore/<str:item_type>/<int:item_id>/", views.recycle_bin_restore, name="recycle_bin_restore"),
    path("recycle-bin/permanent-delete/<str:item_type>/<int:item_id>/", views.recycle_bin_permanent_delete, name="recycle_bin_permanent_delete"),
    path("recycle-bin/empty/", views.recycle_bin_empty, name="recycle_bin_empty"),

    # Customer Account Statements (Selected Date Range)
    path("customers/<int:customer_id>/statement/", views.customer_statement_view, name="customer_statement"),
    path("customers/<int:customer_id>/statement/pdf/", views.customer_statement_pdf, name="customer_statement_pdf"),

    # Admin Panel (Users Management, Company Profile/Branding & Activity Logs - Strict Admin Only)
    path("admin-module/", views.admin_module_view, name="admin_module"),
    path("admin-module/db-health/", views.admin_db_health_api, name="admin_db_health_api"),
    path("admin-panel/", views.admin_panel, name="admin_panel"),
    path("admin-quick-unlock/", views.admin_quick_unlock, name="admin_quick_unlock"),
    path("admin-panel/company/", views.company_settings_update, name="company_settings_update"),
    path("admin-panel/lock-client/", views.admin_lock_client_login, name="admin_lock_client_login"),
    path("admin-panel/purge-45-days/", views.run_45day_purge, name="run_45day_purge"),
    path("admin-panel/users/create/", views.admin_user_create, name="admin_user_create"),
    path("admin-panel/users/<int:user_id>/edit/", views.admin_user_edit, name="admin_user_edit"),
    path("admin-panel/users/<int:user_id>/delete/", views.admin_client_delete, name="admin_client_delete"),
    path("admin-panel/change-credentials/", views.admin_change_credentials, name="admin_change_credentials"),
    path("admin-panel/backup-database/", views.admin_backup_database, name="admin_backup_database"),
    path("admin-panel/restore-database/", views.admin_restore_database, name="admin_restore_database"),
    path("admin-panel/users/<int:user_id>/password/", views.admin_user_password_change, name="admin_user_password_change"),
    path("admin-panel/clients/<int:client_id>/wipe-db/", views.admin_wipe_client_database, name="admin_wipe_client_database"),
    path("admin-panel/sessions/<int:session_id>/revoke/", views.admin_revoke_device_session, name="admin_revoke_device_session"),
    path("admin-panel/devices/<int:device_id>/revoke/", views.admin_revoke_registered_device, name="admin_revoke_registered_device"),
    path("admin-panel/devices/<int:device_id>/approve/", views.admin_approve_device_otp, name="admin_approve_device_otp"),
    path("admin-panel/devices/<int:device_id>/reject/", views.admin_reject_device_otp, name="admin_reject_device_otp"),
    path("admin-panel/devices/<int:device_id>/send-email/", views.admin_send_device_otp_email, name="admin_send_device_otp_email"),
    path("admin-panel/smtp-settings/", views.admin_save_smtp_settings, name="admin_save_smtp_settings"),
    path("admin-panel/users/<int:user_id>/device-limit/", views.admin_update_device_limit, name="admin_update_device_limit"),
    path("admin-panel/data/download-all/", views.admin_download_all_data, name="admin_download_all_data"),
    path("admin-panel/customers/<int:customer_id>/delete/", views.admin_delete_customer_or_data, name="admin_delete_customer_or_data"),
    path("admin-panel/activity/export-txt/", views.admin_export_activity_log_txt, name="admin_export_activity_log_txt"),

    # Products (Add, Edit, Update, Remove, Add Category)
    path("products/", views.product_list, name="product_list"),
    path("products/add/", views.product_add, name="product_add"),
    path("products/category/add/", views.category_add, name="category_add"),
    path("products/category/delete/", views.category_delete, name="category_delete"),
    path("products/<int:product_id>/edit/", views.product_edit, name="product_edit"),
    path("products/<int:product_id>/delete/", views.product_delete, name="product_delete"),

    # Stock Management
    path("stock/", views.stock_management, name="stock_management"),
    path("stock/add/", views.stock_add_inward, name="stock_add_inward"),
    path("stock/<int:product_id>/adjust/", views.stock_adjust_quantity, name="stock_adjust_quantity"),
    path("stock/export-csv/", views.stock_export_csv, name="stock_export_csv"),

    # Purchases & Supplier Payables
    path("purchases/", views.purchase_list, name="purchase_list"),
    path("purchases/add/", views.purchase_add, name="purchase_add"),
    path("purchases/<int:purchase_id>/edit/", views.purchase_edit, name="purchase_edit"),
    path("purchases/<int:purchase_id>/pay/", views.purchase_pay, name="purchase_pay"),
    path("purchases/<int:purchase_id>/delete/", views.purchase_delete, name="purchase_delete"),
    path("purchases/export-csv/", views.purchase_export_csv, name="purchase_export_csv"),
    path("purchases/export-pdf/", views.purchase_export_pdf, name="purchase_export_pdf"),

    # Statements & Reports (Daily / Weekly / Monthly / Custom Statements & CSV/PDF Exports)
    path("reports/", views.reports_dashboard_view, name="reports_dashboard"),
    path("reports/view/", views.reports_dashboard_view, name="reports"),
    path("reports/export-csv/", views.reports_export_csv, name="reports_export_csv"),
    path("reports/export-pdf/", views.reports_export_pdf, name="reports_export_pdf"),

    # Own Shop Bills (Legacy Route -> Redirects to Statements & Reports)
    path("shop-bills/", views.shop_bills, name="shop_bills"),
    path("shop-bills/export-csv/", views.shop_bills_export_csv, name="shop_bills_export_csv"),

    # Client Profile & Branches Management
    path("profile/", views.client_profile_view, name="client_profile"),
    path("profile/branches/add/", views.client_branch_add, name="client_branch_add"),
    path("profile/branches/<int:branch_id>/edit/", views.client_branch_edit, name="client_branch_edit"),
    path("profile/branches/<int:branch_id>/delete/", views.client_branch_delete, name="client_branch_delete"),

    # Software Updates (Admin Publish & Client Apply / Reject)
    path("admin-panel/updates/publish/", views.admin_publish_software_update, name="admin_publish_software_update"),
    path("software-update/apply/", views.client_apply_software_update, name="client_apply_software_update"),
    path("software-update/reject/", views.client_reject_software_update, name="client_reject_software_update"),

    # Client Active Devices Management & Manual Remote Logout
    path("client/devices/logout/<int:session_id>/", views.client_logout_device, name="client_logout_device"),
    path("client/devices/logout-all-others/", views.client_logout_all_other_devices, name="client_logout_all_other_devices"),
    path("api/client/devices/", views.api_client_devices, name="api_client_devices"),

    # Customers (Directory, Ledger, Statement, Manual Delete, CSV Exports)
    path("customer-module/", views.customer_module_view, name="customer_module"),
    path("customer-module/metrics/", views.customer_quick_metrics_api, name="customer_quick_metrics_api"),
    path("customers/", views.customer_list, name="customer_list"),
    path("customers/add/", views.customer_add, name="customer_add"),
    path("customers/<int:customer_id>/edit/", views.customer_edit, name="customer_edit"),
    path("customers/<int:customer_id>/delete/", views.customer_delete, name="customer_delete"),
    path("customers/<int:customer_id>/export-csv/", views.customer_export_csv, name="customer_export_csv"),
    path("customers/export-all-csv/", views.customers_export_all_csv, name="customers_export_all_csv"),

    # Buyers & Suppliers Management (Directory, Stock Purchases, GSTIN & Mobile Search)
    path("suppliers/", views.supplier_list, name="supplier_list"),
    path("suppliers/export-csv/", views.supplier_export_csv, name="supplier_export_csv"),
    path("suppliers/export-pdf/", views.supplier_export_pdf, name="supplier_export_pdf"),
    path("suppliers/add/", views.supplier_add, name="supplier_add"),
    path("suppliers/<int:supplier_id>/edit/", views.supplier_edit, name="supplier_edit"),
    path("suppliers/<int:supplier_id>/delete/", views.supplier_delete, name="supplier_delete"),
    path("suppliers/<int:supplier_id>/api/", views.supplier_get_api, name="supplier_get_api"),
    path("suppliers/api/all/", views.supplier_get_all_api, name="supplier_get_all_api"),

    # Admin Panel - Shop Branches Management (Admin Only)
    path("admin-panel/branches/add/", views.branch_add, name="branch_add"),
    path("admin-panel/branches/<int:branch_id>/edit/", views.branch_edit, name="branch_edit"),
    path("admin-panel/branches/<int:branch_id>/delete/", views.branch_delete, name="branch_delete"),

    # Background REST API for Windows App auto-sync and real-time live poller
    path("api/health/", api_views.HealthCheckView.as_view(), name="api-health"),
    path("api/sync/auth/", api_views.ClientAuthVerifyView.as_view(), name="api-sync-auth"),
    path("api/live-status/", api_views.LiveStatusView.as_view(), name="api-live-status"),
    path("api/updates/check/", api_views.UpdateCheckView.as_view(), name="api-update-check"),
    path("api/updates/download/exe/", api_views.UpdateDownloadView.as_view(), name="api-update-download-exe"),
    path("api/sync/push/", api_views.SyncPushView.as_view(), name="api-sync-push"),
    path("api/sync/pull/", api_views.SyncPullView.as_view(), name="api-sync-pull"),
    path("api/invoices/next-number/", api_views.NextInvoiceNumberView.as_view(), name="api-invoice-next-number"),
    path("api/sync/status/", views.sync_status_view, name="api-sync-status"),
    path("sync-status/", views.sync_status_page, name="sync_status"),
    path("api/sync/trigger/", views.sync_trigger_view, name="api-sync-trigger"),
    path("api/sync/server/", views.sync_server_config_view, name="api-sync-server"),
    path("api/devices/revoke/", api_views.DeviceRevokeApiView.as_view(), name="api-device-revoke"),
    path("api/devices/update-limit/", api_views.DeviceLimitUpdateApiView.as_view(), name="api-device-update-limit"),
    path(
        "api/schema/",
        get_schema_view(
            title="SmartBilling Cloud & POS API",
            description="REST API documentation and endpoints for SmartBilling Windows Desktop App and Postman",
            version="1.0.0",
            renderer_classes=[JSONOpenAPIRenderer],
        ),
        name="openapi-schema",
    ),
    path("api/", include(router.urls)),
]
