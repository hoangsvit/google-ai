#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Google AI subscription offer inspection and Android diagnostic CLI.

Usage:
        python ultra0.py --check
        python ultra0.py --list --serial SERIAL
        python ultra0.py --catalog-only --serial SERIAL

Requirements:
        - A rooted Android device/emulator with ADB debugging
        - Google Play Store and Google One with the intended account
        - Python 3 and a compatible Frida client and server

Legacy checkout has been retired. This CLI provides diagnostics only.
Offer metadata does not prove eligibility or subscription activation.
"""
import argparse, base64, hashlib, hmac, json, os, re, struct, subprocess, sys, threading, time
import shlex
from pathlib import Path
import tempfile
from uuid import uuid4
from xml.etree import ElementTree

# Product and offer IDs live in assets/catalog/sku_catalog.json. An invalid
# catalog raises at import time so no query or checkout can start.
from sku_catalog import CATALOG as SKUS

# Standalone launches may use a Windows legacy console code page that cannot
# encode status symbols. Preserve the console's encoding, but escape unsupported
# characters rather than aborting ADB/device checks with UnicodeEncodeError.
# The PowerShell launcher separately forces UTF-8 for its piped Python children.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="backslashreplace")

# Manual confirmation gate for an unfamiliar Android verification screen.
HUMAN_EVENT = threading.Event()
WAITING = {"on": False, "msg": ""}


def wait_human(msg: str, timeout: int = 600) -> bool:
    """Wait for explicit Enter/approval; never assume success on timeout.

    Windows select.select() cannot poll regular console/pipe stdin, while the
    Textual "Completed action on Android" button writes a newline to the pipe.
    Reading on a daemon thread supports both Windows and other platforms.
    """
    WAITING["on"] = True
    WAITING["msg"] = msg
    HUMAN_EVENT.clear()
    received = threading.Event()
    closed = threading.Event()

    def _read_confirmation():
        try:
            value = sys.stdin.readline()
            if value:
                received.set()
            else:
                closed.set()
        except (OSError, ValueError, UnicodeError):
            closed.set()

    print(f"\n⏸  Action required: {msg}", flush=True)
    print("   Press Enter to continue after completing the step on Android.", flush=True)
    reader = threading.Thread(target=_read_confirmation, daemon=True)
    reader.start()
    deadline = time.monotonic() + max(0, timeout)
    approved = False
    try:
        while time.monotonic() < deadline:
            if HUMAN_EVENT.is_set() or received.is_set():
                approved = True
                break
            if closed.is_set():
                break
            time.sleep(0.1)
    finally:
        WAITING["on"] = False
        WAITING["msg"] = ""
    if approved:
        print("▶  Manual confirmation received; continuing", flush=True)
    else:
        warn("Manual verification was not confirmed before timeout/EOF; stopping this operation")
    return approved

# ---------- Constants ----------
PKG = "com.google.android.apps.subscriptions.red"   # Google One
VENDING = "com.android.vending"                     # Google Play Store
GMS = "com.google.android.gms"
PRODUCT = "g1.play.20tb"                            # Ultra 5x / 20TB
OFFER = "eft-12month"                               # Historical promotional offer ID
MODULE_REMOTE = "/data/local/tmp/module_521.apk"
FRIDA_REMOTE = "/data/local/tmp/frida-server"
FRIDA_REQUIRED = "16.5.9"
FRIDA_PORT = 27042
FRIDA_LOG = "/data/local/tmp/frida-server.log"
# Frida's "preload optimization" loads the agent into zygote so it is inherited
# by every app that forks afterwards. That poisons zygote and every app opened
# later (Play Store hangs on its splash until AMS kills it with "start
# timeout"). -P keeps injection per-target and leaves zygote untouched, so the
# server can stay up between runs.
FRIDA_ARGS = "-P -D"
REPORT_DIR = Path("ultra0-report")

# Set when Play Store could not be started, so callers can report the actual
# cause (stuck splash, leaked Frida agent) instead of a bare process check.
VENDING_DIAGNOSIS = ""
# Logcat-events timestamp captured before a startup attempt; kill events
# older than this belong to earlier attempts and must not be cited as the
# cause of the current failure.
_VENDING_ATTEMPT_MARKER = ""

def report_filename(email: str) -> str:
    """Use the complete account identity without leaking it into filenames.

    The original local-part-only name overwrote reports for accounts at
    different domains (e.g. alice@gmail.com and alice@yahoo.com).
    """
    normalized = email.strip().lower()
    if normalized == "current@device":
        return "current.json"  # Stable identifier for read-only offer listing.
    return "account-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest() + ".json"


ADB_CANDIDATES = [
    os.environ.get("ADB_PATH", ""),
    # Windows / MuMu
    r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMuPlayerGlobal-12.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMu\emulator\nemu\vmonitor\bin\adb_server.exe",
    r"C:\Program Files\Netease\MuMu\nx_main\adb.exe",
    r"C:\Program Files (x86)\Netease\MuMuPlayer-12.0\shell\adb.exe",
    "adb.exe", "adb",
    # macOS / Linux
    os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
    "/opt/homebrew/bin/adb", "/usr/local/bin/adb", "/usr/bin/adb",
]


# ---------- ADB helpers ----------
def find_adb() -> str:
    for c in ADB_CANDIDATES:
        if not c:
            continue
        if c in ("adb", "adb.exe") or Path(c).exists():
            try:
                subprocess.run([c, "version"], capture_output=True, timeout=5)
                return c
            except Exception:
                continue
    sys.exit("❌ ADB not found. Install Android SDK platform-tools and add adb to PATH.")


ADB = None
SERIAL = None


def sh(*args, timeout=60, check=False, binary=False, include_stderr=False):
    cmd = [ADB] + (["-s", SERIAL] if SERIAL else []) + list(args)
    p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "ignore")[:300])
    output = p.stdout + b"\n" + p.stderr if include_stderr else p.stdout
    return output if binary else output.decode("utf-8", "ignore").strip()


def note(msg):
    print(f"   {msg}", flush=True)


def step(msg):
    print(f"\n▶ {msg}", flush=True)


def ok(msg):
    print(f"   ✅ {msg}", flush=True)


def warn(msg):
    print(f"   ⚠️  {msg}", flush=True)


# ---------- Device selection ----------
def pick_device(preferred=None):
    """Select exactly one online Android device; respect an explicit --serial."""
    global SERIAL
    out = sh("devices")
    lines = [l for l in out.splitlines()[1:] if "\tdevice" in l]
    if not lines:
        # When no device is online, probe common emulator ADB ports.
        for port in ("16384", "7555", "16416", "62001", "21503"):
            try:
                sh("connect", f"127.0.0.1:{port}", timeout=10)
            except Exception:
                pass
            out = sh("devices")
            lines = [l for l in out.splitlines()[1:] if "\tdevice" in l]
            if lines:
                note(f"Connected to emulator at 127.0.0.1:{port}")
                break
    if not lines:
        sys.exit("❌ No Android device detected. Start MuMu, enable ADB debugging, or configure ADB_PATH.")
    online = [l.split("\t")[0] for l in lines]
    if preferred and preferred not in online:
        sys.exit(f"❌ ADB device {preferred} is not online. Available: {', '.join(online)}")
    if not preferred and len(online) != 1:
        from device_selector import auto_select_device
        selected = auto_select_device(ADB, serials=online)
        if not selected:
            sys.exit(f"❌ Multiple distinct Android devices: {', '.join(online)}. "
                     "Use --serial to select one.")
        note(f"Auto-selected Android device: {selected}")
        SERIAL = selected
    else:
        SERIAL = preferred or online[0]
    ok(f"Connected ADB device: {SERIAL}")


def ensure_root():
    def _id():
        try:
            return sh("shell", "id", timeout=15)
        except Exception:
            return ""

    uid = _id()
    if "uid=0" not in uid:
        # Some emulators support adb root without needing su.
        try:
            sh("root", timeout=20)
            time.sleep(2)
            uid = _id()
            if "uid=0" in uid:
                note("Successfully enabled adb root")
        except Exception:
            pass
    if "uid=0" not in uid:
        try:
            uid = sh("shell", "su -c id", timeout=15)
        except Exception:
            uid = ""
    if "uid=0" not in uid:
        sys.exit("❌ Root is unavailable. Enable root in MuMu settings and restart, or run adb root manually.")


def ensure_frida_client():
    """Pin Frida 16 for the original Java bridge-based script."""
    from importlib.metadata import PackageNotFoundError, version
    try:
        installed = version("frida")
    except PackageNotFoundError:
        installed = "not installed"
    if installed == FRIDA_REQUIRED:
        return
    if os.environ.get("ULTRA0_FRIDA_REPAIR_ATTEMPTED") == "1":
        raise RuntimeError(f"Host Frida is {installed}; expected {FRIDA_REQUIRED}. "
                           f"Manual fix: {sys.executable} -m pip install frida=={FRIDA_REQUIRED}")
    warn(f"Host Frida {installed} is incompatible with the original Java script; installing {FRIDA_REQUIRED}...")
    try:
        result = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                                 "--no-cache-dir", f"frida=={FRIDA_REQUIRED}"],
                                capture_output=True, text=True, errors="replace", timeout=240)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Unable to install Frida {FRIDA_REQUIRED}: {exc}") from exc
    if result.returncode:
        msgs = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(f"Frida installation failed: {(msgs[-1] if msgs else 'pip failed')[:240]}")
    note("Frida Python updated; restarting script with the same arguments...")
    os.environ["ULTRA0_FRIDA_REPAIR_ATTEMPTED"] = "1"
    os.environ["ULTRA0_FRIDA_RESTART_SERVER"] = "1"
    os.execv(sys.executable, [sys.executable, *sys.argv])


def _processes_matching(needle: str) -> list:
    """Return (pid, cmdline) for /proc entries whose cmdline contains needle.

    `pidof` compares the 15-byte kernel comm, so a renamed binary such as
    frida-server-16.7.19 shows up as "frida-server-16" and stays invisible to
    `pidof frida-server`, even while it keeps the Frida port busy.
    """
    script = (
        "for p in /proc/[0-9]*; do "
        "c=$(tr '\\000' ' ' < \"$p/cmdline\" 2>/dev/null); "
        f"case \"$c\" in *{needle}*) echo \"${{p#/proc/}}|$c\";; esac; "
        "done"
    )
    found = []
    for line in sh("shell", script, timeout=25).splitlines():
        pid, _, cmdline = line.partition("|")
        if not pid.isdigit():
            continue
        # The scan script itself mentions frida-server in its own cmdline, so
        # only trust processes whose executable is a frida-server binary.
        argv0 = cmdline.split(" ", 1)[0]
        if os.path.basename(argv0).startswith("frida-server"):
            found.append((int(pid), cmdline.strip()))
    return found


def _frida_pids() -> list:
    """Live Frida server PIDs, including binaries that pidof cannot name."""
    named = [int(p) for p in sh("shell", "pidof frida-server || true").split() if p.isdigit()]
    return named or [pid for pid, _ in _processes_matching("frida-server")]


def _frida_port_owner():
    """Listener line for FRIDA_PORT: "" when free, None when ss is unavailable."""
    script = ("command -v ss >/dev/null 2>&1 || { echo __NO_SS__; exit 0; }; "
              f"ss -ltnp 2>/dev/null | grep -E '[:.]{FRIDA_PORT}[[:space:]]' || true")
    out = sh("shell", script, timeout=15)
    if "__NO_SS__" in out:
        return None
    out = out.strip()
    if out and "pid=" not in out:
        # A shell-uid ss cannot name root-owned listeners on su-only
        # devices; retry in the root context used for launch.
        try:
            rooted = sh("shell", f"su -c '{script}'", timeout=15).strip()
        except (subprocess.TimeoutExpired, RuntimeError):
            rooted = ""
        if "pid=" in rooted:
            out = rooted
    return out


def _reclaim_frida_port(owner: str) -> str:
    """Stop the Frida server holding FRIDA_PORT and return the remaining owner."""
    match = re.search(r"pid=(\d+)", owner or "")
    if not match:
        return owner
    pid = int(match.group(1))
    cmdline = sh("shell", f"tr '\\000' ' ' < /proc/{pid}/cmdline 2>/dev/null", timeout=10).strip()
    if "frida-server" not in cmdline:
        return owner
    exe = sh("shell", f"readlink /proc/{pid}/exe 2>/dev/null || true", timeout=10).strip()
    if exe and "frida-server" not in exe.rsplit("/", 1)[-1]:
        warn(f"Port {FRIDA_PORT} holder pid {pid} is not a frida-server binary "
             f"({exe[:80]}); leaving it alone.")
        return owner
    warn(f"Port {FRIDA_PORT} is held by pid {pid} ({cmdline[:64]}); stopping it.")
    sh("shell", f"kill -9 {pid}")
    time.sleep(1)
    return _frida_port_owner()


def frida_leaks() -> list:
    """Zygote processes that already carry a loaded Frida agent.

    Frida's preload optimization injects the agent into zygote, so every app
    forked afterwards inherits it and Play Store deadlocks on its splash screen
    until ActivityManager kills it with "start timeout". Only a device restart
    clears that.

    system_server is deliberately excluded: enumerating processes injects a
    temporary agent there, but system_server forks no apps, Play Store still
    starts, and stopping frida-server unloads the agent again.
    """
    script = (
        "for n in zygote64 zygote; do "
        "for p in $(pidof $n 2>/dev/null); do "
        "grep -q frida-agent /proc/$p/maps 2>/dev/null && echo \"$n:$p\"; "
        "done; done"
    )
    return sh("shell", script, timeout=25).split()


def _frida_preload_disabled(pids) -> bool:
    """True when every running frida-server was started with -P.

    A server started without -P injects its agent into zygote on the next app
    fork, which is what leaves Play Store stuck on its splash screen.
    """
    for pid in pids:
        cmdline = sh("shell", f"tr '\\000' ' ' < /proc/{pid}/cmdline 2>/dev/null", timeout=10)
        if "-P" not in cmdline and "--disable-preload" not in cmdline:
            return False
    return True


def ensure_frida_server():
    """Run the pinned Frida server, replacing incompatible or stray copies."""
    ensure_frida_client()
    leaks = frida_leaks()
    if leaks:
        raise RuntimeError(
            "A Frida agent is already loaded into the Android zygote process "
            f"({', '.join(leaks)}); every app forked afterwards inherits it, so "
            "Play Store cannot finish starting. Restart the Android device (not "
            "just frida-server) and retry.")
    running = sh("shell", "pidof frida-server || true").strip()
    pids = [int(p) for p in running.split() if p.isdigit()]
    strays = []
    if not pids:
        strays = _processes_matching("frida-server")
        pids = [pid for pid, _ in strays]
        if strays:
            listed = ", ".join(f"pid {pid} ({cmdline[:64]})" for pid, cmdline in strays)
            warn(f"pidof missed a renamed Frida server: {listed}")
    try:
        deployed_version = sh("shell", f"{FRIDA_REMOTE} --version 2>/dev/null", timeout=12).strip()
    except subprocess.TimeoutExpired:
        deployed_version = ""
    must_restart = os.environ.pop("ULTRA0_FRIDA_RESTART_SERVER", "") == "1"
    preload_disabled = True
    if pids and not strays and deployed_version == FRIDA_REQUIRED and not must_restart:
        preload_disabled = _frida_preload_disabled(pids)
        if preload_disabled:
            ok(f"frida-server {FRIDA_REQUIRED} is running")
            return
    if pids:
        reason = ("preload enabled" if not preload_disabled
                  else f"device version: {deployed_version or 'unknown'}")
        warn(f"Restarting frida-server ({reason})")
        for pid in pids:
            sh("shell", f"kill {pid}")
        time.sleep(1)
        remaining = _frida_pids()
        if remaining:
            for pid in remaining:
                sh("shell", f"su -c 'kill {pid}'")
            time.sleep(1)
            remaining = _frida_pids()
        if remaining:
            raise RuntimeError(
                "Cannot stop the old Frida server (pid "
                f"{', '.join(map(str, remaining))}); restart the Android device and retry.")
    owner = _frida_port_owner()
    if owner:
        owner = _reclaim_frida_port(owner)
    if owner:
        raise RuntimeError(
            f"Port {FRIDA_PORT} is already in use by another process ({owner[:160]}). "
            "Restart the Android device and retry.")
    if deployed_version != FRIDA_REQUIRED:
        abi = sh("shell", "getprop ro.product.cpu.abi").strip()
        arch = {"arm64-v8a": "arm64", "armeabi-v7a": "arm", "armeabi": "arm",
                "x86_64": "x86_64", "x86": "x86"}.get(abi)
        if not arch:
            raise RuntimeError(f"Unsupported device ABI: {abi}")
        import urllib.request, lzma
        url = (f"https://github.com/frida/frida/releases/download/{FRIDA_REQUIRED}/"
               f"frida-server-{FRIDA_REQUIRED}-android-{arch}.xz")
        archive = Path(tempfile.gettempdir()) / f"frida-server-{FRIDA_REQUIRED}-{arch}.xz"
        extracted = Path(tempfile.gettempdir()) / f"frida-server-{FRIDA_REQUIRED}-{arch}"
        note(f"Downloading official matching Frida server: {url}")
        with urllib.request.urlopen(url, timeout=120) as response, open(archive, "wb") as output:
            output.write(response.read())
        with lzma.open(archive, "rb") as source, open(extracted, "wb") as output:
            output.write(source.read())
        sh("push", str(extracted), FRIDA_REMOTE, timeout=180, check=True)
        sh("shell", f"chmod 755 {FRIDA_REMOTE}", check=True)
    # Never follow a pre-existing symlink at the predictable log path in
    # shell-writable /data/local/tmp: remove links (and non-regular files)
    # so the privileged redirect below creates a fresh regular file.
    sh("shell", f"if [ -L {FRIDA_LOG} ] || ([ -e {FRIDA_LOG} ] && [ ! -f {FRIDA_LOG} ]); then rm -f {FRIDA_LOG}; fi", timeout=15)
    if "uid=0" in sh("shell", "id"):
        sh("shell", f"nohup {FRIDA_REMOTE} {FRIDA_ARGS} >{FRIDA_LOG} 2>&1 &", timeout=15)
    else:
        sh("shell", f"su -c 'nohup {FRIDA_REMOTE} {FRIDA_ARGS} >{FRIDA_LOG} 2>&1 &'", timeout=15)
    for _ in range(20):
        time.sleep(0.5)
        if sh("shell", "pidof frida-server || true").strip():
            ok(f"frida-server {FRIDA_REQUIRED} started")
            return
    detail = sh("shell", f"tail -n 3 {FRIDA_LOG} 2>/dev/null || true", timeout=10).strip()
    last = detail.splitlines()[-1][:200] if detail else ""
    raise RuntimeError(f"frida-server {FRIDA_REQUIRED} could not start"
                       + (f": {last}" if last else ""))


def ensure_preflight():
    """Run the Frida preflight with a readable message instead of a traceback."""
    try:
        ensure_frida_server()
    except RuntimeError as exc:
        sys.exit(f"❌ {exc}")


def dismiss_play_account_dialog_on_mac() -> bool:
    """Only dismiss an explicitly identified Play Store account dialog.

    A failed capture or ambiguous UI must not cause a global BACK event.
    The caller can still bring Play Store forward using its explicit launcher.
    """
    try:
        xml = _capture_ui_once()
        root = ElementTree.fromstring(xml)
    except (UICaptureError, OSError, subprocess.SubprocessError, ElementTree.ParseError):
        return False
    if root.tag != "hierarchy":
        return False
    # A dialog class alone is insufficient: it may be a purchase or security
    # prompt. Require a Play Store-owned dialog with an explicit account-menu
    # close affordance, and refuse mixed-package or ambiguous hierarchies.
    packages = {node.get("package") for node in root.iter("node") if node.get("package")}
    if packages != {VENDING}:
        return False
    for dialog in root.iter("node"):
        if dialog.get("package") != VENDING or dialog.get("class") != "android.app.Dialog":
            continue
        for node in dialog.iter("node"):
            if (node.get("package") == VENDING
                    and node.get("content-desc", "").casefold() == "close account menu"
                    and node.get("enabled") == "true" and node.get("clickable") == "true"):
                sh("shell", "input keyevent 4", timeout=10)
                return True
    return False


def diagnose_vending_startup() -> str:
    """Explain a Play Store launch that produced no usable process.

    `pidof` only reports a process after it sets its name, so a start that
    deadlocks on the splash screen looks identical to "never launched". This
    inspects ActivityManager, its kill log and any leaked Frida agent instead
    of guessing.
    """
    script = (
        "if dumpsys activity activities 2>/dev/null | grep -q 'Splash Screen com.android.vending'; "
        "then echo splash; fi; "
        "logcat -d -b events -t 200 2>/dev/null | grep 'am_kill' | grep 'com.android.vending' | tail -n 1; "
        "for n in zygote64 zygote; do for p in $(pidof $n 2>/dev/null); do "
        "grep -q frida-agent /proc/$p/maps 2>/dev/null && echo \"frida-leak:$n:$p\"; done; done"
    )
    try:
        out = sh("shell", script, timeout=25)
    except (subprocess.TimeoutExpired, RuntimeError):
        return ""
    lines = out.splitlines()
    leak = next((line for line in lines if "frida-leak:" in line), "")
    if leak:
        target = leak.split("frida-leak:", 1)[1].strip()
        return ("A Frida agent is already loaded into the Android zygote process "
                f"({target}); every app forked afterwards inherits it, so Play Store "
                "cannot finish starting. Restart the Android device (not just "
                "frida-server) and retry.")
    kill_event = next((line for line in lines if "am_kill" in line), "")
    if kill_event and _VENDING_ATTEMPT_MARKER and kill_event[:18] < _VENDING_ATTEMPT_MARKER:
        # Kill event predates this startup attempt; citing it would blame
        # an earlier failure for the current one.
        kill_event = ""
    if "start timeout" in kill_event:
        return ("Android killed Google Play Store after a start timeout. Restart the "
                "Android device or clear Play Store data, then retry. Last event: "
                f"{kill_event.strip()[:160]}")
    if "splash" in out:
        return ("Google Play Store is stuck on its splash screen. Restart the Android "
                "device or clear Play Store data, then retry.")
    return ""


def ensure_vending(*, retry_startup: bool = False, restart: bool = False) -> bool:
    """Google Play Store must be running for BillingClient queries to complete."""
    global VENDING_DIAGNOSIS, _VENDING_ATTEMPT_MARKER
    VENDING_DIAGNOSIS = ""
    _VENDING_ATTEMPT_MARKER = ""
    if sh("shell", f"pidof {VENDING}"):
        if not restart:
            ok("Google Play Store process is running")
            return True
        note("Refreshing Google Play Store before checking offers.")
        if sys.platform == "darwin":
            # MuMu Pro on macOS strands the Play Store splash when the app is
            # force-stopped just before launch. Only dismiss a known account dialog.
            dismiss_play_account_dialog_on_mac()
        else:
            sh("shell", f"am force-stop {VENDING}", timeout=15, check=True)
    else:
        warn("Google Play Store is not running; attempting to start it...")
    try:
        marker_out = sh("shell", "logcat -d -b events -t 1 2>/dev/null", timeout=10).strip()
        _VENDING_ATTEMPT_MARKER = marker_out.splitlines()[-1][:18] if marker_out else ""
    except (subprocess.TimeoutExpired, RuntimeError):
        _VENDING_ATTEMPT_MARKER = ""
    for attempt in range(2 if retry_startup else 1):
        if attempt:
            warn("Google Play Store did not start during the offer check; restarting it once.")
            if sys.platform != "darwin":
                sh("shell", f"am force-stop {VENDING}", timeout=15)
        try:
            sh("shell", f"monkey -p {VENDING} -c android.intent.category.LAUNCHER 1", timeout=30)
        except subprocess.TimeoutExpired:
            if not retry_startup:
                raise
            warn("Google Play Store launch command timed out; checking whether it started.")
        for _ in range(20):
            time.sleep(1)
            if sh("shell", f"pidof {VENDING}"):
                ok("Google Play Store started")
                time.sleep(2)
                return True
    warn("Google Play Store did not start. Open it manually or restart the emulator.")
    VENDING_DIAGNOSIS = diagnose_vending_startup()
    if VENDING_DIAGNOSIS:
        warn(VENDING_DIAGNOSIS)
    return False


def ensure_module_apk(local_source=None, remote_path=MODULE_REMOTE):
    """Install the module and normalize permissions even on existing copies."""
    try:
        path = shlex.quote(remote_path)
        # Reject links (including dangling ones) and non-regular files before
        # any push or permission change. Do not remove an unexpected path.
        state = sh("shell",
                   f"if [ -L {path} ]; then echo invalid; "
                   f"elif [ -f {path} ]; then echo present; "
                   f"elif [ -e {path} ]; then echo invalid; "
                   "else echo missing; fi", timeout=15, check=True).strip()
        if state not in ("present", "missing"):
            raise RuntimeError("Unexpected billing module file type")
        existing = state == "present"
        if not existing:
            note("Pushing billing module to Android (one-time setup)...")
            if local_source is None:
                with tempfile.TemporaryDirectory(prefix="eplus-module-") as directory:
                    tmp = Path(directory) / "module_521.apk"
                    tmp.write_bytes(base64.b64decode(MODULE_B64))
                    sh("push", str(tmp), remote_path, timeout=120, check=True)
            else:
                sh("push", str(local_source), remote_path, timeout=120, check=True)
        # The app loading the module must not have write access to it.
        # Repeat the file-type guard in both shell contexts, including after
        # a fresh push and before the privileged fallback.
        command = f"test ! -L {path} && test -f {path} && chmod 644 {path} && echo ok"
        try:
            changed = sh("shell", command, timeout=15, check=True).strip() == "ok"
        except RuntimeError:
            changed = False
        if not changed:
            # Some authorized rooted devices use a non-root ADB shell.
            changed = sh("shell", "su -c " + shlex.quote(command),
                         timeout=15, check=True).strip() == "ok"
        if not changed:
            raise RuntimeError("Permission change not confirmed")
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        print("EPLUS_ISSUE:billing_module_setup_failed", flush=True)
        warn("Billing module setup failed. Check authorized Android access and file permissions.")
        raise RuntimeError("Billing module setup failed") from None
    ok("Billing module is already installed" if existing else "Billing module installed")


def ensure_network():
    proxy = sh("shell", "settings get global http_proxy")
    if proxy and proxy != "null" and proxy != ":0":
        sh("shell", "settings put global http_proxy :0")
        warn(f"Cleared Android proxy (previous value: {proxy}) to restore network access")
    # Stop common VPN apps that may intercept Google Play network traffic.
    for p in ("com.github.metacubex.clash.meta", "com.github.kr328.clash"):
        if sh("shell", f"pm list packages | grep -q {p} && echo yes"):
            sh("shell", f"am force-stop {p}")
            warn(f"Temporarily stopped {p}, which may intercept Google Play traffic")


# ---------- UI ----------
class UICaptureError(RuntimeError):
    """Android UI capture failed; do not infer account or checkout state."""


def _capture_ui_once() -> str:
    """Read only a fresh, complete hierarchy from a successful or SIGSEGV dump."""
    path = f"/sdcard/eplus-ui-{uuid4().hex}.xml"
    base = [ADB] + (["-s", SERIAL] if SERIAL else [])
    def run(*args, timeout):
        return subprocess.run(base + ["shell", *args], capture_output=True, timeout=timeout)

    try:
        dumped = run("uiautomator", "dump", path, timeout=20)
        code = dumped.returncode
        # Android shell exit 139 is SIGSEGV. An arbitrary ADB error or a
        # crashed host ADB process is not evidence of a completed dump.
        if code not in (0, 139):
            if re.search(rb"segmentation fault|sigsegv", dumped.stderr, re.I):
                raise UICaptureError("Android UI capture failed")
            print(f"Android UI capture failed: dump exit {code}; diagnostic omitted",
                  file=sys.stderr, flush=True)
            return ""
        read = run("cat", path, timeout=5)
        if read.returncode == 0:
            try:
                xml = read.stdout.decode("utf-8", "strict").strip()
                root = ElementTree.fromstring(xml)
                if root.tag == "hierarchy" and xml.endswith("</hierarchy>"):
                    return xml
            except (UnicodeError, ElementTree.ParseError):
                pass
        if code == 139:
            # The contributor observed complete XML before a crash. If the
            # file is missing, unreadable or malformed, preserve fail-closed recovery.
            raise UICaptureError("Android UI capture failed")
        print(f"Android UI capture failed: invalid hierarchy (dump exit {code}, read exit {read.returncode})",
              file=sys.stderr, flush=True)
        return ""
    finally:
        try:
            removed = run("rm", "-f", path, timeout=3)
            if removed.returncode:
                print("Android UI capture cleanup failed", file=sys.stderr, flush=True)
        except (OSError, subprocess.SubprocessError):
            # Never replace the original result or log raw device output.
            print("Android UI capture cleanup failed", file=sys.stderr, flush=True)


def ui_xml() -> str:
    for attempt in range(2):
        try:
            xml = _capture_ui_once()
        except (UICaptureError, OSError, subprocess.TimeoutExpired):
            xml = ""
        if xml:
            return xml
        if attempt == 0:
            time.sleep(1)
    raise UICaptureError("Android UI capture failed")


def nodes(xml: str):
    for m in re.finditer(r"<node[^>]*>", xml):
        s = m.group(0)
        t = re.search(r'text="([^"]*)"', s)
        d = re.search(r'content-desc="([^"]*)"', s)
        b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', s)
        c = re.search(r'class="([^"]*)"', s)
        p = re.search(r'package="([^"]*)"', s)
        if not b:
            continue
        yield {
            "text": (t.group(1) if t else "") or "",
            "desc": (d.group(1) if d else "") or "",
            "cls": (c.group(1) if c else "") or "",
            "pkg": (p.group(1) if p else "") or "",
            "x": (int(b.group(1)) + int(b.group(3))) // 2,
            "y": (int(b.group(2)) + int(b.group(4))) // 2,
        }


def tap(x, y):
    sh("shell", f"input tap {x} {y}")


def tap_text(*needles, exact=False) -> bool:
    for n in nodes(ui_xml()):
        label = n["text"] or n["desc"]
        if not label:
            continue
        hit = (label == needles[0]) if exact and needles else any(k in label for k in needles)
        if hit and (n["x"] or n["y"]):
            tap(n["x"], n["y"])
            return True
    return False


def type_text(s: str):
    # Quote the full text for the Android shell so passwords/emails containing
    # quotes, semicolons or substitutions cannot become shell instructions.
    sh("shell", "input text " + shlex.quote(s.replace(" ", "%s")))


def find_edit():
    for n in nodes(ui_xml()):
        if "EditText" in n["cls"]:
            return n["x"], n["y"]
    return None


# ---------- TOTP ----------
def totp(secret: str, digits=6, period=30) -> str:
    if not secret:
        return ""
    s = re.sub(r"[^A-Za-z2-7]", "", secret).upper()
    s += "=" * ((8 - len(s) % 8) % 8)
    key = base64.b32decode(s)
    ctr = int(time.time()) // period
    mac = hmac.new(key, struct.pack(">Q", ctr), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


# ---------- Account management ----------
def accounts_on_device() -> list:
    out = sh("shell", "dumpsys account | grep 'type=com.google'")
    return out.splitlines()


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def available_google_accounts() -> list[str]:
    """Read candidate accounts from Android. NOT proof of the active Play payer.

    Some Android versions redact AccountManager identities, so an empty list
    should prompt manual Play Store selection rather than guessing.
    """
    found = set()
    for line in accounts_on_device():
        if "type=com.google" not in line:
            continue
        for email in _EMAIL_RE.findall(line):
            if len(email) <= 254:
                found.add(email.lower())
    return sorted(found)


ACCOUNT_SETTINGS_LABELS = (
    "Account and settings",
    "\u8d26\u53f7\u548c\u8bbe\u7f6e",
    "\u0410\u043a\u043a\u0430\u0443\u043d\u0442 \u0438 \u043d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438",
    "T\u00e0i kho\u1ea3n v\u00e0 ch\u1ebf \u0111\u1ed9 c\u00e0i \u0111\u1eb7t",
)

EXPAND_ACCOUNT_LIST_LABELS = (
    "expand account list",
    "account list collapsed",
    "m\u1edf r\u1ed9ng danh s\u00e1ch",
    "\u5c55\u5f00\u5e10\u53f7",
    "\u5c55\u5f00\u8d26\u53f7",
    "\u0440\u0430\u0437\u0432\u0435\u0440\u043d\u0443\u0442\u044c \u0441\u043f\u0438\u0441\u043e\u043a",
)

COLLAPSED_STOP_LABELS = (
    "collapse account list",
    "account list expanded",
    "thu g\u1ecdn danh s\u00e1ch",
    "\u6536\u8d77",
)

_ACTIVE_ACCOUNT_PREFIX_RE = re.compile(
    r"^(?:(?:Google Account|T\u00e0i kho\u1ea3n Google|Google \u5e10\u53f7|Google \u8d26\u53f7)\s*[:\uff1a]|Signed in as\s+|\u0110\u00e3 \u0111\u0103ng nh\u1eadp b\u1eb1ng\s+)",
    re.I,
)


def is_account_settings(description: str) -> bool:
    return any(label.casefold() in description.casefold() for label in ACCOUNT_SETTINGS_LABELS)


def _emails_in_text(value: str) -> set[str]:
    return {m.lower() for m in _EMAIL_RE.findall(value or "")}


def _rich_nodes(xml: str) -> list[dict]:
    """Parse UI hierarchy attributes including resource-id and bounds."""
    items = []
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return items
    for elem in root.iter("node"):
        bounds = elem.attrib.get("bounds", "")
        coords = re.findall(r"\d+", bounds)
        if len(coords) != 4:
            continue
        x1, y1, x2, y2 = (int(v) for v in coords)
        items.append({
            "pkg": elem.attrib.get("package", "") or "",
            "text": (elem.attrib.get("text") or "").strip(),
            "desc": (elem.attrib.get("content-desc") or "").strip(),
            "rid": (elem.attrib.get("resource-id") or "").strip(),
            "cls": (elem.attrib.get("class") or "").strip(),
            "clickable": elem.attrib.get("clickable") == "true",
            "bounds": (x1, y1, x2, y2),
            "x": (x1 + x2) // 2,
            "y": (y1 + y2) // 2,
        })
    return items


def _launch_package_ui(package: str, *, check_installed: bool = True) -> bool:
    """Bring an Android package's launcher activity to foreground and wait for UI."""
    if check_installed and not any(
        line.startswith("package:") for line in sh("shell", f"pm path {package}", timeout=15).splitlines()
    ):
        return False
    launcher = ""
    try:
        launcher = sh(
            "shell", "cmd package resolve-activity --brief -a android.intent.action.MAIN "
            f"-c android.intent.category.LAUNCHER -p {package}", timeout=15)
    except (subprocess.TimeoutExpired, RuntimeError):
        launcher = ""
    component = re.search(rf"^{re.escape(package)}/[A-Za-z0-9_.$]+\s*$", launcher, re.MULTILINE)
    if component:
        target = component.group().strip()
        sh("shell", f"am start -n {shlex.quote(target)}", timeout=25)
    elif package == VENDING:
        sh("shell", f"am start -n {shlex.quote(f'{VENDING}/com.google.android.finsky.activities.MainActivity')}",
           timeout=25)
    else:
        sh("shell", f"monkey -p {package} -c android.intent.category.LAUNCHER 1", timeout=25)
    time.sleep(3)
    return True


