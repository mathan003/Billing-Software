import shutil
import subprocess
import sys
from pathlib import Path


def build():
    print("=" * 65)
    print("  Building SmartBilling Offline Software-Only EXE Updater")
    print("=" * 65)

    base_dir = Path(__file__).resolve().parent
    entry = base_dir / "offline_updater" / "updater.py"
    dist_dir = base_dir / "dist"
    icon_path = base_dir / "logo.ico"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--name=SmartBillingUpdater",
        "--noconsole",
        "--onefile",
        "--clean",
        "--noconfirm",
    ]
    if icon_path.exists():
        cmd.append(f"--icon={icon_path}")
    cmd.append(str(entry))

    subprocess.run(cmd, cwd=str(base_dir), check=True)

    built_exe = dist_dir / "SmartBillingUpdater.exe"
    root_exe = base_dir / "SmartBillingUpdater.exe"
    if built_exe.exists():
        shutil.copy2(built_exe, root_exe)
        print(f"\n[SUCCESS] Built {root_exe}")
    else:
        print("\n[WARNING] Build completed but SmartBillingUpdater.exe was not found in dist/.")


if __name__ == "__main__":
    build()
