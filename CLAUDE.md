# CLAUDE.md

Context for Claude Code sessions working on this repo. Site-specific details (IPs, SSID, deployed devices) live in
`CLAUDE.local.md` (gitignored). Read it too if it exists.

## What this is

`deploy-tasmota` flashes and configures Tasmota on ESP8266/ESP8285 devices over UART, without any manual steps.
It started with the XY-WFUSB USB power switch and is meant to grow to other Tasmota-supported devices via
`devices/<name>.json` profiles.

```
setup.sh            checks/installs python3>=3.9 + venv, esptool, pyserial, serial-port group; creates .venv
deploy-tasmota.sh   thin wrapper -> .venv/bin/python deploy-tasmota.py "$@" (tells you to run setup.sh if missing)
deploy-tasmota.py   the whole pipeline (single file, stdlib + esptool + pyserial)
devices/*.json      device profiles: chip_match, flash_size, flash_mode, firmware_variant, template, commands
backups/            stock firmware dumps, <device>-<mac>-stock-<date>.bin (+.sha256)   [gitignored]
inventory/          one JSON record per deployed hostname (mac, ip, firmware, date)    [gitignored]
```

Typical run:
```
./deploy-tasmota.sh --device=xy-wfusb --usb-switcher=<switcher-ip> --hostname=xy-wfusb-0005 --ssid=<ssid>
```
Wi-Fi password: interactive prompt, or env `DEPLOY_TASMOTA_WIFI_PW` (web password: `DEPLOY_TASMOTA_WEB_PW`).
Other flags: `--skip-flash` (reconfigure only), `--no-backup`, `--confirm` (ask before erasing; default is no prompt),
`--tasmota-version X.Y.Z`, `--firmware <bin|url>`, `--port`, `--dry-run`, `--list-devices`.

## Hardware setup (the script depends on it)

```
PC USB -> [Tasmota USB switcher] -> CP2102 USB-UART -> 4-pin bed-of-nails clip -> target's 6-pin header
```
- The switcher (an XY-WFUSB already running Tasmota) powers the **adapter and target together**. Switcher OFF means
  `/dev/ttyUSB0` disappears. The script switches it ON if no port exists and uses `/dev/serial/by-id/...`.
- The clip keeps **GPIO0 low**, so every power-up **and every Tasmota software restart** lands in the ROM
  bootloader (`boot mode:(1,7)`). The adapter's DTR/RTS are not wired, so there is no auto-reset.

## Hard-won facts (don't re-learn these)

1. **Booting the firmware with GPIO0 held low:** connect to the ROM loader *without* the stub and send
   `flash_begin(0,0); flash_finish(False)` (ROM "run user code"). That's `Target.boot_tasmota()`.
2. **The esptool 5.7 stub ignores RUN_USER_CODE** and `flash_finish(True)`. Once the stub runs, only a power-cycle
   gets back to the ROM. After `change_baud(460800)` the stub also stays at 460800, so a fresh esptool run (syncing at
   115200) fails with "No serial data received". The flow is therefore: one esptool session for backup + erase + write,
   then power-cycle, then ROM run-user-code.
3. **esptool 5 connect modes use hyphens:** `"no-reset"`. `"no_reset"` silently falls back to a DTR/RTS reset.
4. **Tasmota 16 HTTP Referer check** is ON by default (`SetOption128 0`). Requests without a `Referer` header get the
   TCP connection accepted, then closed after about 2 s with no reply, on every path except `/`. Browsers work, curl and
   scripts don't. Fix: `SetOption128 1` (in the xy-wfusb profile).
5. **Commands that restart Tasmota** (Hostname, Module, SSID1, Password1, WebPassword, ...) wait until the Backlog is
   empty, so the whole config goes in **one Backlog** and there is one restart. `;` can't appear in values.
6. **Wi-Fi debugging:** `WIF: Connect failed as AP cannot be reached` = SSID not found (typo, or 5 GHz). Wrong
   passwords give a different message. `WifiScan 1`, wait about 10 s, then `WifiScan` lists what the device sees.
   (A real incident: an extra `_` in the SSID.)
7. **ESP8285 = flash mode `dout`.** The XY-WFUSB is an ESP8285H16 with 2 MB flash.
8. The XY-WFUSB switches **only USB VBUS** with an electronic switch (likely a MOSFET; it is **not** a relay, despite
   Tasmota calling GPIO5 "Relay1"). Manufacturer rating 3.5–20V / 5A, so 12V is in range (only 5V tested so far).
   D+/D- pass through, so data can't be disconnected. PD can't negotiate >5V through USB-A; QC can.
9. ESP8266 web server handles one request at a time. Space out HTTP calls and retry once.

## Working rules

- **Flashing erases a device.** Only run a real (non `--dry-run`) deploy, or `--skip-flash` reconfigure, when the user
  asked for it in this session. `--dry-run` and `--list-devices` are always safe.
- **Secrets:** never put Wi-Fi or web passwords in files, commit messages, inventory or logs. The script masks them
  (`mask()`). Don't ask the user to paste passwords into the chat. Suggest the prompt or the env var in their own
  terminal. The repo is public: keep IPs, SSIDs and MACs out of committed files (they go in `CLAUDE.local.md`).
- **Python >= 3.9 compatible** (setup.sh allows it): no nested same-type quotes in f-strings, no 3.10+ only syntax
  in runtime paths (`X | None` annotations are fine thanks to `from __future__ import annotations`).
- Keep it a single dependency-light script. New device = new JSON profile. Only add code when a device needs
  behaviour the profile can't express.
- After code changes: `python3 -m py_compile deploy-tasmota.py`, then a `--dry-run`, then (if hardware is attached and
  the user agrees) `--skip-flash` against a test dongle. That's non-destructive except a restart.
- Commits end with the Co-Authored-By trailer. Push only when the user asks.

## Ideas / roadmap (not done yet)

- MQTT options (`--mqtt-host/--mqtt-user/--mqtt-topic`) for Home Assistant
- static IP (`IPAddress1..4`)
- auto-reset adapters (DTR/RTS wired to EN/GPIO0, NodeMCU style) so no switcher or clip is needed
- `--restore` to write a stock backup back
- batch deploys from a CSV of hostnames
- name inventory records by MAC (or drop stale records when a MAC gets a new hostname)
- more device profiles (Sonoff Basic, Shelly 1, ...)
