#!/usr/bin/env bash
# setup.sh: check/install everything deploy-tasmota.sh needs. Safe to re-run.
#   - python3 (>= 3.9) with the venv module   (installs via pacman/apt/dnf/zypper if missing, asks first)
#   - local .venv with esptool + pyserial      (from requirements.txt)
#   - serial port access (dialout/uucp group)  (offers to add you; needs a re-login)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$HERE/.venv"
ok()   { printf '  \e[32mOK\e[0m   %s\n' "$*"; }
warn() { printf '  \e[33mWARN\e[0m %s\n' "$*"; }
fail() { printf '  \e[31mFAIL\e[0m %s\n' "$*"; exit 1; }
ask()  { local r; read -r -p "  $* [y/N] " r; [[ "$r" =~ ^[Yy]$ ]]; }

pkg_install() {  # pkg_install <pacman pkgs> <apt pkgs> <dnf pkgs> <zypper pkgs>
    local cmd
    if   command -v pacman  >/dev/null; then cmd="sudo pacman -S --needed --noconfirm $1"
    elif command -v apt-get >/dev/null; then cmd="sudo apt-get install -y $2"
    elif command -v dnf     >/dev/null; then cmd="sudo dnf install -y $3"
    elif command -v zypper  >/dev/null; then cmd="sudo zypper install -y $4"
    else fail "unknown package manager; please install: $2"; fi
    if ask "Run: $cmd ?"; then $cmd; else fail "missing dependency; install it and re-run setup.sh"; fi
}

echo "[setup] checking python"
if ! command -v python3 >/dev/null; then
    pkg_install python python3 python3 python3
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' \
    || fail "python3 >= 3.9 required (found $(python3 -V 2>&1))"
ok "$(python3 -V)"
if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
    pkg_install python python3-venv python3 python3-venv   # Arch ships venv with python
fi
ok "python venv module"

echo "[setup] python environment ($VENV)"
if [[ ! -x "$VENV/bin/python" ]]; then
    python3 -m venv "$VENV"
fi
"$VENV/bin/python" -m pip install -q --disable-pip-version-check --upgrade -r "$HERE/requirements.txt"
"$VENV/bin/python" - <<'EOF'
import esptool, serial
print(f"  \033[32mOK\033[0m   esptool {esptool.__version__}, pyserial {serial.__version__}")
EOF

echo "[setup] serial port access"
grp=""
for g in uucp dialout; do getent group "$g" >/dev/null && { grp=$g; break; }; done
for p in /dev/ttyUSB* /dev/ttyACM*; do [[ -e $p ]] && grp="$(stat -c %G "$p")" && break; done
if [[ -z "$grp" ]]; then
    warn "could not determine the serial device group"
elif id -nG "$USER" | tr ' ' '\n' | grep -qx "$grp"; then
    ok "user $USER is in group '$grp'"
else
    warn "user $USER is not in group '$grp' (needed to open /dev/ttyUSB*)"
    if ask "Run: sudo usermod -aG $grp $USER ?"; then
        sudo usermod -aG "$grp" "$USER"
        warn "added; log out and back in (or run: newgrp $grp) for it to take effect"
    fi
fi
ports=$(ls /dev/serial/by-id/ 2>/dev/null || true)
if [[ -n "$ports" ]]; then ok "serial adapters: $(echo $ports)"; else warn "no USB-serial adapter plugged in right now"; fi

echo "[setup] optional tools"
command -v curl >/dev/null && ok "curl (handy for manual /cm commands)" || warn "curl not found (optional)"

echo "[setup] done. Try: ./deploy-tasmota.sh --list-devices"
