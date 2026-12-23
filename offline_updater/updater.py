"""
SmartBilling POS - Standalone Offline Software-Only EXE Updater
=================================================================
Strictly updates billing executable files (.exe) ONLY in offline mode.
NEVER reads, modifies, deletes, or touches ANY database, SQLite, SQL, JSON,
CSV, or .env configuration files.

Safety Guarantees:
1. Extension Allow-List: ONLY `.exe` files are accepted for both Old & New paths.
2. Protected Data Guard: Any path referencing `.sqlite3`, `.sqlite`, `.db`,
   `.db-wal`, `.db-shm`, `.sql`, `.json`, `.csv`, `.env`, `.bak`, or `db` backups
   is strictly rejected.
3. PE Header Verification: Confirms both selected source and destination binaries
   have valid Windows `MZ` executable headers before replacing.
4. Atomic Software-Only Swap: Creates a timestamped `.exe` backup, stops any
   running instance of the target `.exe`, copies via temporary staging file,
   atomically replaces (`os.replace`), and verifies SHA-256 checksums.
5. Sibling Database Audit: Snapshots sizes/hashes of any database/config files in
   the target folder and `%LOCALAPPDATA%\\SmartBillingPOS` before & after to prove
   zero database bytes were altered.
"""

import os
import sys
import time
import shutil
import hashlib
import subprocess
from datetime import datetime
from pathlib import Path

FORBIDDEN_EXTENSIONS = {
    ".sqlite3", ".sqlite", ".db", ".db-wal", ".db-shm",
    ".sql", ".json", ".csv", ".env", ".bak", ".ini", ".log",
    ".py", ".pyc", ".txt", ".md", ".pdf",
}

FORBIDDEN_SUBSTRINGS = (
    "billing_local.sqlite",
    "db.sqlite",
    "pos_config.json",
    "database",
)


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_valid_pe_executable(file_path: Path) -> bool:
    try:
        with open(file_path, "rb") as f:
            header = f.read(2)
        return header == b"MZ"
    except OSError:
        return False


def validate_exe_only(path_str: str, label: str = "Executable") -> tuple[bool, str, Path | None]:
    """
    Strictly validates that a path points to an existing Windows `.exe` file
    and is NOT any database, config, or non-executable file.
    """
    if not path_str or not str(path_str).strip():
        return False, f"{label} path is empty.", None

    p = Path(str(path_str).strip()).resolve()
    name_lower = p.name.lower()
    suffix_lower = p.suffix.lower()

    if suffix_lower in FORBIDDEN_EXTENSIONS or any(sub in name_lower for sub in FORBIDDEN_SUBSTRINGS):
        return (
            False,
            f"BLOCKED: '{p.name}' is a protected database/config file. "
            "This offline updater NEVER touches database or configuration files.",
            None,
        )

    if suffix_lower != ".exe":
        return (
            False,
            f"REJECTED: '{p.name}' is not a Windows '.exe' file. Only '.exe' software binaries are allowed.",
            None,
        )

    if not p.exists() or not p.is_file():
        return False, f"{label} file does not exist: {p}", None

    if not is_valid_pe_executable(p):
        return False, f"INVALID BINARY: '{p.name}' is missing a valid Windows 'MZ' PE executable header.", None

    return True, "Valid Windows PE executable (.exe).", p


def snapshot_protected_files(directory: Path) -> dict[str, tuple[int, str]]:
    """
    Captures read-only metadata (size + SHA-256) of any database/config files
    in the target directory and `%LOCALAPPDATA%/SmartBillingPOS` purely for
    post-update verification that nothing was touched.
    """
    watched_dirs = [directory]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        sb_dir = Path(local_app) / "SmartBillingPOS"
        if sb_dir.exists():
            watched_dirs.append(sb_dir)

    snap: dict[str, tuple[int, str]] = {}
    for d in watched_dirs:
        if not d.exists() or not d.is_dir():
            continue
        try:
            for item in d.iterdir():
                if item.is_file() and item.suffix.lower() in {".sqlite3", ".sqlite", ".db", ".json", ".env"}:
                    try:
                        snap[str(item.resolve())] = (item.stat().st_size, compute_sha256(item))
                    except OSError:
                        pass
        except OSError:
            pass
    return snap


