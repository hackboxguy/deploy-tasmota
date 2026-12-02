# deploy-tasmota

Automated flashing and configuration of [Tasmota](https://tasmota.github.io/) on ESP-based devices over UART.
It backs up the stock firmware, flashes Tasmota, sets names, template, options, Wi-Fi and web password over the
serial console, and checks that the device joins Wi-Fi and answers on its HTTP API. You don't need to join the
device's access point or touch the web UI.

## Quick start

```bash
./setup.sh                      # checks/installs python3 + venv, esptool, pyserial, serial-port permissions
./deploy-tasmota.sh --list-devices
./deploy-tasmota.sh --device=xy-wfusb --usb-switcher=192.168.1.53 --hostname=xy-wfusb-0003 --ssid=MyWifi
                                # prompts for the Wi-Fi password
```

## Hardware setup

```
 PC USB ──> [Tasmota USB switcher, e.g. XY-WFUSB @ 192.168.1.53] ──> USB-UART adapter (CP210x) ──> clip ──> target
                     ▲ switched over Wi-Fi by the script                 3V3 / GND / TX / RX (+ GPIO0 held low)
```

- The target must start in the **ROM bootloader** when powered, so GPIO0 has to be held low at power-up (by the
  clip/jig). The script then never needs GPIO0 released: it boots Tasmota with the ROM's *run user code* command.
- `--usb-switcher` names a Tasmota USB power switch that powers the adapter and target, so the script can
  power-cycle the target itself. Without it, the script asks you to power-cycle by hand (up to 2 times per deploy).
- With a switcher, the adapter re-enumerates on each power-cycle. The script uses `/dev/serial/by-id/...` so the
  path stays stable. Pass `--port` if more than one adapter is connected.

## What a deploy does

1. Power-cycles the target into the ROM bootloader and checks the chip against the profile (`chip_match`).
2. Backs up the full flash to `backups/<device>-<mac>-stock-<date>.bin` (+ `.sha256`). This runs once per MAC,
   so a re-deploy never overwrites the vendor backup.
3. Erases and writes Tasmota in the same esptool session (`--erase-all`, flash mode from the profile), then verifies
   the hash.
4. Power-cycles again and boots Tasmota via the ROM loader.
5. Sends one `Backlog`: `DeviceName`/`FriendlyName1`/`Hostname`, `Template` + `Module 0`, the profile's extra
   `commands`, `WebPassword`, `SSID1`/`Password1`.
6. After Tasmota restarts, reads the settings back over serial, waits for a DHCP address (on failure it runs a Wi-Fi
   scan and tells you whether the SSID is visible, i.e. typo vs. wrong password), and queries `/cm?cmnd=Status 0`.
7. Writes `inventory/<hostname>.json` (device, firmware, IP, MAC, date; no secrets).

## Options

| Option | Meaning |
|---|---|
| `--device` | profile name from `devices/` (see `--list-devices`) |
| `--hostname` | DeviceName / FriendlyName1 / Hostname |
| `--ssid` | Wi-Fi SSID (ESP8266/8285: 2.4 GHz, WPA2) |
| `--pw` | Wi-Fi password. Prefer the prompt or env `DEPLOY_TASMOTA_WIFI_PW`: command-line args end up in shell history and `ps` |
| `--web-login-pw` | web UI password (user `admin`), or env `DEPLOY_TASMOTA_WEB_PW`. Omit for no password |
| `--usb-switcher` / `--usb-switcher-pw` | IP (and web password, if any) of the Tasmota USB power switch |
| `--port` | serial port (default: auto-detect) |
| `--firmware` | local `.bin` or URL instead of the official release |
| `--tasmota-version` | pin a release, e.g. `16.0.0` (default: latest; downloads are cached in `~/.cache/deploy-tasmota`) |
| `--skip-flash` | only (re)configure an already flashed device |
| `--no-backup` | skip the stock firmware dump |
| `--confirm` | ask before erasing (default: no prompt; the stock backup is taken first anyway) |
| `--dry-run` | show the plan and the config Backlog (passwords masked), touch nothing |

`;` can't be used in values (it's Tasmota's Backlog separator). The script refuses such values.

## Adding a device

Create `devices/<name>.json`:

```json
{
  "description": "one line shown by --list-devices",
  "chip_match": "ESP8285",
  "flash_size": "2MB",
  "flash_mode": "dout",
  "firmware_variant": "tasmota",
  "template": {"NAME": "...", "GPIO": [...], "FLAG": 0, "BASE": 18},
  "commands": ["SetOption128 1"]
}
```

- `chip_match`: substring of esptool's chip description (`ESP8266EX`, `ESP8285`, ...). Mismatch → abort.
- `firmware_variant`: file name under `ota.tasmota.com/tasmota/release/` (`tasmota`, `tasmota-lite`, `tasmota-sensors`, ...).
- `template`: from [templates.blakadder.com](https://templates.blakadder.com/). Omit it for devices that use a built-in module.
- `commands`: any extra Tasmota console commands (no `;`).

## Device notes

### xy-wfusb (XY-WFUSB / Sinilink USB switch)
- ESP8285 with 2 MB of built-in flash. Needs flash mode `dout`.
- Power is switched by an electronic switch (likely a MOSFET, not a relay) on USB VBUS only; rated 3.5–20V / 5A
  per the manufacturer (unverified above 5V). D+/D- pass straight through, so data can't be disconnected.
  USB-C PD can't negotiate 12V/20V through it (no CC lines on USB-A); QC can, since it signals over D+/D-.
- `SetOption128 1`: in Tasmota 16 the HTTP Referer check is on by default. Requests without a `Referer` header
  (curl, scripts, Home Assistant) then get an empty reply after about 2 s on every path except `/`.
- Control: `curl "http://<ip>/cm?cmnd=Power%20ON"` (`OFF`, `TOGGLE`, `Power` to read the state).

## Troubleshooting

- **`No serial data received`**: the target isn't in the bootloader (GPIO0 not low at power-up), or TX/RX are swapped.
- **A stale esptool stub** (left running at 460800 baud by an interrupted run) can't be told to boot the firmware.
  The script detects this and power-cycles.
- **No IP**: the script reports whether the SSID is visible to the device. Not visible → typo or 5 GHz-only network.
  Visible → wrong password.
