#!/usr/bin/env python3
"""
channel_syncer.py - Keeps the FAT32 USB gadget image in sync with Pi 5 channels

Polls the Pi 5's /channels endpoint every POLL_INTERVAL seconds and rewrites
the playlist.m3u (and per-channel .m3u files) inside the FAT32 image.

The image is mounted in a loop, updated, synced, and unmounted. If the image
is busy (e.g. car stereo is actively reading), the update is retried with
exponential backoff rather than failing.

Environment variables:
  PI5_IP          - Pi 5 IP address (required)
  PI5_PORT        - Pi 5 API port (default: 5000)
  GADGET_IMG      - path to FAT32 image (default: /opt/dab-gadget/gadget.img)
  GADGET_MOUNT    - mount point (default: /opt/dab-gadget/mnt)
  POLL_INTERVAL   - seconds between sync attempts (default: 30)
  MOUNT_RETRIES   - retries if image is busy (default: 5)
  MOUNT_RETRY_DELAY - seconds between mount retries (default: 10)
"""

import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

PI5_IP             = os.environ.get("PI5_IP", "")
PI5_PORT           = int(os.environ.get("PI5_PORT", "5000"))
GADGET_IMG         = Path(os.environ.get("GADGET_IMG", "/opt/dab-gadget/gadget.img"))
GADGET_MOUNT       = Path(os.environ.get("GADGET_MOUNT", "/opt/dab-gadget/mnt"))
POLL_INTERVAL      = int(os.environ.get("POLL_INTERVAL", "30"))
MOUNT_RETRIES      = int(os.environ.get("MOUNT_RETRIES", "5"))
MOUNT_RETRY_DELAY  = int(os.environ.get("MOUNT_RETRY_DELAY", "10"))

REQUEST_TIMEOUT    = 8   # seconds for HTTP requests to Pi 5

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("channel_syncer")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _base_url() -> str:
    return f"http://{PI5_IP}:{PI5_PORT}"