def _find_avatar_node(items: list[dict]) -> dict | None:
    for strict in (True, False):
        for item in items:
            rid = item["rid"]
            desc = item["desc"]
            is_disc = rid.endswith(":id/selected_account_disc")
            is_settings = is_account_settings(desc)
            if strict:
                if is_disc or (is_settings and item["clickable"]):
                    return item
            elif is_disc or is_settings or rid.endswith(":id/og_selected_account_disc_apd"):
                return item
    return None


def _active_email_from_home(items: list[dict]) -> str | None:
    avatar = _find_avatar_node(items)
    if not avatar:
        return None
    emails = _emails_in_text(avatar["desc"])
    if len(emails) == 1:
        return next(iter(emails))
    return None


def _popup_header_bounds(items: list[dict]) -> list[tuple[int, int, int, int]]:
    boxes = []
    for item in items:
        rid = item["rid"]
        desc_cf = item["desc"].casefold()
        if (
            rid.endswith((
                ":id/og_compact_header",
                ":id/og_bento_account_management_header_container",
                ":id/og_compact_header_secondary_text",
            ))
            or _ACTIVE_ACCOUNT_PREFIX_RE.match(item["desc"])
            or any(lbl in desc_cf for lbl in (*EXPAND_ACCOUNT_LIST_LABELS, *COLLAPSED_STOP_LABELS))
        ):
            boxes.append(item["bounds"])
    return boxes


