#!/usr/bin/env bash
# install.sh - Pi Zero 2W DAB+ Tuner installation script
# Run as root: sudo bash install.sh
set -euo pipefail

INSTALL_DIR="/opt/dab-tuner"
GADGET_DIR="/opt/dab-gadget"
CONFIG_FILE="/etc/dab-tuner/config"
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

log "=== DAB+ Tuner — Pi Zero 2W Installation ==="
echo

# 1. Prompt for Pi 5 IP
read -r -p "Enter the IP address of your Pi 5: " PI5_IP
[[ -n "${PI5_IP}" ]] || die "Pi 5 IP address is required"
log "Pi 5 IP: ${PI5_IP}"

# 2. System packages
log "Installing system packages…"
apt-get update -qq
apt-get install -y --no-install-recommends \
    python3 \
    python3-requests \
    dosfstools \
    util-linux \
    curl

# 3. Enable dwc2 overlay for USB OTG / gadget mode
log "Configuring /boot/config.txt for dwc2 overlay…"

BOOT_CONFIG="/boot/config.txt"
# Raspberry Pi OS Bookworm uses /boot/firmware/config.txt
[[ -f "/boot/firmware/config.txt" ]] && BOOT_CONFIG="/boot/firmware/config.txt"

if ! grep -q "dtoverlay=dwc2" "${BOOT_CONFIG}"; then
    echo ""                      >> "${BOOT_CONFIG}"
    echo "# USB OTG / gadget mode" >> "${BOOT_CONFIG}"
    echo "dtoverlay=dwc2"        >> "${BOOT_CONFIG}"
    log "Added dtoverlay=dwc2 to ${BOOT_CONFIG}"
else
    log "dtoverlay=dwc2 already present in ${BOOT_CONFIG}"
fi

# Enable dwc2 module
MODULES_FILE="/etc/modules"
if ! grep -q "dwc2" "${MODULES_FILE}"; then
    echo "dwc2" >> "${MODULES_FILE}"
    log "Added dwc2 to ${MODULES_FILE}"
fi
if ! grep -q "libcomposite" "${MODULES_FILE}"; then
    echo "libcomposite" >> "${MODULES_FILE}"
    log "Added libcomposite to ${MODULES_FILE}"
fi

# 4. Create directories
log "Creating directories…"
mkdir -p "${INSTALL_DIR}" "${GADGET_DIR}/mnt" "$(dirname "${CONFIG_FILE}")"

# 5. Write config file (EnvironmentFile for systemd)
log "Writing config to ${CONFIG_FILE}…"
cat > "${CONFIG_FILE}" <<EOF
# DAB+ Tuner - Pi Zero 2W configuration
# This file is read by systemd services as an EnvironmentFile

PI5_IP=${PI5_IP}
PI5_PORT=5000
GADGET_IMG=${GADGET_DIR}/gadget.img
GADGET_IMG_MB=64
GADGET_MOUNT=${GADGET_DIR}/mnt
GADGET_NAME=dab_tuner
POLL_INTERVAL=30
EOF
chmod 640 "${CONFIG_FILE}"

# 6. Copy scripts
log "Copying scripts to ${INSTALL_DIR}…"
cp "${SCRIPT_DIR}/usb_gadget_setup.sh" "${INSTALL_DIR}/"
cp "${SCRIPT_DIR}/channel_syncer.py"   "${INSTALL_DIR}/"
chmod +x "${INSTALL_DIR}/usb_gadget_setup.sh"

# 7. Install systemd services
log "Installing systemd services…"

for svc in dab-usb-gadget.service dab-channel-syncer.service; do
    SRC="${SCRIPT_DIR}/systemd/${svc}"
    DST="/etc/systemd/system/${svc}"

    cp "${SRC}" "${DST}"

    # Patch in the correct PI5_IP
    sed -i "s|Environment=PI5_IP=.*|Environment=PI5_IP=${PI5_IP}|g" "${DST}"

    log "  Installed ${svc}"
done

systemctl daemon-reload
systemctl enable dab-usb-gadget.service
systemctl enable dab-channel-syncer.service

# 8. Summary
echo
log "Installation complete!"
echo
echo "  Config:     ${CONFIG_FILE}"
echo "  Gadget img: ${GADGET_DIR}/gadget.img (created on first boot)"
echo "  Pi 5 IP:    ${PI5_IP}"
echo
warn "A REBOOT IS REQUIRED for the dwc2 USB gadget overlay to take effect."
echo
read -r -p "Reboot now? [Y/n] " ans
ans="${ans:-Y}"
if [[ "${ans}" =~ ^[Yy]$ ]]; then
    log "Rebooting…"
    reboot
else
    echo "Run 'sudo reboot' when ready."
    echo "After reboot, check: sudo systemctl status dab-usb-gadget dab-channel-syncer"
fi
