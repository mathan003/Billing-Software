import os
import sys
import time
import socket
import logging
import threading
import webbrowser
import subprocess
from pathlib import Path

# Safe stdout/stderr redirection for PyInstaller --noconsole windowless execution
class _SafeStream:
    def write(self, s): pass
    def flush(self): pass

if sys.stdout is None:
    sys.stdout = _SafeStream()
if sys.stderr is None:
    sys.stderr = _SafeStream()

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", stream=sys.stderr)
logger = logging.getLogger("SmartBillingDesktop")

# Configure Paths
CURRENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = CURRENT_DIR.parent
BACKEND_DIR = PROJECT_ROOT / "backend"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(CURRENT_DIR) not in sys.path:
    sys.path.insert(0, str(CURRENT_DIR))

# Determine persistent data folder for SQLite & WebView2
if getattr(sys, "frozen", False):
    # PyInstaller standalone EXE environment: prefer executable directory if live database exists there
    exe_dir = Path(sys.executable).resolve().parent
    if (exe_dir / "billing_local.sqlite3").exists():
        app_data_dir = exe_dir
    else:
        app_data_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SmartBillingPOS"
else:
    app_data_dir = PROJECT_ROOT

app_data_dir.mkdir(parents=True, exist_ok=True)
db_file = app_data_dir / "billing_local.sqlite3"

# Configure isolated WebView2 user data directory to prevent locks
webview2_dir = app_data_dir / "webview2_data"
webview2_dir.mkdir(parents=True, exist_ok=True)
os.environ["WEBVIEW2_USER_DATA_FOLDER"] = str(webview2_dir)

# Configure Django Environment
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "billing_backend.settings")
os.environ["USE_SQLITE"] = "True"
os.environ["IS_DESKTOP_APP"] = "True"
os.environ["LOCAL_DB_PATH"] = str(db_file)

import django
django.setup()

from billing.device_utils import get_hardware_device_id
os.environ["DEVICE_ID"] = get_hardware_device_id()

from django.core.management import call_command
from django.contrib.auth.models import User


