import os
import sys
import subprocess
import shutil
from pathlib import Path


def build():
    print("=" * 65)
    print("  Building SmartBilling POS Standalone Windows EXE (Unified UI)")
    print("=" * 65)

    base_dir = Path(__file__).resolve().parent
    app_entry = base_dir / "windows_app" / "app.py"
    dist_dir = base_dir / "dist"
    build_dir = base_dir / "build"
    backend_dir = base_dir / "backend"
    windows_app_dir = base_dir / "windows_app"
    dist_exe = dist_dir / "SmartBillingPOS.exe"
    root_exe = base_dir / "SmartBillingPOS.exe"

    # Pre-collect static assets to ensure staticfiles are 100% complete
    print("\n[*] Collecting static files...")
    os.environ["USE_SQLITE"] = "True"
    subprocess.run([sys.executable, str(backend_dir / "manage.py"), "collectstatic", "--noinput"], cwd=str(base_dir), check=True)

    # Command line arguments for PyInstaller
    cmd = [
        sys.executable,
        "-m", "PyInstaller",
        "--name=SmartBillingPOS",
        "--noconsole",                # Suppress black console window
        "--onefile",                  # Pack into single standalone executable
        "--clean",                    # Clean cache before build
        f"--icon={base_dir / 'logo.ico'}", # Set application icon from MathanHub logo
        f"--add-data={base_dir / 'logo.ico'};.", # Bundle icon for runtime window
        # Bundle templates & static assets
        f"--add-data={backend_dir / 'templates'};templates",
        f"--add-data={backend_dir / 'staticfiles'};staticfiles",
        f"--add-data={backend_dir / 'static'};static",
        f"--add-data={backend_dir / '.env'};.",
        # Include search paths
        f"--paths={backend_dir}",
        f"--paths={windows_app_dir}",
        # Collect third party packages & local apps
        "--collect-all=billing",
        "--collect-all=waitress",
        "--collect-all=webview",
        "--collect-all=whitenoise",
        "--collect-all=rest_framework",
        # Explicit billing migrations bundling (auto-discovered)
        f"--add-data={backend_dir / 'billing' / 'migrations'};billing/migrations",
        "--hidden-import=billing.migrations",
        *[
            f"--hidden-import=billing.migrations.{p.stem}"
            for p in sorted((backend_dir / "billing" / "migrations").glob("*.py"))
            if p.stem != "__init__"
        ],
        # Hidden imports for Django dynamic loading
        "--hidden-import=billing",
        "--hidden-import=billing.models",
        "--hidden-import=billing.views",
        "--hidden-import=billing.views_admin",
        "--hidden-import=billing.views_client",
        "--hidden-import=billing.views_customer",
        "--hidden-import=billing.db_connections",
        "--hidden-import=billing.urls",
        "--hidden-import=billing.api_views",
        "--hidden-import=billing.api_admin",
        "--hidden-import=billing.api_client",
        "--hidden-import=billing.api_customer",
        "--hidden-import=billing.device_utils",
        "--hidden-import=billing.serializers",
        "--hidden-import=billing.middleware",
        "--hidden-import=billing.admin",
        "--hidden-import=billing.pdf_generator",
        "--hidden-import=billing.context_processors",
        "--hidden-import=billing_backend",
        "--hidden-import=billing_backend.settings",
        "--hidden-import=billing_backend.urls",
        "--hidden-import=billing_backend.wsgi",
        "--hidden-import=django.contrib.admin",
        "--hidden-import=django.contrib.auth",
        "--hidden-import=django.contrib.contenttypes",
        "--hidden-import=django.contrib.sessions",
        "--hidden-import=django.contrib.messages",
        "--hidden-import=django.contrib.staticfiles",
        "--hidden-import=django.contrib.sessions.models",
        "--hidden-import=django.contrib.sessions.backends.db",
        "--hidden-import=django.db.backends.sqlite3",
        "--hidden-import=billing.version",
        "--hidden-import=sync_manager",
        "--hidden-import=auto_updater",
        "--hidden-import=requests",
        "--hidden-import=sqlite3",
        f"--distpath={dist_dir}",
        f"--workpath={build_dir}",
        str(app_entry),
    ]

    print(f"\n[*] Running PyInstaller build...")
    proc = subprocess.run(cmd, cwd=str(base_dir))

    if proc.returncode == 0:
        try:
            if root_exe.exists():
                os.remove(root_exe)
        except Exception:
            pass
        shutil.copy2(dist_exe, root_exe)

        for alt_name in ("MathanHub.exe", "MathanHub_POS.exe"):
            alt_exe = base_dir / alt_name
            try:
                if alt_exe.exists():
                    os.remove(alt_exe)
                shutil.copy2(dist_exe, alt_exe)
            except Exception as e:
                print(f"[!] Note: {alt_name} update notice: {e}")

        # Create zip package for distribution
        zip_output = base_dir / "SmartBillingPOS_Windows"
        mathan_zip_output = base_dir / "MathanHub_Windows"
        print(f"\n[*] Packaging ZIP archive...")
        shutil.make_archive(str(zip_output), "zip", root_dir=str(base_dir), base_dir="SmartBillingPOS.exe")
        shutil.make_archive(str(mathan_zip_output), "zip", root_dir=str(base_dir), base_dir="MathanHub.exe")
        
        # Copy to artifacts directory if exists
        for conv_id in ["57b7e731-1b0b-4dce-a93f-47783b9c8026", "28e27bde-cb9f-4bbc-acbe-c8cc02b1bb8b", "13f8f699-258b-4440-abd3-3e754c3bb6b0", "d52feb94-acb7-4123-b76c-fd6b7e2235c8"]:
            artifacts_dir = Path(r"C:\Users\netco\.gemini\antigravity\brain") / conv_id
            if artifacts_dir.exists():
                shutil.copy2(f"{zip_output}.zip", artifacts_dir / "SmartBillingPOS_Windows.zip")
                shutil.copy2(f"{mathan_zip_output}.zip", artifacts_dir / "MathanHub_Windows.zip")
                print(f"[+] Artifact updated at: {artifacts_dir / 'SmartBillingPOS_Windows.zip'}")
                print(f"[+] Artifact updated at: {artifacts_dir / 'MathanHub_Windows.zip'}")

        print("\n" + "=" * 65)
        print("  STANDALONE WINDOWS EXE BUILD SUCCESSFUL!")
        print(f"  EXEs created: {root_exe}")
        print(f"  ZIP packages: {zip_output}.zip & {mathan_zip_output}.zip")
        print("=" * 65)
    else:
        print(f"\n[!] Build failed with exit code: {proc.returncode}")
        sys.exit(proc.returncode)


if __name__ == "__main__":
    build()
