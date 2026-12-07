#!/usr/bin/env python3
"""Fallback StoryBox setup hotspot manager.

wlan0 is managed by NetworkManager and connects to the saved home Wi-Fi.
wlan1 is reserved for the temporary StoryBox setup AP.
"""
import json
import os
import signal
import subprocess
import time
from pathlib import Path

WIFI_INTERFACE = "wlan0"
HOTSPOT_INTERFACE = "wlan1"
HOTSPOT_IP = "192.168.4.1/24"

HOTSPOT_CONFIG = "/etc/storybox/hostapd.conf"
DNSMASQ_CONFIG = "/etc/storybox/dnsmasq.conf"
PORTAL_SCRIPT = "/opt/storybox/src/storybox/wifi/portal.py"

CHECK_INTERVAL = 10
DISCONNECTED_CHECKS = 3

RESET_REQUEST_FILE = Path("/home/admin/.local/share/storybox/wifi-reset-request.json")
RESET_RESULT_FILE = Path("/home/admin/.local/share/storybox/wifi-reset-result.json")
HOME_WIFI_UUID = "de3dc8c1-c5f2-4c76-9ffc-ac6221790b2a"

running = True
processes = {}


def log(message):
    print(f"[StoryBox Wi-Fi] {message}", flush=True)


def command(*args, timeout=10):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def wifi_connected():
    """Use NetworkManager's state, rather than a competing wpa_supplicant."""
    try:
        result = command(
            "/usr/bin/nmcli", "-g", "GENERAL.STATE",
            "device", "show", WIFI_INTERFACE
        )
        state = result.stdout.strip()
        return result.returncode == 0 and state.startswith("100")
    except (OSError, subprocess.SubprocessError):
        return False


def start_process(name, args):
    existing = processes.get(name)
    if existing and existing.poll() is None:
        return True

    log(f"Starting {name}")
    try:
        process = subprocess.Popen(args, start_new_session=True)
    except OSError as exc:
        log(f"ERROR: could not start {name}: {exc}")
        return False

    processes[name] = process
    time.sleep(1)
    if process.poll() is not None:
        log(f"ERROR: {name} exited unexpectedly (code {process.returncode})")
        processes.pop(name, None)
        return False
    return True


def stop_process(name):
    process = processes.pop(name, None)
    if process and process.poll() is None:
        log(f"Stopping {name}")
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def start_hotspot():
    log("Starting StoryBox setup hotspot on wlan1")
    result = command("/usr/sbin/ip", "link", "set", HOTSPOT_INTERFACE, "up")
    if result.returncode:
        log(f"ERROR: cannot bring {HOTSPOT_INTERFACE} up: {result.stderr.strip()}")
        return False

    result = command("/usr/sbin/ip", "-4", "addr", "show", HOTSPOT_INTERFACE)
    if HOTSPOT_IP.split("/")[0] not in result.stdout:
        result = command(
            "/usr/sbin/ip", "addr", "add", HOTSPOT_IP, "dev", HOTSPOT_INTERFACE
        )
        if result.returncode and "File exists" not in result.stderr:
            log(f"ERROR: cannot assign hotspot IP: {result.stderr.strip()}")
            return False

    started = []
    try:
        for name, args in (
            ("hostapd", ["/usr/sbin/hostapd", HOTSPOT_CONFIG]),
            ("dnsmasq", ["/usr/sbin/dnsmasq", "--no-daemon",
                         f"--conf-file={DNSMASQ_CONFIG}"]),
            ("portal", ["/usr/bin/python3", "-u", PORTAL_SCRIPT]),
        ):
            if not start_process(name, args):
                raise RuntimeError(f"{name} failed to start")
            started.append(name)
        return True
    except RuntimeError as exc:
        log(f"ERROR: {exc}; stopping partial hotspot")
        for name in reversed(started):
            stop_process(name)
        return False


def stop_hotspot():
    log("Stopping StoryBox setup hotspot")
    for name in ("portal", "dnsmasq", "hostapd"):
        stop_process(name)


def shutdown(signum, frame):
    global running
    running = False


signal.signal(signal.SIGTERM, shutdown)
signal.signal(signal.SIGINT, shutdown)


def process_reset_request(hotspot_active):
    if not RESET_REQUEST_FILE.exists():
        return False, hotspot_active

    request = None
    hotspot_started = hotspot_active
    try:
        request = json.loads(RESET_REQUEST_FILE.read_text(encoding="utf-8"))
        request_id = request.get("request_id")
        expires_at = float(request.get("expires_at", 0))
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("Invalid reset request ID")
        if expires_at < time.time():
            raise ValueError("Reset request expired")

        RESET_REQUEST_FILE.unlink(missing_ok=True)

        listed = command(
            "/usr/bin/nmcli", "-g", "UUID", "connection", "show"
        )
        if listed.returncode:
            raise RuntimeError(listed.stderr.strip() or "Cannot list NetworkManager profiles")

        # Start and verify the setup hotspot before removing the home profile.
        if not hotspot_started:
            if not start_hotspot():
                raise RuntimeError("Could not start the StoryBox setup hotspot")
            hotspot_started = True

        if HOME_WIFI_UUID in listed.stdout.splitlines():
            removed = command(
                "/usr/bin/nmcli", "connection", "delete",
                "uuid", HOME_WIFI_UUID,
            )
            if removed.returncode:
                raise RuntimeError(
                    removed.stderr.strip() or "Could not remove StoryBox Home profile"
                )

        result = {"request_id": request_id, "ok": True}
        log("Home Wi-Fi removed and StoryBox setup hotspot is active")
    except Exception as exc:
        result = {
            "request_id": request.get("request_id") if isinstance(request, dict) else None,
            "ok": False,
            "error": str(exc),
        }
        log(f"ERROR: Wi-Fi reset request failed: {exc}")

    temp_file = RESET_RESULT_FILE.with_suffix(".tmp")
    try:
        temp_file.write_text(json.dumps(result) + "\n", encoding="utf-8")
        os.chmod(temp_file, 0o644)
        os.replace(temp_file, RESET_RESULT_FILE)
        return result.get("ok") is True, hotspot_started
    except OSError as exc:
        log(f"ERROR: could not write Wi-Fi reset acknowledgement: {exc}")
        return False, hotspot_started


def main():
    log("Manager started: wlan0=home Wi-Fi, wlan1=fallback setup hotspot")
    hotspot_active = False
    disconnected_count = 0

    while running:
        reset_completed, hotspot_active = process_reset_request(hotspot_active)
        if reset_completed:
            disconnected_count = DISCONNECTED_CHECKS
            time.sleep(CHECK_INTERVAL)
            continue

        connected = wifi_connected()
        if connected:
            disconnected_count = 0
            if hotspot_active:
                stop_hotspot()
                hotspot_active = False
        else:
            disconnected_count += 1
            if disconnected_count >= DISCONNECTED_CHECKS and not hotspot_active:
                hotspot_active = start_hotspot()
        time.sleep(CHECK_INTERVAL)

    stop_hotspot()
    log("Manager stopped")


if __name__ == "__main__":
    main()
