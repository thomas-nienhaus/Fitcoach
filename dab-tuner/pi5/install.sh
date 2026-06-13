#!/usr/bin/env bash
# install.sh - Pi 5 DAB+ Tuner installation script
# Run as root: sudo bash install.sh
set -euo pipefail

INSTALL_DIR="/opt/dab-tuner"
SERVICE_USER="dab"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log()  { echo -e "\033[1;32m[install]\033[0m $*"; }
warn() { echo -e "\033[1;33m[warn]\033[0m $*" >&2; }
die()  { echo -e "\033[1;31m[error]\033[0m $*" >&2; exit 1; }

require_root() {
    [[ $EUID -eq 0 ]] || die "This script must be run as root (sudo bash install.sh)"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
require_root

log "=== DAB+ Tuner — Pi 5 Installation ==="
echo

# 1. System packages
log "Installing system packages…"
apt-get update -qq
apt-get install -y --no-install-recommends \
    welle-io \
    ffmpeg \
    python3 \
    python3-flask \
    python3-requests \
    python3-pip \
    rtl-sdr \
    librtlsdr-dev \
    usbutils

# 2. Create service user
if ! id "${SERVICE_USER}" &>/dev/null; then
    log "Creating system user '${SERVICE_USER}'…"
    useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

# Add dab user to plugdev so it can access USB DAB sticks without root
usermod -aG plugdev "${SERVICE_USER}" || true

# 3. Create installation directory
log "Creating ${INSTALL_DIR}…"
mkdir -p "${INSTALL_DIR}"

# 4. Copy application files
log "Copying application files…"
cp "${SCRIPT_DIR}/channel_manager.py" "${INSTALL_DIR}/"
cp "${SCRIPT_DIR}/dab_decoder.py"     "${INSTALL_DIR}/"
cp "${SCRIPT_DIR}/web_ui.html"        "${INSTALL_DIR}/"

# 5. Create config.json if absent
if [[ ! -f "${INSTALL_DIR}/config.json" ]]; then
    log "Writing default config.json…"
    cat > "${INSTALL_DIR}/config.json" <<'EOF'
{
  "device": "auto",
  "gain": 40,
  "band": "BAND_III",
  "country": "NL"
}
EOF
fi

# 6. Set permissions
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}"
chmod 755 "${INSTALL_DIR}"
chmod 644 "${INSTALL_DIR}"/*.py "${INSTALL_DIR}"/*.html "${INSTALL_DIR}"/*.json

# 7. RTL-SDR udev rule (prevents kernel module grabbing the stick)
UDEV_RULE="/etc/udev/rules.d/20-rtlsdr.rules"
if [[ ! -f "${UDEV_RULE}" ]]; then
    log "Installing RTL-SDR udev rule…"
    cat > "${UDEV_RULE}" <<'EOF'
# RTL-SDR/DAB+ USB sticks
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2832", GROUP="plugdev", MODE="0664"
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2838", GROUP="plugdev", MODE="0664"
# Noxon DAB
SUBSYSTEM=="usb", ATTRS{idVendor}=="1df7", ATTRS{idProduct}=="2500", GROUP="plugdev", MODE="0664"
# Terratec
SUBSYSTEM=="usb", ATTRS{idVendor}=="0ccd", GROUP="plugdev", MODE="0664"
EOF
    udevadm control --reload-rules
    udevadm trigger
fi

# 8. Blacklist DVB kernel modules (they grab the RTL stick before welle-cli can)
BLACKLIST="/etc/modprobe.d/rtlsdr-blacklist.conf"
if [[ ! -f "${BLACKLIST}" ]]; then
    log "Blacklisting DVB kernel modules…"
    cat > "${BLACKLIST}" <<'EOF'
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
EOF
fi

# 9. Install systemd service
log "Installing systemd service…"
cp "${SCRIPT_DIR}/systemd/dab-channel-manager.service" \
   /etc/systemd/system/dab-channel-manager.service

systemctl daemon-reload
systemctl enable dab-channel-manager.service

# 10. Initial channel scan prompt
echo
log "Installation complete!"
echo
echo "  Config:  ${INSTALL_DIR}/config.json"
echo "  Logs:    journalctl -u dab-channel-manager -f"
echo "  Web UI:  http://$(hostname -I | awk '{print $1}'):5000/ui"
echo

read -r -p "Start the service and run an initial channel scan now? [Y/n] " ans
ans="${ans:-Y}"
if [[ "${ans}" =~ ^[Yy]$ ]]; then
    log "Starting dab-channel-manager…"
    systemctl start dab-channel-manager.service
    sleep 2

    log "Triggering channel scan (this takes ~30 seconds)…"
    curl -sf -X POST http://localhost:5000/scan || \
        warn "Could not reach API — check: journalctl -u dab-channel-manager"

    echo
    log "Watch scan progress: journalctl -u dab-channel-manager -f"
    log "Web UI: http://$(hostname -I | awk '{print $1}'):5000/ui"
else
    echo "Run manually: sudo systemctl start dab-channel-manager"
fi