def _in_any_box(item: dict, boxes: list[tuple[int, int, int, int]]) -> bool:
    x, y = item["x"], item["y"]
    return any(x1 <= x <= x2 and y1 <= y <= y2 for x1, y1, x2, y2 in boxes)


def _popup_header_active_email(items: list[dict]) -> str | None:
    for item in items:
        if item["rid"].endswith(":id/og_compact_header_secondary_text"):
            emails = _emails_in_text(item["text"])
            if len(emails) == 1:
                return next(iter(emails))
        if _ACTIVE_ACCOUNT_PREFIX_RE.match(item["desc"]):
            emails = _emails_in_text(item["desc"])
            if len(emails) == 1:
                return next(iter(emails))
    boxes = _popup_header_bounds(items)
    if boxes:
        emails: set[str] = set()
        for item in items:
            if _in_any_box(item, boxes):
                emails.update(_emails_in_text(item["text"]))
        if len(emails) == 1:
            return next(iter(emails))
    return None


def _is_account_popup_open(items: list[dict]) -> bool:
    if _find_expand_node(items) is not None:
        return True
    for item in items:
        if item["rid"].endswith((
            ":id/og_bento_menu_content_container",
            ":id/og_compact_header",
            ":id/og_compact_header_secondary_text",
            ":id/og_secondary_account_information",
            ":id/og_bento_available_account_root",
            ":id/og_bento_toolbar_close_button",
        )):
            return True
        combined = f"{item['text']} {item['desc']}".casefold()
        if any(marker in combined for marker in (
            "manage your google account",
            "add another account",
            "manage accounts on this device",
            "collapse account list",
            "expand account list",
        )):
            return True
    return False