def fetch_channels() -> Optional[list[dict]]:
    """Fetch channel list from Pi 5. Returns None on failure."""
    try:
        resp = requests.get(f"{_base_url()}/channels", timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            return data
        log.warning("Unexpected channel list format from Pi 5: %r", type(data))
        return None
    except requests.RequestException as exc:
        log.warning("Failed to fetch channels from Pi 5: %s", exc)
        return None


def _safe_filename(label: str) -> str:
    """Convert channel label to a FAT32-safe filename (max 31 chars + ext)."""
    safe = re.sub(r'[^A-Za-z0-9 ._-]', '', label)
    safe = safe.strip()[:31]
    return safe


def is_mounted(path: Path) -> bool:
    """Return True if *path* is currently a mount point."""
    try:
        result = subprocess.run(
            ["mountpoint", "-q", str(path)],
            check=False,
        )
        return result.returncode == 0
    except FileNotFoundError:
        # mountpoint not available; fall back to /proc/mounts check
        mounts = Path("/proc/mounts").read_text()
        return str(path) in mounts


def mount_image() -> bool:
    """
    Mount GADGET_IMG at GADGET_MOUNT.
    Returns True on success, False if busy/failed after retries.
    """
    if is_mounted(GADGET_MOUNT):
        log.debug("Image already mounted at %s", GADGET_MOUNT)
        return True

    GADGET_MOUNT.mkdir(parents=True, exist_ok=True)

    for attempt in range(1, MOUNT_RETRIES + 1):
        try:
            subprocess.run(
                ["mount", "-o", "loop,uid=0,gid=0,umask=022",
                 str(GADGET_IMG), str(GADGET_MOUNT)],
                check=True,
                capture_output=True,
                text=True,
            )
            log.debug("Mounted %s at %s", GADGET_IMG, GADGET_MOUNT)
            return True
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.strip()
            log.warning(
                "Mount attempt %d/%d failed: %s",
                attempt, MOUNT_RETRIES, stderr,
            )
            if attempt < MOUNT_RETRIES:
                log.info("Retrying in %ds…", MOUNT_RETRY_DELAY)
                time.sleep(MOUNT_RETRY_DELAY)

    log.error(
        "Could not mount image after %d attempts. Skipping this sync cycle.",
        MOUNT_RETRIES,
    )
    return False


def unmount_image() -> None:
    """Unmount GADGET_MOUNT (best-effort; log warnings on failure)."""
    if not is_mounted(GADGET_MOUNT):
        return
    try:
        # sync before unmounting to flush writes
        subprocess.run(["sync"], check=True, capture_output=True)
        subprocess.run(
            ["umount", str(GADGET_MOUNT)],
            check=True,
            capture_output=True,
            text=True,
        )
        log.debug("Unmounted %s", GADGET_MOUNT)
    except subprocess.CalledProcessError as exc:
        log.warning("umount failed: %s", exc.stderr.strip())


def write_playlists(channels: list[dict]) -> None:
    """
    Write master playlist.m3u and per-channel .m3u files to the mounted image.
    Also removes stale per-channel files that no longer correspond to any channel.
    """
    base_url   = _base_url()
    master_m3u = GADGET_MOUNT / "playlist.m3u"

    # Determine which filenames we will write
    new_files: set[str] = {"playlist.m3u"}

    lines = ["#EXTM3U\r\n"]

    for idx, ch in enumerate(channels, 1):
        label    = ch.get("label", f"Channel {idx}")
        safe     = _safe_filename(label)
        filename = f"{idx:02d}-{safe}.m3u"
        stream   = f"{base_url}/channel/{label}/stream"

        new_files.add(filename)

        # Per-channel M3U
        ch_path = GADGET_MOUNT / filename
        try:
            ch_path.write_text(
                f"#EXTM3U\r\n#EXTINF:-1,{label}\r\n{stream}\r\n",
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("Could not write %s: %s", filename, exc)

        # Entry in master playlist
        lines.append(f"#EXTINF:-1,{label}\r\n")
        lines.append(f"{stream}\r\n")

    try:
        master_m3u.write_text("".join(lines), encoding="utf-8")
    except OSError as exc:
        log.error("Could not write playlist.m3u: %s", exc)
        return

    # Remove stale per-channel M3U files
    for existing in GADGET_MOUNT.glob("*.m3u"):
        if existing.name not in new_files:
            log.info("Removing stale file: %s", existing.name)
            try:
                existing.unlink()
            except OSError as exc:
                log.warning("Could not remove %s: %s", existing.name, exc)

    log.info(
        "Updated playlist with %d channels at %s",
        len(channels),
        master_m3u,
    )


def sync_once() -> bool:
    """
    Perform a single sync cycle: fetch channels → mount → write → unmount.
    Returns True if successful.
    """
    log.info("Syncing channel list from Pi 5 (%s)…", _base_url())

    channels = fetch_channels()
    if channels is None:
        return False

    log.info("Fetched %d channels.", len(channels))

    if not mount_image():
        return False

    try:
        write_playlists(channels)
    except Exception as exc:
        log.error("Error writing playlists: %s", exc)
        return False
    finally:
        unmount_image()

    return True


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main() -> None:
    if not PI5_IP:
        log.critical(
            "PI5_IP environment variable is not set. "
            "Set it to your Pi 5's IP address."
        )
        sys.exit(1)

    if not GADGET_IMG.exists():
        log.critical(
            "Gadget image not found: %s — run usb_gadget_setup.sh first.",
            GADGET_IMG,
        )
        sys.exit(1)

    log.info(
        "channel_syncer starting. Pi 5: %s, image: %s, interval: %ds",
        _base_url(), GADGET_IMG, POLL_INTERVAL,
    )

    # Run immediately on start, then on interval
    first = True
    while True:
        if not first:
            log.debug("Waiting %ds before next sync…", POLL_INTERVAL)
            time.sleep(POLL_INTERVAL)
        first = False

        try:
            ok = sync_once()
            if not ok:
                log.warning("Sync cycle failed — will retry next interval.")
        except KeyboardInterrupt:
            log.info("Interrupted by user, shutting down.")
            break
        except Exception as exc:
            log.error("Unexpected error in sync loop: %s", exc, exc_info=True)


if __name__ == "__main__":
    main()
