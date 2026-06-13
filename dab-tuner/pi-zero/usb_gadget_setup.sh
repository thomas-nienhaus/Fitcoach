#!/usr/bin/env bash
# usb_gadget_setup.sh - USB mass storage gadget setup for Pi Zero 2W
#
# Sets up a FAT32 disk image and presents it to the host (car stereo)
# as a USB mass storage device using the Linux USB gadget framework (configfs).
#
# Must be run as root, after dwc2 overlay is enabled in /boot/config.txt.
# Called by dab-usb-gadget.service on boot.
#
# Environment variables (set in the systemd unit or calling script):
#   PI5_IP           - IP address of the Pi 5 (required)
#   GADGET_IMG       - path to FAT32 disk image (default: /opt/dab-gadget/gadget.img)
#   GADGET_IMG_MB    - image size in MB (default: 64)
#   GADGET_MOUNT     - mount point for the image (default: /opt/dab-gadget/mnt)
#   GADGET_NAME      - USB gadget name (default: dab_tuner)
#   PI5_PORT         - Pi 5 API port (default: 5000)

set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
PI5_IP="${PI5_IP:?PI5_IP environment variable is required}"
PI5_PORT="${PI5_PORT:-5000}"
GADGET_IMG="${GADGET_IMG:-/opt/dab-gadget/gadget.img}"
GADGET_IMG_MB="${GADGET_IMG_MB:-64}"
GADGET_MOUNT="${GADGET_MOUNT:-/opt/dab-gadget/mnt}"
GADGET_NAME="${GADGET_NAME:-dab_tuner}"

CONFIGFS="/sys/kernel/config/usb_gadget"
GADGET_DIR="${CONFIGFS}/${GADGET_NAME}"