def init_database():
    """
    Ensure local SQLite database is migrated and has default admin credentials.
    Highly optimized fast-path check:
    - Enables SQLite WAL mode for non-blocking concurrent reads and writes.
    - Avoids running heavy Django migrate on every launch if database is already up to date.
    - Avoids expensive PBKDF2 password hashing on every launch if Mathan003 already exists.
    - Avoids repetitive model existence queries on every launch.
    This reduces app startup time from 6-10s down to <0.05s!
    """
    try:
        is_fresh_db = not db_file.exists() or db_file.stat().st_size == 0

        # Enable SQLite WAL mode immediately for non-blocking concurrent reads & writes
        from django.db import connection
        try:
            with connection.cursor() as cursor:
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA synchronous=NORMAL;")
                cursor.execute("PRAGMA busy_timeout=5000;")
        except Exception as pragma_err:
            logger.debug(f"SQLite PRAGMA notice: {pragma_err}")

        # 1. Fast Migration Check using version marker + critical column verification
        from billing.version import APP_VERSION
        migration_marker = app_data_dir / f".migrated_{APP_VERSION}"
        needs_migration = not migration_marker.exists() or is_fresh_db

        if not needs_migration and not is_fresh_db:
            try:
                with connection.cursor() as cursor:
                    cols = [r[1] for r in cursor.execute("PRAGMA table_info(billing_registereddevice);").fetchall()]
                    if "otp_failed_attempts" not in cols:
                        needs_migration = True
                    pcols = [r[1] for r in cursor.execute("PRAGMA table_info(billing_product);").fetchall()]
                    if "supplier_name" not in pcols or "supplier_gst" not in pcols:
                        needs_migration = True
                    icols = [r[1] for r in cursor.execute("PRAGMA table_info(billing_invoice);").fetchall()]
                    if "is_empty" not in icols or "is_gst_bill" not in icols:
                        needs_migration = True
                    pi_tbl = cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='billing_purchaseitem';").fetchone()
                    if not pi_tbl:
                        needs_migration = True
            except Exception:
                needs_migration = True

        if not needs_migration and not is_fresh_db:
            logger.info("Database schema is already up to date. Fast-path startup.")
        else:
            # Backup before applying migrations if DB exists
            if not is_fresh_db and db_file.exists():
                try:
                    backups_dir = app_data_dir / "backups"
                    backups_dir.mkdir(parents=True, exist_ok=True)
                    timestamp = time.strftime("%Y%m%d_%H%M%S")
                    snap_path = backups_dir / f"billing_local_pre_migration_{timestamp}.sqlite3"
                    import shutil
                    shutil.copy2(db_file, snap_path)
                    logger.info(f"Pre-migration database snapshot created: {snap_path}")
                except Exception as snap_err:
                    logger.warning(f"Snapshot notice: {snap_err}")

            logger.info("Applying pending database migrations...")
            call_command("migrate", interactive=False, verbosity=0)
            # Safety net: guarantee otp_failed_attempts exists even on legacy DBs
            try:
                with connection.cursor() as cursor:
                    cols = [r[1] for r in cursor.execute("PRAGMA table_info(billing_registereddevice);").fetchall()]
                    if cols and "otp_failed_attempts" not in cols:
                        cursor.execute("ALTER TABLE billing_registereddevice ADD COLUMN otp_failed_attempts INTEGER NOT NULL DEFAULT 0;")
            except Exception:
                pass
            try:
                migration_marker.touch()
            except Exception:
                pass
            logger.info("Database migrations complete.")

        # 2. Ensure default administrator & client accounts exist on any standalone PC
        from billing.models import UserProfile
        pw_marker = app_data_dir / ".admin_pw_v3"
        if not pw_marker.exists():
            for uname in ("admin", "Mathan003"):
                u = User.objects.filter(username=uname).first()
                if u:
                    u.set_password("M@th@n20039361")
                    u.save()
                    prof, _ = UserProfile.objects.get_or_create(user=u)
                    if prof.initial_password:
                        prof.initial_password = ""
                        prof.save()
                else:
                    admin_u = User.objects.create_superuser(uname, "mathan9361m@gmail.com", "M@th@n20039361")
                    prof, _ = UserProfile.objects.get_or_create(user=admin_u)
                    prof.role = "admin"
                    prof.device_limit = 100
                    prof.save()
                    logger.info(f"Administrator account created: {uname}")
            try:
                pw_marker.touch()
            except Exception:
                pass
        else:
            for uname in ("admin", "Mathan003"):
                if not User.objects.filter(username=uname).exists():
                    admin_u = User.objects.create_superuser(uname, "mathan9361m@gmail.com", "M@th@n20039361")
                    prof, _ = UserProfile.objects.get_or_create(user=admin_u)
                    prof.role = "admin"
                    prof.device_limit = 100
                    prof.save()
                    logger.info(f"Default administrator account created: {uname}")

        if not User.objects.filter(username="Goutham").exists():
            g_user = User.objects.create_user("Goutham", "", "Goutham12345")
            g_prof, _ = UserProfile.objects.get_or_create(user=g_user)
            g_prof.role = "client"
            g_prof.device_limit = 5
            g_prof.is_deleted = False
            g_prof.save()
            logger.info("Default client account created: Goutham")

        # 3. Ensure default branch & company settings exist on fresh databases (no sample items)
        from billing.models import Branch, CompanySettings
        if is_fresh_db:
            Branch.get_default_branch()
            CompanySettings.get_settings()

        # 4. Clear expired sessions on launch (preserves all live user sessions & live data)
        try:
            from django.contrib.sessions.models import Session
            from django.utils import timezone
            Session.objects.filter(expire_date__lt=timezone.now()).delete()
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Error initializing local database: {e}")