def _find_expand_node(items: list[dict]) -> dict | None:
    for item in items:
        desc_cf = item["desc"].casefold()
        if any(stop in desc_cf for stop in COLLAPSED_STOP_LABELS):
            continue
        if any(lbl in desc_cf for lbl in EXPAND_ACCOUNT_LIST_LABELS):
            return item
        if item["rid"].endswith(":id/og_collapsed_chevron"):
            return item
    return None


def _swipe_account_menu(items: list[dict]) -> None:
    x1, y1, x2, y2 = items[0]["bounds"] if items else (0, 0, 1080, 1920)
    cx = (x1 + x2) // 2
    sy = y1 + int((y2 - y1) * 0.68)
    ey = y1 + int((y2 - y1) * 0.34)
    sh("shell", f"input swipe {cx} {sy} {cx} {ey} 300", timeout=10)


def _switch_profile_in_app(package: str, target_email: str) -> str:
    """Switch active profile in Google Play or Google One via Android UI."""
    if not any(line.startswith("package:") for line in sh("shell", f"pm path {package}", timeout=15).splitlines()):
        return "app_missing"
    sh("shell", f"am force-stop {package}", timeout=15)
    if not _launch_package_ui(package):
        return "app_missing"
    xml = ""
    for attempt in range(4):
        try:
            xml = ui_xml()
        except UICaptureError:
            if attempt < 3:
                time.sleep(2)
                continue
            raise
        items = _rich_nodes(xml)
        if f'package="{package}"' in xml and _find_avatar_node(items):
            # Play Store sometimes renders the avatar button before attaching the signed-in email desc.
            if _active_email_from_home(items) is not None or attempt >= 1:
                break
        if attempt < 3:
            time.sleep(2)
    if f'package="{package}"' not in xml:
        return "launch_failed"
    items = _rich_nodes(xml)
    avatar = _find_avatar_node(items)
    if not avatar:
        return "avatar_not_found"
    if _active_email_from_home(items) == target_email:
        return "already_active"

    tap(avatar["x"], avatar["y"])
    time.sleep(2.5)
    tapped = False
    for step_idx in range(6):
        popup_xml = ui_xml()
        popup_items = _rich_nodes(popup_xml)
        if not _is_account_popup_open(popup_items):
            if step_idx == 0:
                refreshed = _find_avatar_node(popup_items) or avatar
                tap(refreshed["x"], refreshed["y"])
                time.sleep(2.5)
                continue
            return "target_not_found"
        if _popup_header_active_email(popup_items) == target_email:
            sh("shell", "input keyevent 4", timeout=8)
            time.sleep(1)
            return "already_active"
        header_boxes = _popup_header_bounds(popup_items)
        match_node = next(
            (
                item for item in popup_items
                if item["text"].casefold() == target_email
                and not item["rid"].endswith(":id/og_compact_header_secondary_text")
                and not _in_any_box(item, header_boxes)
            ),
            None,
        )
        if match_node:
            tap(match_node["x"], match_node["y"])
            tapped = True
            time.sleep(2.5)
            break
        expand_node = _find_expand_node(popup_items)
        if expand_node:
            tap(expand_node["x"], expand_node["y"])
            time.sleep(2)
            continue
        _swipe_account_menu(popup_items)
        time.sleep(1.5)
    if not tapped:
        sh("shell", "input keyevent 4", timeout=8)
        return "target_not_found"

    for attempt in range(3):
        after_items = _rich_nodes(ui_xml())
        if not _is_account_popup_open(after_items) and _active_email_from_home(after_items) == target_email:
            return "switched"
        if attempt < 2:
            time.sleep(1.5)
    return "switch_unverified"