# USB identifiers (class: mass storage)
USB_VENDOR_ID="0x1d6b"   # Linux Foundation
USB_PRODUCT_ID="0x0104"  # Multifunction Composite Gadget
USB_MANUFACTURER="DAB Tuner"
USB_PRODUCT="DAB+ Radio"
USB_SERIAL="dabtuner01"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log()  { echo "$(date '+%Y-%m-%dT%H:%M:%S') [gadget] $*"; }
die()  { echo "$(date '+%Y-%m-%dT%H:%M:%S') [error]  $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Must run as root"

# ---------------------------------------------------------------------------
# Step 1: Create FAT32 disk image if it doesn't exist
# ---------------------------------------------------------------------------
create_image() {
    local img="$1" mb="$2"
    log "Creating ${mb}MB FAT32 image at ${img}…"
    mkdir -p "$(dirname "${img}")"
    dd if=/dev/zero of="${img}" bs=1M count="${mb}" status=none
    mkdosfs -F 32 -n "DABTUNER" "${img}"
    log "Image created."
}

if [[ ! -f "${GADGET_IMG}" ]]; then
    create_image "${GADGET_IMG}" "${GADGET_IMG_MB}"
fi

# ---------------------------------------------------------------------------
# Step 2: Mount image and write playlist files
# ---------------------------------------------------------------------------
populate_image() {
    log "Populating FAT32 image with playlist files…"

    mkdir -p "${GADGET_MOUNT}"

    # Mount (use loop device)
    if ! mountpoint -q "${GADGET_MOUNT}"; then
        mount -o loop,uid=0,gid=0,umask=022 "${GADGET_IMG}" "${GADGET_MOUNT}"
    fi

    local base_url="http://${PI5_IP}:${PI5_PORT}"

    # Fetch channel list from Pi 5 (best-effort; may not be up yet)
    local channels_json=""
    if channels_json="$(curl -sf --connect-timeout 5 "${base_url}/channels" 2>/dev/null)"; then
        log "Got channel list from Pi 5."
        write_playlists_from_json "${channels_json}" "${base_url}"
    else
        log "Pi 5 not reachable yet — writing generic playlist."
        write_generic_playlist "${base_url}"
    fi

    sync
    umount "${GADGET_MOUNT}"
    log "Image populated and unmounted."
}

write_playlists_from_json() {
    local json="$1" base_url="$2"
    local m3u="${GADGET_MOUNT}/playlist.m3u"

    printf '#EXTM3U\r\n' > "${m3u}"

    # Parse JSON with python3 (always available on Raspberry Pi OS)
    python3 - "${json}" "${base_url}" "${GADGET_MOUNT}" <<'PYEOF'
import sys, json, os, re

raw      = sys.argv[1]
base_url = sys.argv[2]
mnt      = sys.argv[3]

try:
    channels = json.loads(raw)
except Exception as e:
    print(f"JSON parse error: {e}", file=sys.stderr)
    sys.exit(0)

m3u_path = os.path.join(mnt, "playlist.m3u")
with open(m3u_path, "w", newline="\r\n") as m3u:
    m3u.write("#EXTM3U\r\n")
    for idx, ch in enumerate(channels, 1):
        label    = ch.get("label", f"Channel {idx}")
        safe     = re.sub(r'[^A-Za-z0-9 ._-]', '', label)[:40].strip()
        filename = f"{idx:02d}-{safe}.m3u"
        stream   = f"{base_url}/channel/{label}/stream"
        # Individual channel M3U
        ch_m3u = os.path.join(mnt, filename)
        with open(ch_m3u, "w", newline="\r\n") as f:
            f.write(f"#EXTM3U\r\n")
            f.write(f"#EXTINF:-1,{label}\r\n")
            f.write(f"{stream}\r\n")
        # Entry in master playlist
        m3u.write(f"#EXTINF:-1,{label}\r\n")
        m3u.write(f"{stream}\r\n")

print(f"Wrote {len(channels)} channel entries.")
PYEOF
}

write_generic_playlist() {
    local base_url="$1"
    cat > "${GADGET_MOUNT}/playlist.m3u" <<EOF
#EXTM3U
#EXTINF:-1,DAB+ Live Stream
${base_url}/stream
EOF
}

populate_image

# ---------------------------------------------------------------------------
# Step 3: Load configfs and set up USB gadget
# ---------------------------------------------------------------------------
log "Loading USB gadget modules…"
modprobe libcomposite 2>/dev/null || true

if [[ ! -d "${CONFIGFS}" ]]; then
    mount -t configfs none "${CONFIGFS}"
fi

# Tear down existing gadget gracefully
teardown_gadget() {
    if [[ -d "${GADGET_DIR}" ]]; then
        log "Removing existing gadget configuration…"
        # Unbind UDC first
        if [[ -f "${GADGET_DIR}/UDC" ]]; then
            echo "" > "${GADGET_DIR}/UDC" 2>/dev/null || true
        fi
        # Remove symlinks
        find "${GADGET_DIR}/configs" -maxdepth 2 -type l -delete 2>/dev/null || true
        # Remove functions
        for f in "${GADGET_DIR}"/functions/*/; do
            rmdir "${f}" 2>/dev/null || true
        done
        # Remove configs
        for c in "${GADGET_DIR}"/configs/*/; do
            rmdir "${c}" 2>/dev/null || true
        done
        # Remove strings
        for s in "${GADGET_DIR}"/strings/*/; do
            rmdir "${s}" 2>/dev/null || true
        done
        rmdir "${GADGET_DIR}" 2>/dev/null || true
    fi
}

teardown_gadget

# Create gadget directory tree
log "Creating USB gadget: ${GADGET_NAME}…"
mkdir -p "${GADGET_DIR}"

# USB IDs
echo "${USB_VENDOR_ID}"  > "${GADGET_DIR}/idVendor"
echo "${USB_PRODUCT_ID}" > "${GADGET_DIR}/idProduct"
echo "0x0100"            > "${GADGET_DIR}/bcdDevice"
echo "0x0200"            > "${GADGET_DIR}/bcdUSB"

# Strings (English)
mkdir -p "${GADGET_DIR}/strings/0x409"
echo "${USB_SERIAL}"       > "${GADGET_DIR}/strings/0x409/serialnumber"
echo "${USB_MANUFACTURER}" > "${GADGET_DIR}/strings/0x409/manufacturer"
echo "${USB_PRODUCT}"      > "${GADGET_DIR}/strings/0x409/product"

# Mass storage function
FUNC_DIR="${GADGET_DIR}/functions/mass_storage.0"
mkdir -p "${FUNC_DIR}"
echo 0              > "${FUNC_DIR}/stall"          # no STALL for compatibility
echo 0              > "${FUNC_DIR}/lun.0/cdrom"
echo 0              > "${FUNC_DIR}/lun.0/ro"       # read-write so stereo can see updates
echo 1              > "${FUNC_DIR}/lun.0/removable"
echo "${GADGET_IMG}" > "${FUNC_DIR}/lun.0/file"

# Configuration
CONFIG_DIR="${GADGET_DIR}/configs/c.1"
mkdir -p "${CONFIG_DIR}"
echo 250 > "${CONFIG_DIR}/MaxPower"  # 250 mA

mkdir -p "${CONFIG_DIR}/strings/0x409"
echo "DAB+ Radio Config" > "${CONFIG_DIR}/strings/0x409/configuration"

# Link function into configuration
ln -s "${FUNC_DIR}" "${CONFIG_DIR}/mass_storage.0"

# ---------------------------------------------------------------------------
# Step 4: Bind to UDC (USB Device Controller)
# ---------------------------------------------------------------------------
UDC="$(ls /sys/class/udc 2>/dev/null | head -n1)"
if [[ -z "${UDC}" ]]; then
    die "No UDC found in /sys/class/udc — is dwc2 overlay enabled in /boot/config.txt?"
fi

log "Binding gadget to UDC: ${UDC}"
echo "${UDC}" > "${GADGET_DIR}/UDC"

log "USB mass storage gadget is active."
log "Car stereo should detect a USB drive containing playlist.m3u"