def terminate_running_exe(exe_path: Path) -> None:
    """Stops any running process matching the target EXE name so file replacement succeeds."""
    if os.name != "nt":
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/IM", exe_path.name],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=8,
        )
        time.sleep(0.5)
    except Exception:
        pass


def perform_software_only_update(
    old_exe_paths: list[str],
    new_exe_path: str,
    create_backup: bool = True,
    log_callback=None,
) -> dict:
    """
    Replaces one or more old billing `.exe` files with the selected new `.exe`
    in pure offline software-only mode, leaving all databases 100% untouched.
    """
    def log(msg: str):
        if log_callback:
            log_callback(msg)

    ok_new, msg_new, new_path = validate_exe_only(new_exe_path, "New Version EXE")
    if not ok_new or new_path is None:
        return {"success": False, "updated": [], "failed": [(new_exe_path, msg_new)], "message": msg_new}

    if not old_exe_paths:
        msg = "Please add at least one Old Version EXE file to update."
        return {"success": False, "updated": [], "failed": [("", msg)], "message": msg}

    new_sha256 = compute_sha256(new_path)
    new_size = new_path.stat().st_size
    log(f"Verified New Version EXE: {new_path} ({new_size:,} bytes, SHA-256: {new_sha256[:16]}...)")

    updated_list = []
    failed_list = []
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    for raw_old in old_exe_paths:
        ok_old, msg_old, old_path = validate_exe_only(raw_old, "Old Version EXE")
        if not ok_old or old_path is None:
            log(f"[SKIPPED] {raw_old}: {msg_old}")
            failed_list.append((raw_old, msg_old))
            continue

        if old_path == new_path:
            err = "Old EXE path and New EXE path point to the exact same file."
            log(f"[SKIPPED] {old_path}: {err}")
            failed_list.append((str(old_path), err))
            continue

        target_dir = old_path.parent
        db_before = snapshot_protected_files(target_dir)

        try:
            terminate_running_exe(old_path)

            backup_path = None
            if create_backup:
                backup_dir = target_dir / "exe_backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                backup_path = backup_dir / f"{old_path.stem}_backup_{timestamp}.exe"
                shutil.copy2(old_path, backup_path)
                log(f"  Created EXE-only backup: {backup_path.name}")

            staging_tmp = target_dir / f".{old_path.stem}_update_{timestamp}.tmp"
            shutil.copy2(new_path, staging_tmp)
            tmp_sha = compute_sha256(staging_tmp)
            if tmp_sha != new_sha256:
                staging_tmp.unlink(missing_ok=True)
                raise RuntimeError("Staging EXE checksum mismatch before atomic swap.")

            os.replace(str(staging_tmp), str(old_path))
            final_sha = compute_sha256(old_path)
            if final_sha != new_sha256:
                raise RuntimeError("Final replaced EXE checksum mismatch after swap.")

            db_after = snapshot_protected_files(target_dir)
            for db_file, before_meta in db_before.items():
                after_meta = db_after.get(db_file)
                if after_meta != before_meta:
                    raise RuntimeError(f"Protected database file changed unexpectedly: {db_file}")

            log(
                f"  [UPDATED] {old_path} -> SHA-256 verified ({final_sha[:16]}...). "
                f"Protected DB/config files verified untouched ({len(db_before)} checked)."
            )
            updated_list.append({
                "target": str(old_path),
                "backup": str(backup_path) if backup_path else "",
                "sha256": final_sha,
                "protected_files_verified": len(db_before),
            })
        except Exception as exc:
            err_msg = f"Failed updating {old_path}: {exc}"
            log(f"  [ERROR] {err_msg}")
            failed_list.append((str(old_path), str(exc)))

    all_ok = len(updated_list) > 0 and len(failed_list) == 0
    summary = (
        f"Updated {len(updated_list)} executable(s) safely without touching any database."
        if all_ok
        else f"Completed with {len(updated_list)} updated and {len(failed_list)} skipped/failed."
    )
    return {
        "success": all_ok,
        "updated": updated_list,
        "failed": failed_list,
        "message": summary,
    }


