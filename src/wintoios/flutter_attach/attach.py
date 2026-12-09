"""Launch orchestration, VM Service discovery with retry, USB forwarding, and `flutter attach`."""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from wintoios.device_bridge.bridge import (
    DeviceBridge,
    DeviceBridgeError,
    PortForwarder,
    find_free_local_port,
)
from wintoios.flutter_attach.vm_service import (
    VMServiceMatch,
    detect_untrusted_developer_hint,
    parse_vm_service_uri,
)

TRUST_PROFILE_INSTRUCTIONS = (
    "iOS may be waiting for first-launch developer profile verification or trust.\n"
    "On your iPhone: open Settings > General > VPN & Device Management -> "
    "select your Developer App certificate and tap Trust."
)


class AttachError(RuntimeError):
    """Raised when launching or attaching Flutter debugger fails."""


def _terminate_proc(proc: subprocess.Popen[str] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()


def _stream_lines_to_queue(
    proc: subprocess.Popen[str],
    out_queue: queue.Queue[str | None],
) -> None:
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            out_queue.put(line.rstrip("\r\n"))
    finally:
        out_queue.put(None)


def launch_and_wait_for_vm_service(
    *,
    bridge: DeviceBridge,
    udid: str,
    bundle_id: str,
    process_name: str = "Runner",
    startup_timeout: float = 60.0,
    is_first_launch_after_install: bool = False,
    use_oslog: bool = False,
    on_log_line: Callable[[str], None] | None = None,
    on_status: Callable[[str], None] | None = None,
    on_trust_prompt: Callable[[str], None] | None = None,
) -> VMServiceMatch:
    """Stream device logs, launch app via DVT, and match the Dart VM Service URI.

    If first launch after install times out (e.g., iOS first-launch verification or
    Untrusted Developer prompt), prints trust instructions and automatically retries
    launch + log attach once without reinstalling.
    """
    max_attempts = 2 if is_first_launch_after_install else 1

    for attempt in range(1, max_attempts + 1):
        if on_status:
            on_status(
                f"Streaming device logs and launching `{bundle_id}` (attempt {attempt}/{max_attempts})..."
            )
        log_proc = bridge.start_log_stream(udid, process_name=process_name, use_oslog=use_oslog)
        line_queue: queue.Queue[str | None] = queue.Queue()
        reader = threading.Thread(
            target=_stream_lines_to_queue,
            args=(log_proc, line_queue),
            daemon=True,
        )
        reader.start()

        # Brief settle so syslog stream captures the very first Dart VM Service output
        time.sleep(0.6)
        untrusted_seen = False

        try:
            try:
                bridge.launch_app(udid, bundle_id, kill_existing=True)
            except DeviceBridgeError as exc:
                err_lower = str(exc).lower()
                if attempt < max_attempts and (
                    "trust" in err_lower or "security" in err_lower or "verify" in err_lower
                ):
                    untrusted_seen = True
                else:
                    raise

            deadline = time.monotonic() + startup_timeout
            while not untrusted_seen and time.monotonic() < deadline:
                remaining = max(0.1, min(0.5, deadline - time.monotonic()))
                try:
                    item = line_queue.get(timeout=remaining)
                except queue.Empty:
                    continue

                if item is None:
                    break

                if on_log_line:
                    on_log_line(item)

                match = parse_vm_service_uri(item)
                if match is not None:
                    return match

                if detect_untrusted_developer_hint(item):
                    untrusted_seen = True
                    break

            if attempt < max_attempts:
                if on_trust_prompt:
                    on_trust_prompt(TRUST_PROFILE_INSTRUCTIONS)
                elif on_status:
                    on_status(TRUST_PROFILE_INSTRUCTIONS)
                continue

            raise AttachError(
                f"Timed out after {int(startup_timeout)}s waiting for Dart VM Service URI in device logs.\n"
                f"{TRUST_PROFILE_INSTRUCTIONS}"
            )
        finally:
            _terminate_proc(log_proc)

    raise AttachError("Failed to detect Dart VM Service URI.")


def _watch_dart_files_polling(
    lib_dir: Path,
    on_change: Callable[[Path], None],
    stop_event: threading.Event,
    interval: float = 0.4,
    debounce: float = 0.35,
) -> None:
    """Zero-dependency polling watcher for `lib/**/*.dart` (used if `watchfiles` is absent)."""
    def snapshot() -> dict[Path, float]:
        state: dict[Path, float] = {}
        if not lib_dir.is_dir():
            return state
        for p in lib_dir.rglob("*.dart"):
            try:
                state[p] = p.stat().st_mtime
            except OSError:
                pass
        return state

    prev = snapshot()
    last_trigger = 0.0
    while not stop_event.wait(interval):
        curr = snapshot()
        changed_path: Path | None = None
        for path, mtime in curr.items():
            if path not in prev or prev[path] != mtime:
                changed_path = path
                break
        prev = curr
        if changed_path is not None and (time.monotonic() - last_trigger) >= debounce:
            last_trigger = time.monotonic()
            on_change(changed_path)


def _start_dart_watcher(
    lib_dir: Path,
    on_change: Callable[[Path], None],
    stop_event: threading.Event,
) -> threading.Thread:
    def runner() -> None:
        try:
            from watchfiles import watch

            last_trigger = 0.0
            for changes in watch(lib_dir, stop_event=stop_event):
                dart_changes = [Path(p) for _, p in changes if str(p).lower().endswith(".dart")]
                if dart_changes and (time.monotonic() - last_trigger) >= 0.35:
                    last_trigger = time.monotonic()
                    on_change(dart_changes[0])
        except ImportError:
            _watch_dart_files_polling(lib_dir, on_change, stop_event)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    return thread


def spawn_flutter_attach(
    *,
    project_root: Path,
    debug_uri: str,
    watch: bool = False,
    on_auto_reload: Callable[[Path], None] | None = None,
) -> int:
    """Spawn `flutter attach --debug-uri=...` attached to user stdin/stdout with optional `--watch`."""
    flutter_exe = shutil.which("flutter") or "flutter"
    cmd = [flutter_exe, "attach", f"--debug-uri={debug_uri}"]

    if not watch:
        proc = subprocess.Popen(cmd, cwd=str(project_root))
        try:
            return proc.wait()
        except KeyboardInterrupt:
            _terminate_proc(proc)
            return 130

    # Watch mode: pipe stdin cleanly so both user keypresses (`r`, `R`, `q`) and file watcher work.
    proc = subprocess.Popen(
        cmd,
        cwd=str(project_root),
        stdin=subprocess.PIPE,
    )
    stdin_lock = threading.Lock()
    stop_event = threading.Event()

    def write_stdin(data: bytes) -> None:
        if proc.poll() is not None or proc.stdin is None:
            return
        with stdin_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except OSError:
                pass

    def forward_user_stdin() -> None:
        if os.name == "nt":
            try:
                import msvcrt

                while not stop_event.is_set() and proc.poll() is None:
                    if msvcrt.kbhit():
                        ch = msvcrt.getwch()
                        if ch:
                            write_stdin(ch.encode("utf-8", errors="ignore"))
                    else:
                        time.sleep(0.05)
                return
            except Exception:
                pass

        while not stop_event.is_set() and proc.poll() is None:
            try:
                chunk = sys.stdin.buffer.read1(1) if hasattr(sys.stdin.buffer, "read1") else sys.stdin.buffer.read(1)
            except Exception:
                break
            if not chunk:
                break
            write_stdin(chunk)

    def handle_dart_change(changed_path: Path) -> None:
        if on_auto_reload:
            on_auto_reload(changed_path)
        write_stdin(b"r")

    stdin_thread = threading.Thread(target=forward_user_stdin, daemon=True)
    stdin_thread.start()
    _start_dart_watcher(project_root / "lib", handle_dart_change, stop_event)

    try:
        return proc.wait()
    except KeyboardInterrupt:
        _terminate_proc(proc)
        return 130
    finally:
        stop_event.set()


def attach_and_debug(
    *,
    project_root: Path,
    bridge: DeviceBridge,
    udid: str,
    bundle_id: str,
    process_name: str = "Runner",
    startup_timeout: float = 60.0,
    is_first_launch_after_install: bool = False,
    watch: bool = False,
    use_oslog: bool = False,
    on_log_line: Callable[[str], None] | None = None,
    on_status: Callable[[str], None] | None = None,
    on_trust_prompt: Callable[[str], None] | None = None,
    on_auto_reload: Callable[[Path], None] | None = None,
) -> int:
    """Full launch -> VM Service detection -> USB port forward -> `flutter attach` flow."""
    vm_match = launch_and_wait_for_vm_service(
        bridge=bridge,
        udid=udid,
        bundle_id=bundle_id,
        process_name=process_name,
        startup_timeout=startup_timeout,
        is_first_launch_after_install=is_first_launch_after_install,
        use_oslog=use_oslog,
        on_log_line=on_log_line,
        on_status=on_status,
        on_trust_prompt=on_trust_prompt,
    )

    local_port = find_free_local_port()
    debug_uri = vm_match.build_local_debug_uri(local_port)
    if on_status:
        on_status(
            f"Forwarding USB port {local_port} -> device:{vm_match.device_port} | Attaching to {debug_uri}"
        )

    with PortForwarder(udid=udid, host_port=local_port, device_port=vm_match.device_port):
        return spawn_flutter_attach(
            project_root=project_root,
            debug_uri=debug_uri,
            watch=watch,
            on_auto_reload=on_auto_reload,
        )
