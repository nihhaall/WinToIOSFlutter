"""Lightweight Tkinter dashboard for running `winToIOSFlutter` without leaving the desktop."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, simpledialog

from wintoios import __version__
from wintoios.cli.pipeline import execute_run_pipeline, initialize_project
from wintoios.device_bridge.doctor import run_doctor


class WinToIOSWindow:
    """Minimal Tkinter GUI wrapping Doctor, Init, Rebuild, Fast Run, and Re-sign & Install."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"winToIOSFlutter v{__version__} — Windows to iOS Flutter Debugger")
        self.root.geometry("820x560")
        self.root.configure(bg="#111827")

        self.log_queue: queue.Queue[str] = queue.Queue()
        self.project_var = tk.StringVar(value=str(Path.cwd()))
        self.watch_var = tk.BooleanVar(value=True)
        self.apple_id_var = tk.StringVar(value="")
        self._busy = False

        self._build_ui()
        self.root.after(100, self._drain_logs)

    def _build_ui(self) -> None:
        top = tk.Frame(self.root, bg="#111827", padx=14, pady=10)
        top.pack(fill=tk.X)

        tk.Label(
            top,
            text="winToIOSFlutter",
            fg="#38BDF8",
            bg="#111827",
            font=("Segoe UI", 16, "bold"),
        ).grid(row=0, column=0, sticky="w")
        tk.Label(
            top,
            text="Build, sign, install & live-debug Flutter iOS apps on Windows (No Mac required)",
            fg="#9CA3AF",
            bg="#111827",
            font=("Segoe UI", 9),
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 8))

        tk.Label(top, text="Flutter Project:", fg="#E5E7EB", bg="#111827").grid(
            row=2, column=0, sticky="w"
        )
        tk.Entry(top, textvariable=self.project_var, width=62, bg="#1F2937", fg="#F9FAFB").grid(
            row=2, column=1, padx=6, sticky="ew"
        )
        tk.Button(top, text="Browse...", command=self._browse_project).grid(row=2, column=2)

        tk.Label(top, text="Apple ID (optional):", fg="#E5E7EB", bg="#111827").grid(
            row=3, column=0, sticky="w", pady=(6, 0)
        )
        tk.Entry(top, textvariable=self.apple_id_var, width=40, bg="#1F2937", fg="#F9FAFB").grid(
            row=3, column=1, padx=6, pady=(6, 0), sticky="w"
        )
        tk.Checkbutton(
            top,
            text="Auto Hot Reload (--watch)",
            variable=self.watch_var,
            fg="#E5E7EB",
            bg="#111827",
            selectcolor="#1F2937",
            activebackground="#111827",
            activeforeground="#E5E7EB",
        ).grid(row=3, column=2, pady=(6, 0), sticky="w")

        top.columnconfigure(1, weight=1)

        btns = tk.Frame(self.root, bg="#111827", padx=14, pady=6)
        btns.pack(fill=tk.X)

        actions = [
            ("Doctor", self._on_doctor, "#374151"),
            ("Init Project", self._on_init, "#374151"),
            ("[1] Build & Run", lambda: self._on_run("rebuild"), "#0284C7"),
            ("[2] Fast Run", lambda: self._on_run("fast"), "#059669"),
            ("[3] Re-sign & Install", lambda: self._on_run("install"), "#7C3AED"),
        ]
        for idx, (label, cmd, color) in enumerate(actions):
            tk.Button(
                btns,
                text=label,
                command=cmd,
                bg=color,
                fg="#FFFFFF",
                relief=tk.FLAT,
                padx=12,
                pady=7,
                font=("Segoe UI", 9, "bold"),
            ).grid(row=0, column=idx, padx=(0, 8))

        self.log_box = scrolledtext.ScrolledText(
            self.root,
            bg="#0B1120",
            fg="#E5E7EB",
            font=("Consolas", 10),
            insertbackground="#E5E7EB",
        )
        self.log_box.pack(fill=tk.BOTH, expand=True, padx=14, pady=(4, 14))

    def _browse_project(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.project_var.get() or str(Path.cwd()))
        if chosen:
            self.project_var.set(chosen)

    def _append_log(self, msg: str) -> None:
        self.log_queue.put(msg)

    def _drain_logs(self) -> None:
        while True:
            try:
                line = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self.log_box.insert(tk.END, line + "\n")
            self.log_box.see(tk.END)
        self.root.after(100, self._drain_logs)

    def _prompt_on_ui(self, prompt_text: str, *, show: str = "*") -> str:
        result_q: queue.Queue[str] = queue.Queue()

        def ask() -> None:
            val = simpledialog.askstring("winToIOSFlutter", prompt_text, show=show, parent=self.root)
            result_q.put(val or "")

        self.root.after(0, ask)
        return result_q.get()

    def _run_async(self, title: str, fn: object) -> None:
        if self._busy:
            messagebox.showinfo("Busy", "Another operation is currently running.")
            return
        self._busy = True
        self._append_log(f"=== {title} ===")

        def worker() -> None:
            try:
                fn()  # type: ignore[operator]
            except Exception as exc:
                self._append_log(f"[ERROR] {exc}")
            finally:
                self._busy = False
                self._append_log(f"=== Finished: {title} ===\n")

        threading.Thread(target=worker, daemon=True).start()

    def _on_doctor(self) -> None:
        def task() -> None:
            report = run_doctor(auto_mount_ddi=True)
            for chk in report.checks:
                tag = "PASS" if chk.ok else ("WARN" if chk.optional else "FAIL")
                self._append_log(f"[{tag}] {chk.name}: {chk.summary}")
                if not chk.ok and chk.fix_hint:
                    self._append_log(f"       Fix: {chk.fix_hint}")

        self._run_async("Doctor", task)

    def _on_init(self) -> None:
        proj = Path(self.project_var.get())
        apple_id = self.apple_id_var.get().strip() or None

        def task() -> None:
            res = initialize_project(proj, apple_id=apple_id)
            self._append_log(f"Initialized {res.config.project_name} ({res.config.bundle_id})")
            self._append_log(f"Config: {res.config_path}")
            self._append_log(f"Workflow: {res.workflow_path}")
            for w in res.plist_info.get("warnings", []):
                self._append_log(f"[WARN] {w}")

        self._run_async("Initialize Project", task)

    def _on_run(self, mode: str) -> None:
        proj = Path(self.project_var.get())
        apple_id = self.apple_id_var.get().strip() or None
        watch = self.watch_var.get()

        def task() -> None:
            execute_run_pipeline(
                mode=mode,
                project_root=proj,
                watch=watch,
                apple_id=apple_id,
                on_status=self._append_log,
                on_warning=lambda m: self._append_log(f"[WARN] {m}"),
                on_log_line=self._append_log,
                on_trust_prompt=lambda m: self._append_log(f"[TRUST REQUIRED]\n{m}"),
                on_auto_reload=lambda p: self._append_log(f"[WATCH] Reloading after {p.name} changed"),
                prompt_password=lambda msg: self._prompt_on_ui(msg, show="*"),
                prompt_2fa=lambda: self._prompt_on_ui("Enter 6-digit Apple 2FA code:", show=""),
            )

        self._run_async(f"Run ({mode})", task)


def launch_gui() -> None:
    """Start the Tkinter `winToIOSFlutter` GUI."""
    root = tk.Tk()
    WinToIOSWindow(root)
    root.mainloop()