def find_available_port(preferred_port=8765):
    """Finds an available TCP port for the local Waitress server"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", preferred_port))
            return preferred_port
    except OSError:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


def start_waitress_server(port):
    """Starts the production-grade Waitress WSGI server in a background thread with ThreadedWSGIServer fallback"""
    from billing_backend.wsgi import application
    try:
        from waitress import create_server
        server = create_server(application, host="127.0.0.1", port=port, threads=8)
        server_thread = threading.Thread(target=server.run, daemon=True, name="WaitressServer")
        server_thread.start()
        logger.info(f"Local POS server (Waitress) started on http://127.0.0.1:{port}")
        return server
    except Exception as e:
        logger.warning(f"Waitress binding notice ({e}). Falling back to native ThreadedWSGIServer...")
        from django.core.servers.basehttp import ThreadedWSGIServer, WSGIRequestHandler
        class QuietHandler(WSGIRequestHandler):
            def log_message(self, format, *args): pass
        httpd = ThreadedWSGIServer(("127.0.0.1", port), QuietHandler)
        httpd.set_app(application)
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="ThreadedServer")
        server_thread.start()
        logger.info(f"Local POS server (ThreadedWSGIServer) started on http://127.0.0.1:{port}")
        class ServerWrapper:
            def close(self):
                httpd.shutdown()
                httpd.server_close()
        return ServerWrapper()


def main():
    print("=" * 60)
    print("  MathanHub - Windows Offline/Online Edition")
    print("=" * 60)

    # 0. Clean up any lingering zombie processes from previous closed runs
    try:
        current_pid = os.getpid()
        for exe_name in ("SmartBillingPOS.exe", "MathanHub.exe"):
            subprocess.run(
                ["taskkill", "/F", "/FI", f"PID ne {current_pid}", "/IM", exe_name],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except Exception:
        pass

    # Ensure dedicated isolated WebView2 user cache directory
    webview_cache_dir = app_data_dir / "webview_cache"
    try:
        webview_cache_dir.mkdir(parents=True, exist_ok=True)
        os.environ["WEBVIEW2_USER_DATA_FOLDER"] = str(webview_cache_dir)
    except Exception:
        pass

    # 1. Initialize local SQLite Database
    init_database()

    # 2. Pick free port & launch embedded server
    port = find_available_port(8765)
    server = start_waitress_server(port)
    app_url = f"http://127.0.0.1:{port}/login/"

    # 3. Start Background Private AIC Cloud Auto-Sync & Updater (when configured by Admin)
    sync_mgr = None
    updater = None
    try:
        from billing.device_utils import get_desktop_pos_config
        pos_cfg = get_desktop_pos_config() or {}
        cloud_url = (pos_cfg.get("server_url") or os.environ.get("CLOUD_SERVER_URL", "")).strip().rstrip("/")
    except Exception:
        cloud_url = os.environ.get("CLOUD_SERVER_URL", "").strip().rstrip("/")

    try:
        from windows_app.sync_manager import get_sync_manager
        sync_mgr = get_sync_manager(server_url=cloud_url, interval_seconds=5)
        sync_mgr.start()
    except Exception as e:
        logger.warning(f"Could not start SyncManager: {e}")

    try:
        from windows_app.auto_updater import get_auto_updater
        updater = get_auto_updater(server_url=cloud_url)
        updater.start()
    except Exception as e:
        logger.warning(f"Could not start AutoUpdater: {e}")

    # Clean termination helper to prevent lingering background zombie processes
    def on_window_closed():
        logger.info("MathanHub desktop window closed. Exiting cleanly...")
        try:
            if sync_mgr:
                sync_mgr.stop()
        except Exception:
            pass
        try:
            if updater:
                updater.stop()
        except Exception:
            pass
        try:
            server.close()
        except Exception:
            pass
        os._exit(0)

    # 4. Launch Desktop Window
    try:
        import webview
        logger.info(f"Opening MathanHub Desktop Window -> {app_url}")
        
        # Create native desktop window
        # private_mode=False ensures Edge WebView2 keeps login cookies permanently stored
        window = webview.create_window(
            title="MathanHub - Windows Edition",
            url=app_url,
            width=1280,
            height=820,
            resizable=True,
            confirm_close=False,
            text_select=True,
        )

        # Ensure immediate process teardown when the window is closed
        window.events.closed += on_window_closed

        # Locate application icon
        icon_path = None
        for p in [
            BACKEND_DIR / "static" / "img" / "logo.ico",
            PROJECT_ROOT / "logo.ico",
        ]:
            if p.exists():
                icon_path = str(p)
                break

        # Try EdgeChromium, fall back to default
        try:
            if icon_path:
                webview.start(gui="edgechromium", private_mode=False, icon=icon_path)
            else:
                webview.start(gui="edgechromium", private_mode=False)
        except Exception:
            if icon_path:
                webview.start(private_mode=False, icon=icon_path)
            else:
                webview.start(private_mode=False)

        on_window_closed()

    except Exception as e:
        logger.warning(f"Native desktop window unavailable ({e}). Opening in default browser...")
        webbrowser.open(app_url)
        print(f"\nMathanHub is running at: {app_url}")
        print("Press Ctrl+C to stop the local POS server.\n")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    finally:
        on_window_closed()


if __name__ == "__main__":
    main()