def switch_play_and_google_one(target_email: str) -> dict:
    """Switch active account UI in Google Play and Google One, then verify Play."""
    target = (target_email or "").strip().lower()
    if not _EMAIL_RE.fullmatch(target) or len(target) > 254:
        return {"status": "invalid_account"}
    multi_account = len(available_google_accounts()) > 1

    # Close Google One first so Play Store UI dumps stay stable.
    sh("shell", f"am force-stop {PKG}", timeout=15)
    play_result = _switch_profile_in_app(VENDING, target)
    if play_result not in ("already_active", "switched"):
        return {
            "status": f"play_{play_result}",
            "play": play_result,
            "google_one": "skipped",
            "multi_account": multi_account,
        }

    g1_result = _switch_profile_in_app(PKG, target)
    # Give Google One a moment to persist AccountData.pb, then close it so
    # Play Store UI verification is never blocked by Google One foreground.
    if g1_result in ("already_active", "switched"):
        time.sleep(0.8)
    sh("shell", f"am force-stop {PKG}", timeout=15)

    if g1_result == "app_missing":
        return {
            "status": "google_one_missing",
            "play": play_result,
            "google_one": g1_result,
            "multi_account": multi_account,
        }
    if g1_result not in ("already_active", "switched"):
        return {
            "status": f"google_one_{g1_result}",
            "play": play_result,
            "google_one": g1_result,
            "multi_account": multi_account,
        }

    verified = current_play_account(restart=True)
    if verified != target:
        return {
            "status": "play_switch_unverified",
            "play": "switch_unverified",
            "google_one": g1_result,
            "multi_account": multi_account,
        }
    return {
        "status": "ready",
        "account": target,
        "play": play_result,
        "google_one": g1_result,
        "multi_account": multi_account,
    }


