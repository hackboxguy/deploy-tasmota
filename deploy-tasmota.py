#!/usr/bin/env python3
"""deploy-tasmota: flash and configure Tasmota on ESP-based devices over UART.

Pipeline (each step can be skipped):
  1. power-cycle the target into its ROM bootloader (via a Tasmota USB power switch, or by hand)
  2. back up the stock firmware (once per MAC)
  3. erase + write Tasmota (single esptool session)
  4. boot Tasmota via the ROM "run user code" command (works while GPIO0 is still held low)
  5. configure it over the serial console (names, template, options, Wi-Fi, web password)
  6. verify: read settings back, wait for a DHCP address, query the HTTP API

Device-specific settings live in devices/<name>.json.
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import glob
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import serial
import esptool
import esptool.cmds as escmds
from esptool.util import flash_size_bytes

ROOT = Path(__file__).resolve().parent
DEVICES_DIR = ROOT / "devices"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "deploy-tasmota"
TASMOTA_OTA = "https://ota.tasmota.com/tasmota"

# Tasmota commands that schedule a restart once the backlog is empty
RESTARTING_CMDS = {"module", "hostname", "ssid1", "ssid2", "password1", "password2",
                   "restart", "template", "wifi", "webpassword"}


# --------------------------------------------------------------------------- helpers
def log(msg: str) -> None:
    print(f"[deploy] {msg}", flush=True)


def die(msg: str) -> None:
    print(f"[deploy] ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def load_profile(name: str) -> dict:
    path = DEVICES_DIR / f"{name}.json"
    if not path.exists():
        die(f"unknown device '{name}'. Available: {', '.join(list_profiles()) or '(none)'}")
    return json.loads(path.read_text())


def list_profiles() -> list[str]:
    return sorted(p.stem for p in DEVICES_DIR.glob("*.json"))


def find_ports() -> list[str]:
    by_id = sorted(glob.glob("/dev/serial/by-id/*"))
    return by_id or sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))


def autodetect_port() -> str:
    by_id = sorted(glob.glob("/dev/serial/by-id/*"))
    if len(by_id) == 1:
        return by_id[0]  # stable across re-enumeration (adapter power-cycled by the switcher)
    tty = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    if len(tty) == 1:
        return tty[0]
    die(f"cannot auto-detect serial port (found: {by_id or tty or 'none'}); use --port")


def wait_for_port(port: str, timeout: float = 15) -> None:
    t = time.time()
    while not os.path.exists(port):
        if time.time() - t > timeout:
            die(f"serial port {port} did not appear within {timeout:.0f}s")
        time.sleep(0.25)
    time.sleep(0.8)  # let udev finish permissions


def open_serial(port: str) -> serial.Serial:
    s = serial.Serial()
    s.port, s.baudrate, s.timeout = port, 115200, 0.2
    s.dtr = s.rts = False  # set before open: never pulse EN/GPIO0 on auto-reset adapters
    s.open()
    return s


# --------------------------------------------------------------------------- USB power switch
class UsbSwitcher:
    """A Tasmota USB power switch (e.g. XY-WFUSB) that powers the target/flasher adapter."""

    def __init__(self, host: str, password: str | None = None):
        self.host, self.password = host, password

    def cmd(self, command: str) -> dict:
        q = {"cmnd": command}
        if self.password:
            q.update(user="admin", password=self.password)
        url = f"http://{self.host}/cm?{urllib.parse.urlencode(q)}"
        for attempt in range(3):
            try:
                with urllib.request.urlopen(url, timeout=8) as r:
                    return json.loads(r.read().decode())
            except Exception as e:  # ESP web server is single-threaded; retry once or twice
                err = e
                time.sleep(1)
        die(f"USB switcher {self.host} not reachable: {err}")

    def power(self, on: bool) -> None:
        state = self.cmd("Power ON" if on else "Power OFF").get("POWER")
        if state != ("ON" if on else "OFF"):
            die(f"USB switcher did not switch {'on' if on else 'off'} (got {state})")

    def power_cycle(self, off_secs: float = 2.0) -> None:
        log(f"power-cycling target via USB switcher {self.host}")
        self.power(False)
        time.sleep(off_secs)
        self.power(True)


# --------------------------------------------------------------------------- target handling
class Target:
    def __init__(self, port: str, switcher: UsbSwitcher | None, confirm: bool):
        self.port, self.switcher, self.confirm = port, switcher, confirm

    # -- power / bootloader -------------------------------------------------
    def power_cycle(self, why: str) -> None:
        if self.switcher:
            self.switcher.power_cycle()
        else:
            input(f"\n>>> {why}\n>>> Power-cycle the device now (keep GPIO0 low to enter the bootloader), "
                  "then press Enter... ")
        wait_for_port(self.port)

    def connect_rom(self, why: str) -> esptool.loader.ESPLoader:
        """Return a connection to the ROM bootloader (not the stub), power-cycling if needed."""
        for attempt in range(3):
            if attempt or not os.path.exists(self.port):
                self.power_cycle(why)
            try:
                esp = escmds.detect_chip(self.port, 115200, "no-reset", connect_attempts=3)
            except Exception as e:
                log(f"bootloader not reachable ({str(e).splitlines()[0]})")
                continue
            if esp.IS_STUB:
                log("a stale esptool stub is running; it cannot boot the firmware -> power-cycle")
                esp._port.close()
                continue
            return esp
        die("could not reach the ROM bootloader (is GPIO0 held low at power-up? TX/RX swapped?)")

    # -- flashing -------------------------------------------------------------
    def flash(self, profile: dict, firmware: Path, backup_dir: Path | None, device: str) -> str:
        esp = self.connect_rom("enter the bootloader for flashing")
        try:
            chip = esp.get_chip_description()
            mac = ":".join(f"{b:02x}" for b in esp.read_mac())
            log(f"connected: {chip}, MAC {mac}")
            want = profile.get("chip_match")
            if want and want not in chip:
                die(f"chip '{chip}' does not match profile ('{want}'); wrong device on the clip?")
            esp = esp.run_stub()
            flash_size = escmds.detect_flash_size(esp) or profile.get("flash_size", "1MB")
            esp.flash_set_parameters(flash_size_bytes(flash_size))
            log(f"flash size {flash_size}")
            if firmware.stat().st_size > flash_size_bytes(flash_size):
                die("firmware is larger than the flash")
            esp.change_baud(460800)

            if backup_dir:
                self._backup(esp, flash_size, backup_dir, device, mac)

            if self.confirm:
                if input(f"Erase {mac} and write {firmware.name}? [y/N] ").strip().lower() != "y":
                    die("aborted by user")
            log("erasing + writing firmware")
            escmds.write_flash(esp, [(0, str(firmware))], flash_mode=profile.get("flash_mode", "dout"),
                               flash_size="keep", erase_all=True)
            log("firmware written and verified")
            return mac
        finally:
            esp._port.close()

    def _backup(self, esp, flash_size: str, backup_dir: Path, device: str, mac: str) -> None:
        backup_dir.mkdir(parents=True, exist_ok=True)
        tag = mac.replace(":", "")
        existing = sorted(backup_dir.glob(f"*-{tag}-*.bin"))
        if existing:
            log(f"backup for {mac} already exists ({existing[0].name}); not overwriting")
            return
        out = backup_dir / f"{device}-{tag}-stock-{dt.date.today():%Y%m%d}.bin"
        log(f"backing up {flash_size} of flash to {out}")
        data = esp.read_flash(0, flash_size_bytes(flash_size))
        out.write_bytes(data)
        (out.with_suffix(".bin.sha256")).write_text(f"{hashlib.sha256(data).hexdigest()}  {out.name}\n")

    # -- Tasmota serial console ----------------------------------------------
    def tasmota_alive(self) -> bool:
        if not os.path.exists(self.port):
            return False
        with open_serial(self.port) as s:
            s.reset_input_buffer()
            s.write(b"\r\nDeviceName\r\n")
            return '"DeviceName"' in read_for(s, 1.5)

    def boot_tasmota(self) -> None:
        """Make sure Tasmota is running; boot it from the ROM loader if necessary."""
        t = time.time()
        while time.time() - t < 5:  # devices without GPIO0 held low boot Tasmota by themselves
            if self.tasmota_alive():
                return
            time.sleep(0.5)
        esp = self.connect_rom("boot Tasmota")
        esp.flash_begin(0, 0)
        esp.flash_finish(False)  # ROM: run user code (boots firmware even with GPIO0 low)
        esp._port.close()
        t = time.time()
        while time.time() - t < 15:
            time.sleep(1)
            if self.tasmota_alive():
                log("Tasmota is running")
                return
        die("Tasmota did not start after 'run user code'")

    def console(self, command: str, wait: float = 1.5) -> dict:
        """Send one console command; return all RSL JSON payloads merged."""
        with open_serial(self.port) as s:
            s.reset_input_buffer()
            s.write((command + "\r\n").encode())
            return parse_rsl(read_for(s, wait))

    def wait_restart_then_boot(self) -> None:
        """After a restarting command, wait for the reset (lands in ROM loader if GPIO0 is low), then boot."""
        with open_serial(self.port) as s:
            t, buf = time.time(), ""
            while time.time() - t < 20 and "rst cause" not in buf:
                buf += read_for(s, 0.5)
        time.sleep(1)
        self.boot_tasmota()


def read_for(s: serial.Serial, secs: float) -> str:
    t, d = time.time(), b""
    while time.time() - t < secs:
        d += s.read(1024)
    return d.decode(errors="replace")


RSL_RE = re.compile(r"RSL: \S+ = (\{.*\})\s*$")


def parse_rsl(text: str) -> dict:
    out: dict = {}
    for line in text.splitlines():
        m = RSL_RE.search(line)
        if m:
            try:
                out.update(json.loads(m.group(1)))
            except json.JSONDecodeError:
                pass
    return out


# --------------------------------------------------------------------------- firmware
def get_firmware(spec: str | None, profile: dict, version: str | None) -> Path:
    if spec and Path(spec).exists():
        path = Path(spec)
    else:
        if spec:
            url = spec
        else:
            variant = profile.get("firmware_variant", "tasmota")
            rel = f"release-{version}" if version else "release"
            url = f"{TASMOTA_OTA}/{rel}/{variant}.bin"
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = CACHE_DIR / (hashlib.sha256(url.encode()).hexdigest()[:12] + "-" + Path(urllib.parse.urlparse(url).path).name)
        if not path.exists() or (not version and not spec and time.time() - path.stat().st_mtime > 86400):
            log(f"downloading {url}")
            tmp = path.with_suffix(".part")
            try:
                urllib.request.urlretrieve(url, tmp)
            except Exception as e:
                die(f"firmware download failed: {e}")
            tmp.replace(path)
        else:
            log(f"using cached firmware {path}")
    data = path.read_bytes()
    if not data or data[0] != 0xE9:
        die(f"{path} is not an ESP firmware image (bad magic byte)")
    log(f"firmware {path.name}: {len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()[:16]}...")
    return path


# --------------------------------------------------------------------------- configuration
def build_config(profile: dict, a) -> list[str]:
    cmds = [f"DeviceName {a.hostname}", f"FriendlyName1 {a.hostname}", f"Hostname {a.hostname}"]
    if profile.get("template"):
        cmds += ["Template " + json.dumps(profile["template"], separators=(",", ":")), "Module 0"]
    cmds += profile.get("commands", [])
    if a.web_login_pw:
        cmds.append(f"WebPassword {a.web_login_pw}")
    if a.ssid:
        cmds += [f"SSID1 {a.ssid}", f"Password1 {a.pw}"]
    for c in cmds:
        if ";" in c:
            die(f"';' is not allowed in values (Tasmota Backlog separator): {c.split()[0]}")
    return cmds


def mask(cmd: str) -> str:
    head = cmd.split()[0]
    return f"{head} ****" if head.lower() in ("password1", "password2", "webpassword") else cmd


def configure(t: Target, profile: dict, a) -> None:
    cmds = build_config(profile, a)
    t.boot_tasmota()
    log("sending configuration:\n    " + "\n    ".join(mask(c) for c in cmds))
    res = t.console("Backlog " + "; ".join(cmds), wait=2 + 0.3 * len(cmds))
    if not res:
        die("no response to the configuration Backlog")
    log("waiting for Tasmota to restart and apply it")
    t.wait_restart_then_boot()

    # verify the settings survived the restart
    checks = {"DeviceName": a.hostname, "Hostname": a.hostname}
    if a.ssid:
        checks["SSId1"] = a.ssid
    got = {}
    for k in list(checks) + (["Template"] if profile.get("template") else []):
        got.update(t.console(k if k != "SSId1" else "SSID1"))
    bad = [f"{k}={got.get(k)!r} (want {v!r})" for k, v in checks.items() if got.get(k) != v]
    if profile.get("template") and got.get("GPIO") != profile["template"]["GPIO"]:
        bad.append("template GPIO mismatch")
    if bad:
        die("settings not applied: " + ", ".join(bad))
    log("settings verified over serial")


def wait_for_ip(t: Target, ssid: str, timeout: float) -> str | None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        ip = t.console("Status 5", wait=1.5).get("StatusNET", {}).get("IPAddress")
        if ip and ip != "0.0.0.0":
            return ip
        time.sleep(2)
    t.console("WifiScan 1", 1)
    time.sleep(12)
    scan = t.console("WifiScan", 3).get("WiFiScan", {})
    nets = [n.get("SSId") for n in scan.values() if isinstance(n, dict)]
    log(f"no IP after {timeout:.0f}s. Networks the device can see: {nets}")
    if ssid not in nets:
        log(f"'{t.ssid}' is not among them: check the SSID spelling (2.4 GHz only)")
    else:
        log("SSID is visible: the Wi-Fi password is probably wrong")
    return None


def verify_http(ip: str, a) -> dict:
    q = {"cmnd": "Status 0"}
    if a.web_login_pw:
        q.update(user="admin", password=a.web_login_pw)
    with urllib.request.urlopen(f"http://{ip}/cm?{urllib.parse.urlencode(q)}", timeout=10) as r:
        return json.loads(r.read().decode())


# --------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description="Flash and configure Tasmota devices over UART.",
                                 formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--device", help="device profile (devices/<name>.json)")
    ap.add_argument("--hostname", help="DeviceName/FriendlyName/Hostname, e.g. xy-wfusb-0003")
    ap.add_argument("--ssid", help="Wi-Fi SSID (2.4 GHz)")
    ap.add_argument("--pw", help="Wi-Fi password (prefer env DEPLOY_TASMOTA_WIFI_PW or the prompt)")
    ap.add_argument("--web-login-pw", help="web UI password for user 'admin' (env DEPLOY_TASMOTA_WEB_PW)")
    ap.add_argument("--usb-switcher", metavar="IP", help="Tasmota USB power switch feeding the flasher adapter")
    ap.add_argument("--usb-switcher-pw", help="web password of the USB switcher, if set")
    ap.add_argument("--port", help="serial port (default: auto-detect, prefers /dev/serial/by-id)")
    ap.add_argument("--firmware", help="local .bin or URL (default: official release for the profile)")
    ap.add_argument("--tasmota-version", help="pin a release, e.g. 16.0.0 (default: latest release)")
    ap.add_argument("--backup-dir", default=str(ROOT / "backups"), help="where stock firmware dumps go")
    ap.add_argument("--no-backup", action="store_true", help="skip the stock firmware backup")
    ap.add_argument("--skip-flash", action="store_true", help="only (re)configure an already flashed device")
    ap.add_argument("--wifi-timeout", type=float, default=60, help="seconds to wait for a DHCP address")
    ap.add_argument("--confirm", action="store_true", help="ask before erasing (default: no prompt)")
    ap.add_argument("--dry-run", action="store_true", help="show what would be done, touch nothing")
    ap.add_argument("--list-devices", action="store_true", help="list device profiles and exit")
    a = ap.parse_args()

    if a.list_devices:
        for n in list_profiles():
            print(f"{n:16} {load_profile(n).get('description', '')}")
        return
    if not a.device or not a.hostname:
        ap.error("--device and --hostname are required")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,31}", a.hostname):
        ap.error("--hostname: letters, digits and '-' only, max 32 chars")

    profile = load_profile(a.device)
    a.pw = a.pw or os.environ.get("DEPLOY_TASMOTA_WIFI_PW")
    a.web_login_pw = a.web_login_pw or os.environ.get("DEPLOY_TASMOTA_WEB_PW")
    if a.ssid and not a.pw and not a.dry_run:
        a.pw = getpass.getpass(f"Wi-Fi password for '{a.ssid}': ")
    cmds = build_config(profile, a)
    switcher = UsbSwitcher(a.usb_switcher, a.usb_switcher_pw) if a.usb_switcher and not a.dry_run else None
    if switcher:
        state = switcher.cmd("Power").get("POWER")
        log(f"USB switcher {a.usb_switcher}: power is {state}")
        if state != "ON" and not (a.port and os.path.exists(a.port)) and not find_ports():
            log("switching it on so the serial adapter appears")
            switcher.power(True)
            t0 = time.time()
            while not find_ports() and time.time() - t0 < 15:
                time.sleep(0.5)
    port = a.port or (None if a.dry_run else autodetect_port())

    if a.dry_run:
        log(f"device={a.device} port={port or '(auto)'} switcher={a.usb_switcher or '(manual power-cycle)'}")
        log(f"flash: {'no' if a.skip_flash else 'yes'}; backup: {'no' if a.no_backup or a.skip_flash else a.backup_dir}")
        if not a.skip_flash:
            get_firmware(a.firmware, profile, a.tasmota_version)
        log("config Backlog:\n    " + "\n    ".join(mask(c) for c in cmds))
        return

    t = Target(port, switcher, a.confirm)

    if not a.skip_flash:
        fw = get_firmware(a.firmware, profile, a.tasmota_version)
        t.flash(profile, fw, None if a.no_backup else Path(a.backup_dir), a.device)
        # the stub can't start the firmware -> power-cycle into the ROM loader, then "run user code"
        t.power_cycle("flashing done, power-cycle to boot Tasmota")
    configure(t, profile, a)

    st = t.console("Status 2").get("StatusFWR", {})
    log(f"firmware: Tasmota {st.get('Version', '?')}")
    ip = wait_for_ip(t, a.ssid, a.wifi_timeout) if a.ssid else None
    mac = t.console("Status 5").get("StatusNET", {}).get("Mac")
    record = {"device": a.device, "hostname": a.hostname, "mac": mac, "firmware": st.get("Version"),
              "deployed": dt.datetime.now().isoformat(timespec="seconds")}
    if ip:
        log(f"Wi-Fi connected, IP {ip}")
        record["ip"] = ip
        try:
            status = verify_http(ip, a)
            log(f"HTTP API OK: {status.get('Status', {}).get('DeviceName')} "
                f"power={status.get('StatusSTS', {}).get('POWER')}")
        except Exception as e:
            log(f"WARNING: HTTP API check on {ip} failed: {e}")
    inv = ROOT / "inventory"
    inv.mkdir(exist_ok=True)
    (inv / f"{a.hostname}.json").write_text(json.dumps(record, indent=2) + "\n")
    log(f"done. Record written to inventory/{a.hostname}.json")
    if a.ssid and not ip:
        sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        die("interrupted")