def launch_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("SmartBilling Offline Software-Only EXE Updater")
    root.geometry("820x620")
    root.minsize(740, 560)
    root.configure(bg="#f4f6fb")

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except Exception:
        pass

    header = tk.Frame(root, bg="#0f172a", padx=20, pady=14)
    header.pack(fill=tk.X)
    tk.Label(
        header,
        text="SmartBilling POS — Offline Software-Only EXE Updater",
        font=("Segoe UI", 14, "bold"),
        fg="#ffffff",
        bg="#0f172a",
    ).pack(anchor="w")
    tk.Label(
        header,
        text="Updates ONLY billing .exe executables offline. Databases (.sqlite3 / .db / .sql) and pos_config.json are NEVER touched.",
        font=("Segoe UI", 9),
        fg="#38bdf8",
        bg="#0f172a",
    ).pack(anchor="w", pady=(3, 0))

    banner = tk.Frame(root, bg="#ecfdf5", highlightbackground="#6ee7b7", highlightthickness=1, padx=14, pady=8)
    banner.pack(fill=tk.X, padx=16, pady=(12, 6))
    tk.Label(
        banner,
        text="DATABASE PROTECTION LOCK ACTIVE: Only valid Windows .exe binaries accepted. Client sales, GST invoices & purchases stay 100% intact.",
        font=("Segoe UI", 9, "bold"),
        fg="#065f46",
        bg="#ecfdf5",
    ).pack(anchor="w")

    main = tk.Frame(root, bg="#f4f6fb", padx=16, pady=6)
    main.pack(fill=tk.BOTH, expand=True)

    # Step 1: Select Old Version EXE(s)
    tk.Label(
        main,
        text="Step 1: Select Old Version Billing EXE File(s) on Client Machine(s)",
        font=("Segoe UI", 10, "bold"),
        fg="#1e293b",
        bg="#f4f6fb",
    ).pack(anchor="w", pady=(4, 4))

    old_frame = tk.Frame(main, bg="#f4f6fb")
    old_frame.pack(fill=tk.X)

    old_listbox = tk.Listbox(old_frame, height=5, font=("Consolas", 9), selectmode=tk.EXTENDED, bd=1, relief="solid")
    old_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    old_btns = tk.Frame(old_frame, bg="#f4f6fb", padx=8)
    old_btns.pack(side=tk.RIGHT, fill=tk.Y)

    def add_old_exes():
        files = filedialog.askopenfilenames(
            title="Select Old Billing EXE File(s)",
            filetypes=[("Windows Executable (*.exe)", "*.exe")],
        )
        existing = set(old_listbox.get(0, tk.END))
        for f in files:
            ok, msg, resolved = validate_exe_only(f, "Old Version EXE")
            if not ok or resolved is None:
                messagebox.showerror("Protected File Blocked", msg)
                continue
            if str(resolved) not in existing:
                old_listbox.insert(tk.END, str(resolved))
                existing.add(str(resolved))

    def scan_folder_exes():
        folder = filedialog.askdirectory(title="Select Folder Containing Old Billing EXE(s)")
        if not folder:
            return
        found = 0
        existing = set(old_listbox.get(0, tk.END))
        for p in sorted(Path(folder).glob("*.exe")):
            if "backup" in p.name.lower() or "updater" in p.name.lower():
                continue
            ok, _, resolved = validate_exe_only(str(p), "Old Version EXE")
            if ok and resolved and str(resolved) not in existing:
                old_listbox.insert(tk.END, str(resolved))
                existing.add(str(resolved))
                found += 1
        if found == 0:
            messagebox.showinfo("No Executables Found", "No valid billing .exe files were found in that folder.")

    def remove_selected_old():
        for idx in reversed(old_listbox.curselection()):
            old_listbox.delete(idx)

    ttk.Button(old_btns, text="+ Add Old EXE(s)...", command=add_old_exes, width=20).pack(pady=2)
    ttk.Button(old_btns, text="Scan Folder...", command=scan_folder_exes, width=20).pack(pady=2)
    ttk.Button(old_btns, text="Remove Selected", command=remove_selected_old, width=20).pack(pady=2)

    # Step 2: Select New Version EXE
    tk.Label(
        main,
        text="Step 2: Select New Version Billing EXE File (Software Update Package)",
        font=("Segoe UI", 10, "bold"),
        fg="#1e293b",
        bg="#f4f6fb",
    ).pack(anchor="w", pady=(12, 4))

    new_frame = tk.Frame(main, bg="#f4f6fb")
    new_frame.pack(fill=tk.X)
    new_var = tk.StringVar()
    new_entry = ttk.Entry(new_frame, textvariable=new_var, font=("Consolas", 9))
    new_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)

    def browse_new_exe():
        f = filedialog.askopenfilename(
            title="Select New Version Billing EXE",
            filetypes=[("Windows Executable (*.exe)", "*.exe")],
        )
        if not f:
            return
        ok, msg, resolved = validate_exe_only(f, "New Version EXE")
        if not ok or resolved is None:
            messagebox.showerror("Invalid New EXE", msg)
            return
        new_var.set(str(resolved))

    ttk.Button(new_frame, text="Browse New EXE...", command=browse_new_exe, width=20).pack(side=tk.RIGHT, padx=(8, 0))

    backup_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(
        main,
        text="Create timestamped backup of old .exe inside exe_backups\\ before replacing (Recommended)",
        variable=backup_var,
    ).pack(anchor="w", pady=(8, 4))

    # Action bar
    action_bar = tk.Frame(main, bg="#f4f6fb")
    action_bar.pack(fill=tk.X, pady=(6, 8))

    log_box = tk.Text(main, height=11, font=("Consolas", 9), bg="#0f172a", fg="#e2e8f0", bd=1, relief="solid", wrap="word")
    log_box.pack(fill=tk.BOTH, expand=True)

    def append_log(text: str):
        log_box.insert(tk.END, text + "\n")
        log_box.see(tk.END)
        root.update_idletasks()

    def run_update():
        old_paths = list(old_listbox.get(0, tk.END))
        new_path = new_var.get().strip()
        if not old_paths:
            messagebox.showwarning("Missing Target", "Please select at least one Old Version .exe file.")
            return
        if not new_path:
            messagebox.showwarning("Missing Update File", "Please select the New Version .exe file.")
            return
        if not messagebox.askyesno(
            "Confirm Software-Only Update",
            f"Replace {len(old_paths)} executable(s) using:\n{new_path}\n\n"
            "NO database, SQLite, or config files will be touched. Continue?",
        ):
            return

        log_box.delete("1.0", tk.END)
        append_log("=== Starting Offline Software-Only Update ===")
        res = perform_software_only_update(
            old_exe_paths=old_paths,
            new_exe_path=new_path,
            create_backup=bool(backup_var.get()),
            log_callback=append_log,
        )
        append_log("=== " + res["message"] + " ===")
        if res["success"]:
            messagebox.showinfo("Update Complete", res["message"])
        else:
            messagebox.showwarning("Update Finished With Notices", res["message"])

    update_btn = tk.Button(
        action_bar,
        text="Update Software Only (.EXE) — Keep Database Intact",
        command=run_update,
        bg="#2563eb",
        fg="#ffffff",
        font=("Segoe UI", 10, "bold"),
        padx=18,
        pady=8,
        relief="flat",
        cursor="hand2",
    )
    update_btn.pack(side=tk.LEFT)

    append_log("Ready. Select Old Billing EXE(s) and New Version EXE to begin.")
    root.mainloop()


if __name__ == "__main__":
    launch_gui()