def _active_account_emails(node_list) -> set[str]:
    """Emails from nodes that explicitly label the active Play profile.

    Only the localized active-profile labels count (for example an avatar
    node described as "Signed in as <name> <email>"). A bare email
    elsewhere in the hierarchy never proves which account is selected
    for billing.
    """
    active = set()
    for n in node_list:
        # Real dumps always carry the owning package; only trust labels
        # from Play Store itself. Unit fixtures may omit the key.
        if n.get("pkg") not in (None, "", VENDING):
            continue
        if _ACTIVE_ACCOUNT_PREFIX_RE.match(n["desc"]):
            active.update(_emails_in_text(n["desc"]))
    return active


def current_play_account(*, restart: bool = False) -> str:
    """Read the visible account from Play Store; unknown is not an account mismatch."""
    if restart:
        note("Refreshing Google Play Store before verifying the account.")
        if sys.platform == "darwin":
            # MuMu Pro on macOS strands the Play Store splash when the app is
            # force-stopped just before launch. Never send BACK to an unknown UI.
            # The start below brings Play Store forward without killing it.
            dismiss_play_account_dialog_on_mac()
        else:
            sh("shell", f"am force-stop {VENDING}", timeout=15, check=True)
        xml = ""
    else:
        xml = ui_xml()
    if f'package="{VENDING}"' not in xml:
        note("Opening Play Store to verify the account (Google One may be foreground)...")
        _launch_package_ui(VENDING, check_installed=False)
        xml = ui_xml()
    if f'package="{VENDING}"' not in xml:
        warn("Cannot inspect Play Store UI. Open Play Store, tap the profile icon, and retry.")
        return ""

    opened_profile = False
    profile_nodes = list(nodes(xml))
    active = _active_account_emails(profile_nodes)
    # A just-restarted Play Store may still show its splash screen, which
    # has neither an active-profile node nor the account-settings entry.
    # Poll briefly instead of failing closed on a not-yet-rendered UI.
    # (Restart path only; the tap path below runs after polling.)
    attempts = 0
    while restart and not active and attempts < 4:
        time.sleep(2)
        attempts += 1
        xml = ui_xml()
        if f'package="{VENDING}"' not in xml:
            continue
        profile_nodes = list(nodes(xml))
        active = _active_account_emails(profile_nodes)
    if len(active) == 1:
        return next(iter(active))
    if len(active) > 1:
        warn("Conflicting active Play Store profiles. Select the intended profile manually and repeat Step 1.")
        return ""
    for n in profile_nodes:
        if n.get("pkg") in (None, "", VENDING) and is_account_settings(n["desc"]):
            tap(n["x"], n["y"])
            time.sleep(3)
            opened_profile = True
            break
    # The profile popup may show multiple signed-in Google accounts. Its
    # first email is NOT necessarily the account currently selected for
    # billing. Never infer identity from the first arbitrary UI node,
    # unless that node explicitly labels the active profile.
    emails = set()
    fallback_nodes = list(nodes(ui_xml()))
    signed_in = _active_account_emails(fallback_nodes)
    for n in fallback_nodes:
        for email in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
                                n["desc"] + " " + n["text"]):
            emails.add(email.lower())
    if opened_profile:
        sh("shell", "input keyevent 4")
    if len(signed_in) == 1:
        return next(iter(signed_in))
    if len(signed_in) > 1:
        warn("Conflicting active Play Store profiles. Select the intended profile manually and repeat Step 1.")
        return ""
    if len(emails) > 1:
        warn("Multiple Google accounts are visible in Play Store; the active billing "
             "account cannot be identified safely. Select the intended account "
             "manually, then repeat the read-only check.")
        return ""
    if not emails:
        warn("Play account is not visible to UI automation; check the Play Store profile manually.")
        return ""
    if not opened_profile:
        warn("Play Store profile was not opened; a visible email does not prove "
             "which account is active for billing.")
        return ""
    return next(iter(emails))


