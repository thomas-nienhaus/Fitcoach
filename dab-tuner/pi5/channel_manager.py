#!/usr/bin/env python3
"""
channel_manager.py - DAB+ channel manager and HTTP API for Raspberry Pi 5

Provides:
  - Channel scanning via welle-cli
  - Persistent channel list (channels.json) and favourites (favourites.json)
  - Flask HTTP API on port 5000
  - Live MP3 stream via /stream (chunked transfer encoding)
  - Web UI at /ui for managing favourites

Environment variables (all optional):
  DAB_DEVICE       - welle-cli device string (default: auto)
  DAB_MP3_BITRATE  - ffmpeg bitrate (default: 128k)
  DAB_PIPE         - named pipe path (default: /tmp/dab.pipe)
  DAB_HOST         - Flask bind host (default: 0.0.0.0)
  DAB_PORT         - Flask bind port (default: 5000)
  DAB_DATA_DIR     - directory for json state files (default: /opt/dab-tuner)
"""

import json
import logging
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from flask import Flask, Response, jsonify, request, render_template_string

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("channel_manager")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

WELLE_CLI    = os.environ.get("WELLE_CLI", "welle-cli")
FFMPEG       = os.environ.get("FFMPEG", "ffmpeg")
DEVICE       = os.environ.get("DAB_DEVICE", "auto")
MP3_BITRATE  = os.environ.get("DAB_MP3_BITRATE", "128k")
DAB_PIPE     = os.environ.get("DAB_PIPE", "/tmp/dab.pipe")
HOST         = os.environ.get("DAB_HOST", "0.0.0.0")
PORT         = int(os.environ.get("DAB_PORT", "5000"))
DATA_DIR     = Path(os.environ.get("DAB_DATA_DIR", "/opt/dab-tuner"))

CHANNELS_FILE    = DATA_DIR / "channels.json"
FAVOURITES_FILE  = DATA_DIR / "favourites.json"
CONFIG_FILE      = DATA_DIR / "config.json"

# DAB+ Band III ensemble channels used in the Netherlands
NL_ENSEMBLES = [
    "5A","5B","5C","5D",
    "6A","6B","6C","6D",
    "7A","7B","7C","7D",
    "8A","8B","8C","8D",
    "9A","9B","9C","9D",
    "10A","10B","10C","10D",
    "11A","11B","11C","11D",
    "12A","12B","12C","12D",
    "13A","13B","13C","13D","13E","13F",
]

SCAN_TIMEOUT_PER_CHANNEL = 15  # seconds welle-cli is allowed per ensemble

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

_lock = threading.Lock()

# Channel list: list of dicts with keys: label, ensemble, bitrate, type, etc.
_channels: list[dict] = []
_favourites: list[str] = []  # ordered list of channel labels

# Currently active decoder subprocess pair
_welle_proc: Optional[subprocess.Popen] = None
_ffmpeg_proc: Optional[subprocess.Popen] = None
_current_channel: Optional[dict] = None
_decoder_thread: Optional[threading.Thread] = None
_switch_event = threading.Event()

# Queue for distributing MP3 chunks to HTTP stream clients
_client_queues: list[queue.Queue] = []
_client_queues_lock = threading.Lock()

_scanning = False

# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------

def _load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as exc:
        log.warning("Corrupt JSON in %s: %s – using default", path, exc)
        return default


def _save_json(path: Path, data: Any) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    tmp.replace(path)
    log.debug("Saved %s", path)


def _load_state() -> None:
    global _channels, _favourites
    _channels   = _load_json(CHANNELS_FILE, [])
    _favourites = _load_json(FAVOURITES_FILE, [])
    log.info(
        "Loaded %d channels, %d favourites from disk.",
        len(_channels), len(_favourites),
    )

# ---------------------------------------------------------------------------
# Channel scanning
# ---------------------------------------------------------------------------

def _parse_welle_services(output: str, ensemble: str) -> list[dict]:
    """
    Parse welle-cli scan output for a single ensemble.

    welle-cli -c 11D --scan (or similar) outputs lines like:
      Service: NPO Radio 1 (0x...)
    We extract the service labels.
    """
    services = []
    for line in output.splitlines():
        # Match lines like "Service: NPO Radio 1 (0xE1C1)"
        m = re.search(r"Service:\s+(.+?)\s+\(0x[0-9A-Fa-f]+\)", line)
        if m:
            label = m.group(1).strip()
            services.append({
                "label":    label,
                "ensemble": ensemble,
                "type":     "DAB+",
            })
        # Alternative format: just "  NPO Radio 1"
        elif re.match(r"^\s{2,}\S", line) and "Service" not in line and line.strip():
            label = line.strip()
            if label and not label.startswith("#") and "DAB" not in label:
                services.append({
                    "label":    label,
                    "ensemble": ensemble,
                    "type":     "DAB+",
                })
    return services


def scan_channels() -> list[dict]:
    """
    Scan all Dutch Band III ensembles and return a deduplicated channel list.
    Updates the global _channels and saves channels.json.
    """
    global _channels, _scanning

    _scanning = True
    found: list[dict] = []
    seen_labels: set[str] = set()

    log.info("Starting DAB+ channel scan for Netherlands (Band III)…")

    for ensemble in NL_ENSEMBLES:
        if not _scanning:
            break

        log.info("Scanning ensemble %s…", ensemble)

        cmd = _build_welle_cmd_base() + [
            "-c", ensemble,
            "--scan",
        ]

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                timeout=SCAN_TIMEOUT_PER_CHANNEL,
                text=True,
            )
            combined = result.stdout + result.stderr
            services = _parse_welle_services(combined, ensemble)
            for svc in services:
                if svc["label"] not in seen_labels:
                    seen_labels.add(svc["label"])
                    found.append(svc)
                    log.info("  Found: %s on %s", svc["label"], ensemble)
        except subprocess.TimeoutExpired:
            log.info("  No services on %s (timeout)", ensemble)
        except FileNotFoundError:
            log.error(
                "welle-cli not found at '%s'. Install welle-io package.", WELLE_CLI
            )
            break
        except Exception as exc:
            log.warning("  Error scanning %s: %s", ensemble, exc)

    _scanning = False

    with _lock:
        _channels = found
        # Add any newly found channels to favourites
        existing_labels = set(_favourites)
        for ch in found:
            if ch["label"] not in existing_labels:
                _favourites.append(ch["label"])
        _save_json(CHANNELS_FILE, _channels)
        _save_json(FAVOURITES_FILE, _favourites)

    log.info("Scan complete. Found %d channels.", len(found))
    return found

# ---------------------------------------------------------------------------
# Decoder pipeline
# ---------------------------------------------------------------------------

def _build_welle_cmd_base() -> list[str]:
    cmd = [WELLE_CLI]
    if DEVICE != "auto":
        cmd += ["-D", DEVICE]
    return cmd