def launch_app() -> int:
    """Start Google One and wait for a real PID; report launch failures clearly."""
    if not any(line.startswith("package:") for line in sh("shell", f"pm path {PKG}", timeout=15).splitlines()):
        warn(f"Google One is not installed or enabled ({PKG}). Install/open it from Play Store.")
        return 0
    step("Restarting Google One before querying offers")
    sh("shell", f"am force-stop {PKG}", check=True)
    try:
        launch_output = sh("shell", f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1", timeout=30, check=True, include_stderr=True)
        launcher_failed = "No activities found" in launch_output
    except (RuntimeError, subprocess.TimeoutExpired):
        launcher_failed = True
    if launcher_failed:
        pid = sh("shell", f"pidof {PKG}").strip()
        if pid.isascii() and pid.isdecimal() and int(pid) > 0:
            return int(pid)
        note("Google One launcher was unavailable through monkey; trying the package launcher intent.")
        try:
            sh("shell", f"am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p {PKG}", timeout=25)
        except subprocess.TimeoutExpired:
            warn("The launcher intent timed out; checking the Google One process.")
    for seconds in (7, 3, 3, 3):
        time.sleep(seconds)
        pid = sh("shell", f"pidof {PKG}").strip()
        if pid.isascii() and pid.isdecimal() and int(pid) > 0:
            return int(pid)
    warn("Google One stopped or did not launch after 16 seconds. Open it manually on the selected device.")
    warn(f"Diagnostics: adb shell pm path {PKG} ; adb shell monkey -p {PKG} -c android.intent.category.LAUNCHER 1")
    return 0


def build_js(plan: str = "auto", list_only: bool = True, stack: bool = False,
             old_token: str = "", stack_mode=None, activity_method="auto") -> str:
    """Build only a read-only product metadata query."""
    if not list_only or stack or old_token or stack_mode is not None:
        raise ValueError("Legacy checkout has been retired")
    if activity_method not in ("auto", "choose", "thread"):
        raise ValueError(f"Unsupported activity method: {activity_method}")
    js = FRIDA_JS.replace('var ACTIVITY_METHOD="auto";',
                          f'var ACTIVITY_METHOD="{activity_method}";', 1)
    if plan in ("plana", "inspect"):
        from multiline_ultra import STAGE_INSPECT, products_for_query
        js = set_products(js, products_for_query(STAGE_INSPECT))
        return js.replace("var PLAN_A_CATALOG=false;", "var PLAN_A_CATALOG=true;", 1)
    if plan == "pro":
        return set_products(js, [SKUS.pro_reference_product])
    if plan == "direct-ultra":
        plan = "5x"
    if plan not in SKUS.legacy_queries:
        raise ValueError("Unsupported read-only diagnostic plan")
    return set_products(js, SKUS.legacy_queries[plan])


_PRODUCTS_DECLARATION = re.compile(r'var PRODUCTS=\[[^\]\r\n]*\];')


def set_products(js: str, products) -> str:
    """Replace the Frida hook's product list; fail closed if the hook changed."""
    declaration = 'var PRODUCTS=%s;' % json.dumps(list(products), separators=(",", ":"))
    js, count = _PRODUCTS_DECLARATION.subn(lambda _match: declaration, js, count=1)
    if count != 1:
        raise RuntimeError("Frida hook product declaration not found.")
    return js


def verify_adb_target_pid(pid: int, serial: str) -> str:
    """Validate PID and process ownership on the EXACT ADB device.

    Frida get_process()/enumerate_processes() can fail independently of attach
    on certain ART/Android versions. ADB is the authoritative PID source.
    Never guess if PID was recycled or belongs to an unrelated process.
    """
    if not ADB or not serial or not isinstance(pid, int) or pid <= 0:
        raise RuntimeError("ADB executable, device serial, or Google One PID is invalid.")

    def adb_shell(*command: str):
        result = subprocess.run([ADB, "-s", serial, "shell", *command],
                                capture_output=True, timeout=12)
        if result.returncode != 0:
            raise RuntimeError(
                "ADB process inspection failed on %s: %s" %
                (serial, result.stderr.decode("utf-8", "replace").strip()[:160]))
        return result.stdout.decode("utf-8", "replace").strip()

    pids = adb_shell("pidof", PKG).split()
    if str(pid) not in pids:
        raise RuntimeError(
            f"Google One PID {pid} is no longer running on ADB device {serial}. "
            "Reopen Google One and retry read-only offer listing.")
    try:
        cmdline = adb_shell("cat", f"/proc/{pid}/cmdline")
    except (OSError, subprocess.TimeoutExpired, RuntimeError):
        # Some Android builds restrict /proc. A fresh, exact-package pidof
        # check is still sufficient to reject unrelated or stale PIDs.
        note("ADB /proc inspection is restricted; PID verified by package pidof.")
        return PKG

    name = cmdline.split("\x00", 1)[0].strip()
    if name and name != PKG and not name.startswith(PKG + ":"):
        raise RuntimeError(
            f"ADB PID {pid} is {name!r}, not {PKG!r}; refusing to attach.")
    return name or PKG


def get_target_frida_device(pid: int, serial: str):
    """Map Frida to the ADB-selected Android and validate the process via ADB."""
    import frida
    candidates = [dev for dev in frida.get_device_manager().enumerate_devices()
                  if getattr(dev, "type", None) == "usb"]
    exact = [dev for dev in candidates if getattr(dev, "id", None) == serial]
    if len(exact) == 1:
        selected = exact[0]
    elif len(candidates) == 1:
        # Frida may report another ADB alias for the same emulator. Require
        # a matching Android boot UUID before treating these as equivalent.
        from device_selector import boot_uuid, online_serials
        candidate = candidates[0]
        candidate_serial = str(candidate.id)
        online = online_serials(ADB)
        original_boot = boot_uuid(ADB, serial)
        frida_boot = boot_uuid(ADB, candidate_serial) if candidate_serial in online else ""
        if not original_boot or original_boot != frida_boot:
            raise RuntimeError(
                f"Frida device {candidate_serial!r} does not match ADB device {serial!r}. "
                "Select a matching --serial; refusing to attach to another emulator.")
        selected = candidate
    else:
        available = ", ".join(str(dev.id) for dev in candidates) or "none"
        raise RuntimeError(
            f"Cannot map ADB serial {serial!r} to a unique Frida device. "
            f"Frida USB devices: {available}. Check frida-ls-devices and use --serial.")

    # Frida's get_process(pid) may fail to enumerate Android processes even
    # though the process is running and attach(pid) works. Verify with ADB.
    identity = verify_adb_target_pid(pid, serial)
    note(f"Verified Google One PID {pid} via ADB: {identity}")
    return selected


def run_trial(pid: int, wait=90, plan="auto", list_only=False, stack=False, old_token="", stack_mode=None, activity_method="auto", post_launch=None) -> dict:
    if not list_only or stack or old_token or stack_mode is not None or post_launch is not None:
        raise ValueError("Legacy checkout has been retired")
    plan_a_catalog = plan in ("plana", "inspect")
    finished = threading.Event()
    step("Checking Plan A monthly plans" if plan_a_catalog
         else "Injecting billing module to inspect introductory offers")
    dev = get_target_frida_device(pid, SERIAL)
    note(f"Using Frida device: {dev.id} (ADB: {SERIAL})")
    sess = dev.attach(pid)
    res = {"offers": [], "launched": None, "purchase": None, "activity": None, "errors": []}

    lock = threading.Lock()

    def on_msg(m, _):
        with lock:
            diagnostic = collect(m)
        if diagnostic:
            writer, message = diagnostic
            writer(message)

    def collect(m):
        if finished.is_set():
            return
        if m.get("type") == "error":
            # Only retain a known exception class and numeric source location.
            # Free-form messages and stack frames can include account or billing data.
            error = {"ev": "frida_script_error"}
            detail = m.get("description") or m.get("stack")
            kind = re.match(r"^(?:Uncaught )?(TypeError|ReferenceError|SyntaxError|RangeError|Error)\b",
                            detail if isinstance(detail, str) else "")
            if kind:
                error["kind"] = kind.group(1)
            line = m.get("lineNumber")
            if type(line) is int and 0 < line <= 1000000:
                error["line"] = line
            res["errors"].append(error)
            finished.set()
            return warn, "Offer inspection failed. Check the selected device, open Google One and retry the read-only scan."
        p = m.get("payload") or {}
        if not isinstance(p, dict):
            return
        ev = p.get("ev")
        if ev == "offer":
            # Never store private offer tokens or product titles in exported reports.
            fields = ("product", "id", "micros", "period")
            if plan_a_catalog:
                fields += ("base_plan", "currency")
                message = f"Plan A monthly plan: {p.get('product')}"
            else:
                message = f"offer {p.get('id')} → {p.get('micros')} ({p.get('period','')})"
            res["offers"].append({key: p.get(key) for key in fields})
            return note, message
        elif ev in ("plan_a_catalog_done", "list_only"):
            finished.set()
        elif ev in ("disc", "boot_err", "boot_fail", "query_err", "invalid_details") or (
                ev in ("setup", "pd") and (type(p.get("code")) is not int or p["code"] != 0)):
            error = {"ev": ev}
            if ev in ("setup", "pd") and type(p.get("code")) is int:
                error["code"] = p["code"]
            res["errors"].append(error)
            finished.set()

    try:
        sc = sess.create_script(build_js(plan, list_only, stack, old_token, stack_mode, activity_method))
        sc.on("message", on_msg)
        sc.load()
        completed = finished.wait(wait)
        with lock:
            if not completed:
                finished.set()
                res["errors"].append({"ev": "query_timeout"})
            if res["errors"]:
                res["offers"].clear()
            res["query_complete"] = not res["errors"]
    finally:
        try:
            sess.detach()
        except Exception:
            pass  # The device may already have disconnected.
    return res


def query_offers_with_recovery(pid: int, **kwargs) -> dict:
    """Retry transient Frida connection failures once, only for read-only queries."""
    import frida
    transient = tuple(cls for name in ("TransportError", "ServerNotRunningError",
                                        "ProcessNotFoundError", "TimedOutError")
                      if isinstance((cls := getattr(frida, name, None)), type)
                      and issubclass(cls, Exception))
    try:
        return run_trial(pid, list_only=True, **kwargs)
    except transient:
        warn("Frida connection failed during the read-only check; reconnecting once.")
        ensure_frida_server()
        fresh_pid = launch_app()
        if not fresh_pid:
            raise RuntimeError("Google One could not be restarted for the read-only retry")
        return run_trial(fresh_pid, list_only=True, **kwargs)


def list_plan_a_catalog() -> dict:
    from multiline_ultra import DEFAULT_BILLING_MODULE_SOURCE, FridaBridge

    report = {"status": "offer_query_failed", "offers": [], "account_binding_verified": False}
    if not ensure_vending(retry_startup=True, restart=True):
        report["status"] = "play_store_not_started"
        if VENDING_DIAGNOSIS:
            report["diagnosis"] = VENDING_DIAGNOSIS
        return report
    pid = launch_app() or launch_app()
    if not pid:
        report["status"] = "app_not_started"
        return report

    module = "/data/local/tmp/eplus-plan-a-catalog-910.apk"
    try:
        ensure_module_apk(DEFAULT_BILLING_MODULE_SOURCE, module)
    except RuntimeError:
        report["status"] = "billing_module_setup_failed"
        return report
    try:
        target = get_target_frida_device(pid, SERIAL)
        report["offers"] = FridaBridge.read_catalog(target, pid, module, report=report)
    except Exception:
        warn("Plan A BillingClient 9.1.0 could not list monthly plans on the selected Android device.")
        return report
    if report["offers"] or not report.get("incomplete"):
        report["status"] = "listed"
    return report


def diagnose_launch_failure(fr: dict) -> tuple:
    """Explain why billing UI was not opened, without retrying purchases."""
    events = fr.get("errors") or []
    ev_names = {e.get("ev") for e in events if isinstance(e, dict)}
    if ev_names.intersection({"no_purchase", "no_matching_purchase", "stack_query_err", "stack_outer_err",
                              "stack_param_err", "mode_err"}):
        return ("subscription_update_unavailable",
                "Existing subscription token or replacement parameters were unavailable. "
                "No safe subscription update was launched. Inspect the Play subscription state.")
    if "choose_err" in ev_names and ("activity_thread_err" in ev_names or "no_activity" in ev_names):
        return ("activity_lookup_failed",
                "Both Java.choose and ActivityThread failed to locate a usable Activity. "
                "Check the recorded ART errors and the Android version; no checkout was opened.")
    if "choose_err" in ev_names:
        return ("activity_lookup_failed",
                "Java.choose failed; rerun with --activity-method thread to test the fallback.")
    if "activity_thread_err" in ev_names:
        return ("activity_lookup_failed",
                "ActivityThread lookup failed; try --activity-method choose on a compatible device.")
    if "no_activity" in ev_names:
        return ("no_activity",
                "Google One had no usable Android Activity; reopen the app in MuMu.")
    for event in events:
        if isinstance(event, dict) and event.get("ev") in (
                "launch_err", "launch_outer_err", "mode_err", "frida_script_error"):
            message = str(event.get("m") or event.get("message") or event["ev"])[:240]
            return ("billing_launch_error", message)
    result = fr.get("launched")
    if isinstance(result, dict):
        code = result.get("code")
        message = str(result.get("msg") or "")[:180]
        return ("billing_flow_error",
                f"BillingClient launchBillingFlow returned code={code}; message={message}.")
    return ("launch_failed",
            "No successful launchBillingFlow response was observed. "
            "Inspect the report's errors field; do not infer subscription success.")


def process(email, password="", totp_secret="", add=False, card=None,
            plan="auto", no_switch=False, list_only=False, stack=False,
            old_token="", stack_mode=None, activity_method="auto") -> dict:
    """Read metadata for the current Play profile; never mutate accounts or bill."""
    if not list_only or add or card or password or totp_secret or stack or old_token or stack_mode is not None:
        raise ValueError("Legacy checkout has been retired")
    rec = {"email": email, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "status": "unknown"}
    cur = current_play_account()
    rec["detected_play_account"] = cur or ""
    if email.lower() != "current@device" and (not cur or cur.lower() != email.lower()):
        rec["status"] = "wrong_account" if cur else "account_unverified"
        return rec
    from device_diagnostics import billing_installer_account_mismatch, mark_billing_check

    billing_marker = mark_billing_check(ADB, SERIAL) if (cur and ADB and SERIAL) else ""
    pid = launch_app()
    if not pid:
        warn("Google One did not start during the offer check; restarting it once.")
        pid = launch_app()
    if not pid:
        rec["status"] = "app_not_started"
        return rec
    fr = query_offers_with_recovery(pid, plan=plan, activity_method=activity_method)
    if cur and billing_installer_account_mismatch(ADB, SERIAL, cur, billing_marker):
        rec["status"] = "billing_installer_mismatch"
        rec["offers"] = []
        rec["query_complete"] = False
        rec["error"] = "Play Store Billing for Google One is bound to another Google account from app installer data."
        warn(rec["error"])
        return rec
    rec.update(fr)
    rec["status"] = "listed" if fr["query_complete"] else "offer_query_failed"
    if not fr["query_complete"]:
        rec["error"] = "No offer data returned; inspect BillingClient and Frida errors."
    return rec


# ---------- CLI entrypoint ----------
def do_check(serial=None):
    global ADB
    ADB = find_adb()
    ok(f"adb：{ADB}")
    pick_device(serial)
    ensure_root()
    ensure_network()
    ensure_preflight()
    ensure_module_apk()
    ensure_vending()
    try:
        import frida
        ok(f"frida：{frida.__version__}")
    except Exception:
        warn("Frida is missing on this computer; install it with: pip3 install frida")
    ok("Environment preflight passed; ready for further diagnostics")
    return 0


def main():
    global ADB, SERIAL
    ap = argparse.ArgumentParser(description="Google AI Android offer diagnostics (legacy checkout retired)")
    ap.add_argument("accounts", nargs="?", help=argparse.SUPPRESS)
    ap.add_argument("--account", help="Expected active Play profile email")
    ap.add_argument("--check", action="store_true", help="Check the Android, ADB and Frida environment")
    ap.add_argument("--list", action="store_true", help="List offer metadata without opening checkout")
    ap.add_argument("--catalog-only", action="store_true", help="List the Plan A catalog through BillingClient 9.1.0")
    ap.add_argument("--result-file", type=Path, help="Write the Plan A catalog to a new local JSON file")
    ap.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--mode", type=int, default=None, help=argparse.SUPPRESS)
    ap.add_argument("--old-token", default="", help=argparse.SUPPRESS)
    ap.add_argument("--stack", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--serial", default=None, help="ADB serial; required if multiple devices are online")
    ap.add_argument("--activity-method", choices=["auto", "choose", "thread"], default="auto",
                    help="Android Activity lookup: auto=Java.choose then ActivityThread fallback")
    ap.add_argument("--no-add", action="store_true", help="Do not add the account to Android")
    ap.add_argument("--no-switch", action="store_true",
                    help="Verify the current Google Play account without switching automatically")
    ap.add_argument("--plan", choices=["auto", "5x", "20x", "pro", "direct-ultra", "plana"],
                    help="Defaults to Plan A in list mode; 5x=Ultra 20TB; 20x=Ultra 30TB")
    a = ap.parse_args()
    if (not (a.check or a.list or a.catalog_only) or a.accounts or a.force or a.stack
            or a.old_token or a.mode is not None or (a.account and ":" in a.account)):
        ap.error("Legacy checkout has been retired. Open the toolkit dashboard and choose Pro or Ultra. No checkout started.")
    if a.result_file is not None and not a.catalog_only:
        ap.error("--result-file requires --catalog-only")
    if a.catalog_only and (a.check or a.account or a.accounts or a.force or a.stack
                           or a.old_token or a.mode is not None or a.plan is not None):
        ap.error("--catalog-only cannot be combined with account or checkout options")
    if a.plan is None:
        a.plan = "plana" if a.list else "auto"

    ADB = find_adb()
    if a.check:
        return do_check(serial=a.serial)

    pick_device(preferred=a.serial)
    ensure_root()
    ensure_network()
    ensure_preflight()
    if a.catalog_only:
        catalog = list_plan_a_catalog()
        result_file = a.result_file
        if result_file is None:
            REPORT_DIR.mkdir(exist_ok=True)
            (REPORT_DIR / "current.json").write_text(json.dumps(catalog), encoding="utf-8")
        else:
            with result_file.open("x", encoding="utf-8") as output:
                json.dump(catalog, output)
        if catalog["status"] == "listed":
            if catalog.get("incomplete"):
                print("Partial catalog: Google Play could not fetch all requested products.", flush=True)
            print(f"Plan A monthly plans returned: {len(catalog['offers'])}", flush=True)
        else:
            print(f"Plan A scan incomplete ({catalog['status']}).", flush=True)
            if catalog.get("diagnosis"):
                print(f"   {catalog['diagnosis']}", flush=True)
        return 0
    ensure_module_apk()
    play_started = ensure_vending(retry_startup=a.list)

    REPORT_DIR.mkdir(exist_ok=True)
    email = a.account or "current@device"
    try:
        if not play_started:
            rec = {"email": email, "status": "play_store_not_started"}
        else:
            rec = process(email, add=False, plan=a.plan, no_switch=True,
                          list_only=True, activity_method=a.activity_method)
    except UICaptureError:
        rec = {"email": email, "status": "ui_capture_failed"}
        (REPORT_DIR / report_filename(email)).write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        warn("Android UI capture failed. Restart the Android device and repeat the read-only check.")
        return 23
    except Exception as e:
        warn(f"{type(e).__name__}: {str(e)[:320]}")
        rec = {"email": email, "status": "exception", "error": str(e)[:320],
               "exception_type": type(e).__name__}
    (REPORT_DIR / report_filename(email)).write_text(
        json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"   Result: {rec.get('status')}")
    return 0


entry = main


# The original BillingClient hook and embedded DEX archive are maintained as assets.
# Paths are relative to this file, not the process working directory.
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
FRIDA_JS = (ASSETS_DIR / "frida" / "billing.js").read_text(encoding="utf-8")
MODULE_B64 = (ASSETS_DIR / "modules" / "module_521.b64").read_text(encoding="ascii").strip()

if __name__ == "__main__":
    sys.exit(entry())