def _decoder_loop(channel: dict) -> None:
    """
    Run welle-cli | ffmpeg pipeline for *channel*, restarting on failure.
    Reads MP3 output and distributes to all connected HTTP clients.
    Stops when _switch_event is set.
    """
    global _welle_proc, _ffmpeg_proc

    ensemble = channel["ensemble"]
    label    = channel["label"]
    restarts = 0
    max_restarts = 10

    log.info("Decoder loop started for %r on ensemble %s", label, ensemble)

    while not _switch_event.is_set() and restarts <= max_restarts:
        welle_cmd = _build_welle_cmd_base() + [
            "-c", ensemble,
            "-s", label,
            "-p",   # output raw PCM to stdout
        ]
        ffmpeg_cmd = [
            FFMPEG,
            "-hide_banner",
            "-loglevel", "warning",
            "-f",   "s16le",
            "-ar",  "48000",
            "-ac",  "2",
            "-i",   "pipe:0",
            "-acodec", "libmp3lame",
            "-ab",  MP3_BITRATE,
            "-f",   "mp3",
            "-flush_packets", "1",
            "pipe:1",
        ]

        log.info("Starting: %s", " ".join(welle_cmd))

        try:
            with _lock:
                _welle_proc = subprocess.Popen(
                    welle_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                _ffmpeg_proc = subprocess.Popen(
                    ffmpeg_cmd,
                    stdin=_welle_proc.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                # Let welle-cli receive SIGPIPE if ffmpeg dies
                _welle_proc.stdout.close()

            # Log stderr from both in background threads
            threading.Thread(
                target=_log_proc_stderr, args=(_welle_proc, "welle-cli"), daemon=True
            ).start()
            threading.Thread(
                target=_log_proc_stderr, args=(_ffmpeg_proc, "ffmpeg"), daemon=True
            ).start()

            # Read MP3 output and distribute to clients
            CHUNK = 4096
            while not _switch_event.is_set():
                data = _ffmpeg_proc.stdout.read(CHUNK)
                if not data:
                    break
                _broadcast(data)

            if _switch_event.is_set():
                log.info("Switch requested, stopping decoder for %r", label)
                break

        except Exception as exc:
            log.error("Pipeline error: %s", exc)
        finally:
            _stop_procs()

        restarts += 1
        if restarts > max_restarts:
            log.critical("Max restarts reached for %r, giving up.", label)
            break

        delay = min(3.0 * restarts, 30.0)
        log.warning("Restarting in %.1fs (attempt %d/%d)…", delay, restarts, max_restarts)
        _switch_event.wait(timeout=delay)

    log.info("Decoder loop exiting for %r", label)


def _stop_procs() -> None:
    """Terminate welle-cli and ffmpeg if running."""
    with _lock:
        for name, proc in [("welle-cli", _welle_proc), ("ffmpeg", _ffmpeg_proc)]:
            if proc and proc.poll() is None:
                log.debug("Terminating %s (pid=%d)", name, proc.pid)
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                except Exception as exc:
                    log.warning("Error stopping %s: %s", name, exc)


def _log_proc_stderr(proc: subprocess.Popen, name: str) -> None:
    if proc.stderr is None:
        return
    for line in proc.stderr:
        decoded = line.decode(errors="replace").rstrip()
        if decoded:
            log.debug("[%s] %s", name, decoded)


def _broadcast(data: bytes) -> None:
    """Send MP3 chunk to all registered client queues."""
    with _client_queues_lock:
        dead = []
        for q in _client_queues:
            try:
                q.put_nowait(data)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _client_queues.remove(q)


def switch_channel(channel: dict) -> None:
    """Switch the active decoder to *channel* (may be called from any thread)."""
    global _current_channel, _decoder_thread

    log.info("Switching to channel %r", channel["label"])

    # Signal current decoder to stop
    _switch_event.set()
    _stop_procs()

    if _decoder_thread and _decoder_thread.is_alive():
        _decoder_thread.join(timeout=8)

    with _lock:
        _current_channel = channel

    # Start new decoder
    _switch_event.clear()
    _decoder_thread = threading.Thread(
        target=_decoder_loop,
        args=(channel,),
        daemon=True,
        name=f"decoder-{channel['label']}",
    )
    _decoder_thread.start()

# ---------------------------------------------------------------------------
# Flask application
# ---------------------------------------------------------------------------

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False


def _ordered_channels() -> list[dict]:
    """Return channels ordered by favourites list, then alphabetically."""
    with _lock:
        channels_by_label = {ch["label"]: ch for ch in _channels}
        ordered = []
        for label in _favourites:
            if label in channels_by_label:
                ordered.append(channels_by_label[label])
        # Append any channels not in favourites list
        fav_set = set(_favourites)
        for ch in _channels:
            if ch["label"] not in fav_set:
                ordered.append(ch)
        return ordered


@app.route("/channels")
def api_channels():
    """GET /channels — return all discovered channels (favourites-ordered)."""
    return jsonify(_ordered_channels())


@app.route("/favourites")
def api_favourites():
    """GET /favourites — return ordered favourites list."""
    with _lock:
        favs = list(_favourites)
    return jsonify(favs)


@app.route("/favourites", methods=["POST"])
def api_save_favourites():
    """POST /favourites — save new favourites order (JSON array of labels)."""
    global _favourites
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, list):
        return jsonify({"error": "Expected JSON array of channel labels"}), 400
    with _lock:
        _favourites = [str(label) for label in data]
        _save_json(FAVOURITES_FILE, _favourites)
    return jsonify({"status": "ok", "count": len(_favourites)})


@app.route("/current")
def api_current():
    """GET /current — return current channel info."""
    with _lock:
        ch = _current_channel
    if ch is None:
        return jsonify({"channel": None, "playing": False})
    return jsonify({"channel": ch, "playing": True})


@app.route("/channel/<path:name>", methods=["POST"])
def api_switch_channel(name: str):
    """POST /channel/<name> — switch to a named channel."""
    with _lock:
        channels = list(_channels)

    match = next((c for c in channels if c["label"] == name), None)
    if match is None:
        # Try case-insensitive
        name_lower = name.lower()
        match = next(
            (c for c in channels if c["label"].lower() == name_lower), None
        )
    if match is None:
        return jsonify({"error": f"Channel '{name}' not found"}), 404

    threading.Thread(target=switch_channel, args=(match,), daemon=True).start()
    return jsonify({"status": "switching", "channel": match["label"]})


@app.route("/scan", methods=["POST"])
def api_scan():
    """POST /scan — start a background channel scan."""
    global _scanning
    if _scanning:
        return jsonify({"status": "already_scanning"}), 409
    threading.Thread(target=scan_channels, daemon=True, name="scanner").start()
    return jsonify({"status": "scan_started"})


@app.route("/scan/status")
def api_scan_status():
    """GET /scan/status — check if scan is running."""
    with _lock:
        channels = list(_channels)
    return jsonify({"scanning": _scanning, "channels_found": len(channels)})


@app.route("/stream")
def api_stream():
    """
    GET /stream — live MP3 stream of the current channel (chunked transfer).

    Compatible with HTTP audio streaming players and car stereos that support
    HTTP streams from M3U playlists.
    """
    client_q: queue.Queue = queue.Queue(maxsize=64)

    with _client_queues_lock:
        _client_queues.append(client_q)

    log.info("New stream client: %s", request.remote_addr)

    def generate() -> Iterator[bytes]:
        try:
            while True:
                try:
                    chunk = client_q.get(timeout=10)
                    yield chunk
                except queue.Empty:
                    # Keep-alive: yield empty bytes so connection stays open
                    continue
        except GeneratorExit:
            pass
        finally:
            with _client_queues_lock:
                try:
                    _client_queues.remove(client_q)
                except ValueError:
                    pass
            log.info("Stream client disconnected: %s", request.remote_addr)

    return Response(
        generate(),
        mimetype="audio/mpeg",
        headers={
            "Cache-Control":       "no-cache",
            "X-Accel-Buffering":   "no",
            "Transfer-Encoding":   "chunked",
            "Content-Disposition": "inline",
            "icy-name":            (_current_channel or {}).get("label", "DAB+ Radio"),
            "icy-br":              MP3_BITRATE.rstrip("k"),
        },
        direct_passthrough=True,
    )


@app.route("/channel/<path:name>/stream")
def api_channel_stream(name: str):
    """
    GET /channel/<name>/stream — switch to named channel then stream.

    Useful for M3U entries that each point to a specific channel URL.
    """
    with _lock:
        channels = list(_channels)

    match = next((c for c in channels if c["label"] == name), None)
    if match is None:
        return jsonify({"error": f"Channel '{name}' not found"}), 404

    # Switch (non-blocking) then serve the stream
    with _lock:
        current = _current_channel
    if current is None or current["label"] != match["label"]:
        threading.Thread(target=switch_channel, args=(match,), daemon=True).start()
        # Small grace period for the decoder to start
        time.sleep(1.5)

    return api_stream()


@app.route("/playlist.m3u")
def api_playlist():
    """GET /playlist.m3u — generate M3U playlist for all channels."""
    lines = ["#EXTM3U"]
    host = request.host.split(":")[0]
    for ch in _ordered_channels():
        label = ch["label"]
        safe  = label.replace("/", "-")
        lines.append(f'#EXTINF:-1,{label}')
        lines.append(f'http://{host}:{PORT}/channel/{safe}/stream')
    content = "\r\n".join(lines) + "\r\n"
    return Response(content, mimetype="audio/mpegurl")


@app.route("/ui")
def api_ui():
    """GET /ui — HTML page for managing favourites order."""
    with open(Path(__file__).parent / "web_ui.html", encoding="utf-8") as f:
        template = f.read()
    return render_template_string(template)


# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------

def _handle_signal(signum: int, _frame) -> None:  # type: ignore[type-arg]
    log.info("Received signal %d, shutting down.", signum)
    _switch_event.set()
    _stop_procs()
    sys.exit(0)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="DAB+ Channel Manager")
    parser.add_argument("--host",      default=HOST)
    parser.add_argument("--port",      type=int, default=PORT)
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--scan",      action="store_true",
                        help="Run initial channel scan on startup")
    parser.add_argument("--channel",   default=None,
                        help="Start playing this channel on startup")
    args = parser.parse_args()

    logging.getLogger().setLevel(args.log_level)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _load_state()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT,  _handle_signal)

    if args.scan:
        threading.Thread(target=scan_channels, daemon=True, name="initial-scan").start()

    if args.channel:
        with _lock:
            channels = list(_channels)
        match = next((c for c in channels if c["label"] == args.channel), None)
        if match:
            threading.Thread(target=switch_channel, args=(match,), daemon=True).start()
        else:
            log.warning("Channel %r not found in channel list (scan first?)", args.channel)
    elif _favourites and _channels:
        # Auto-play first favourite
        fav_label = _favourites[0]
        with _lock:
            channels = list(_channels)
        match = next((c for c in channels if c["label"] == fav_label), None)
        if match:
            log.info("Auto-playing first favourite: %r", fav_label)
            threading.Thread(target=switch_channel, args=(match,), daemon=True).start()

    log.info("Starting Flask API on %s:%d", args.host, args.port)
    # Use threaded=True so /stream and API calls don't block each other
    app.run(host=args.host, port=args.port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
