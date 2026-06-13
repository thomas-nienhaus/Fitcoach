#!/usr/bin/env python3
"""
dab_decoder.py - DAB+ channel decoder for Raspberry Pi 5

Tunes to a DAB+ channel using welle-cli and pipes audio through ffmpeg,
encoding to MP3 at 128kbps. Output is written to a named pipe so that
channel_manager.py can serve it as a chunked HTTP stream.

Usage:
    python3 dab_decoder.py --channel "NPO Radio 1" --pipe /tmp/dab.pipe
    python3 dab_decoder.py --channel "NPO Radio 1" --stdout
"""

import argparse
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("dab_decoder")

# ---------------------------------------------------------------------------
# Configuration defaults (can be overridden via env vars or CLI flags)
# ---------------------------------------------------------------------------
WELLE_CLI = os.environ.get("WELLE_CLI", "welle-cli")
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
MP3_BITRATE = os.environ.get("DAB_MP3_BITRATE", "128k")
BUFFER_SECONDS = int(os.environ.get("DAB_BUFFER_SECONDS", "2"))
RESTART_DELAY = float(os.environ.get("DAB_RESTART_DELAY", "3.0"))
MAX_RESTARTS = int(os.environ.get("DAB_MAX_RESTARTS", "10"))
DEVICE = os.environ.get("DAB_DEVICE", "auto")  # 'auto' or e.g. '0'


class DabDecoder:
    """
    Manages a welle-cli | ffmpeg pipeline for a single DAB+ channel.

    Output is written to either:
      - a named pipe (--pipe <path>), or
      - stdout (--stdout).

    The pipeline is automatically restarted on failure up to MAX_RESTARTS times
    before raising an exception.
    """

    def __init__(
        self,
        channel: str,
        output_pipe: Optional[str] = None,
        use_stdout: bool = False,
        device: str = DEVICE,
        bitrate: str = MP3_BITRATE,
    ):
        if not output_pipe and not use_stdout:
            raise ValueError("Must specify either output_pipe or use_stdout=True")

        self.channel = channel
        self.output_pipe = output_pipe
        self.use_stdout = use_stdout
        self.device = device
        self.bitrate = bitrate

        self._welle: Optional[subprocess.Popen] = None
        self._ffmpeg: Optional[subprocess.Popen] = None
        self._running = False
        self._restarts = 0
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the decode pipeline (blocking until stopped or fatal error)."""
        self._running = True
        self._stop_event.clear()

        log.info("Starting DAB+ decoder for channel: %r", self.channel)

        if self.output_pipe:
            self._ensure_pipe(self.output_pipe)

        while self._running and self._restarts <= MAX_RESTARTS:
            try:
                self._run_pipeline()
            except PipelineError as exc:
                log.error("Pipeline error: %s", exc)
            except KeyboardInterrupt:
                log.info("Interrupted by user.")
                break
            finally:
                self._cleanup()

            if not self._running:
                break

            self._restarts += 1
            if self._restarts > MAX_RESTARTS:
                log.critical(
                    "Exceeded maximum restart attempts (%d). Giving up.", MAX_RESTARTS
                )
                raise RuntimeError(f"DAB decoder failed after {MAX_RESTARTS} restarts")

            delay = min(RESTART_DELAY * self._restarts, 30.0)
            log.warning(
                "Restarting pipeline in %.1fs (attempt %d/%d)…",
                delay,
                self._restarts,
                MAX_RESTARTS,
            )
            # Wait for delay or until stop is requested
            self._stop_event.wait(timeout=delay)

        log.info("DAB decoder stopped.")

    def stop(self) -> None:
        """Signal the pipeline to stop gracefully."""
        log.info("Stop requested for channel %r", self.channel)
        self._running = False
        self._stop_event.set()
        self._cleanup()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_welle_cmd(self) -> list[str]:
        cmd = [WELLE_CLI]
        if self.device != "auto":
            cmd += ["-D", self.device]
        cmd += [
            "--channel", self.channel,
            "--programme", self.channel,
            "--decode-all-programmes",  # Not used in pipe mode; see note below
            "-p",   # raw PCM / audio to stdout
        ]
        # Simpler invocation: stream a single service's audio to stdout
        # The exact flags depend on the welle-cli version installed.
        # Common invocation: welle-cli -c <ensemble_channel> -s <service_name> -p
        # We use -c for the ensemble (e.g. "11D") and -s for the service label.
        # When channel_manager.py calls us it passes the service label; we split
        # ensemble/service via the channels.json mapping.
        return cmd

    def _build_welle_cmd_for_service(
        self, ensemble: str, service: str
    ) -> list[str]:
        cmd = [WELLE_CLI]
        if self.device != "auto":
            cmd += ["-D", str(self.device)]
        cmd += [
            "-c", ensemble,      # ensemble block, e.g. "11D"
            "-s", service,       # service label, e.g. "NPO Radio 1"
            "-p",                # pipe audio to stdout
        ]
        return cmd

    def _build_ffmpeg_cmd(self, output: str) -> list[str]:
        """Build the ffmpeg transcoding command.

        Reads raw PCM from stdin (piped from welle-cli's stdout) and encodes
        to MP3. welle-cli -p outputs signed 16-bit little-endian stereo PCM at
        the service's native sample rate (commonly 48000 Hz).
        """
        cmd = [
            FFMPEG,
            "-hide_banner",
            "-loglevel", "warning",
            # Input: raw PCM from welle-cli
            "-f", "s16le",
            "-ar", "48000",
            "-ac", "2",
            "-i", "pipe:0",
            # Output: MP3
            "-acodec", "libmp3lame",
            "-ab", self.bitrate,
            "-f", "mp3",
            # Minimise latency
            "-bufsize", f"{BUFFER_SECONDS * int(self.bitrate[:-1]) * 1000 // 8}",
            "-flush_packets", "1",
            output,  # "pipe:1" for stdout, or a named pipe path
        ]
        return cmd

    def _run_pipeline(self) -> None:
        """
        Spin up welle-cli | ffmpeg and block until one exits.
        """
        # channel_manager.py should have populated channels.json with
        # ensemble/service information.  For standalone use we treat self.channel
        # as the ensemble label (e.g. "11D") for simplicity.
        ensemble = self.channel
        service = self.channel

        # Try to resolve from channels.json if present
        channels_path = Path("/opt/dab-tuner/channels.json")
        if channels_path.exists():
            import json
            try:
                channels = json.loads(channels_path.read_text())
                for ch in channels:
                    if ch.get("label") == self.channel:
                        ensemble = ch.get("ensemble", self.channel)
                        service = ch.get("label", self.channel)
                        break
            except Exception as exc:
                log.warning("Could not read channels.json: %s", exc)

        welle_cmd = self._build_welle_cmd_for_service(ensemble, service)
        output_target = "pipe:1" if self.use_stdout else self.output_pipe

        ffmpeg_cmd = self._build_ffmpeg_cmd(output_target)

        log.info("welle-cli cmd: %s", " ".join(welle_cmd))
        log.info("ffmpeg cmd:    %s", " ".join(ffmpeg_cmd))

        ffmpeg_stdin_src: int  # file descriptor to pipe between processes

        # Open the output for ffmpeg
        if self.use_stdout:
            ffmpeg_stdout = sys.stdout.buffer
        else:
            # Open named pipe in non-blocking mode so we don't hang if no reader
            # yet; we'll block on write once a reader connects.
            ffmpeg_stdout = open(self.output_pipe, "wb")  # noqa: WPS515

        try:
            with self._lock:
                self._welle = subprocess.Popen(
                    welle_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self._ffmpeg = subprocess.Popen(
                    ffmpeg_cmd,
                    stdin=self._welle.stdout,
                    stdout=ffmpeg_stdout if self.use_stdout else ffmpeg_stdout,
                    stderr=subprocess.PIPE,
                )
                # Allow welle to receive SIGPIPE when ffmpeg dies
                if self._welle.stdout:
                    self._welle.stdout.close()

            # Stream stderr from both processes to our logger
            welle_stderr_thread = threading.Thread(
                target=self._log_stderr,
                args=(self._welle, "welle-cli"),
                daemon=True,
            )
            ffmpeg_stderr_thread = threading.Thread(
                target=self._log_stderr,
                args=(self._ffmpeg, "ffmpeg"),
                daemon=True,
            )
            welle_stderr_thread.start()
            ffmpeg_stderr_thread.start()

            # Wait for either process to exit
            while True:
                welle_rc = self._welle.poll()
                ffmpeg_rc = self._ffmpeg.poll()

                if welle_rc is not None:
                    raise PipelineError(
                        f"welle-cli exited with code {welle_rc}"
                    )
                if ffmpeg_rc is not None:
                    raise PipelineError(
                        f"ffmpeg exited with code {ffmpeg_rc}"
                    )
                if self._stop_event.wait(timeout=1.0):
                    log.debug("Stop event received, terminating pipeline.")
                    break

        finally:
            if not self.use_stdout and isinstance(ffmpeg_stdout, (int, type(None))):
                pass
            elif not self.use_stdout:
                try:
                    ffmpeg_stdout.close()
                except Exception:
                    pass

    def _cleanup(self) -> None:
        """Terminate both subprocesses if still running."""
        with self._lock:
            for name, proc in [("welle-cli", self._welle), ("ffmpeg", self._ffmpeg)]:
                if proc and proc.poll() is None:
                    log.debug("Terminating %s (pid=%d)", name, proc.pid)
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        log.warning("%s did not exit, killing.", name)
                        proc.kill()
                    except Exception as exc:
                        log.warning("Error stopping %s: %s", name, exc)
            self._welle = None
            self._ffmpeg = None

    @staticmethod
    def _log_stderr(proc: subprocess.Popen, name: str) -> None:
        """Read stderr from a subprocess and write to the log."""
        if proc.stderr is None:
            return
        for line in proc.stderr:
            decoded = line.decode(errors="replace").rstrip()
            if decoded:
                log.debug("[%s] %s", name, decoded)

    @staticmethod
    def _ensure_pipe(path: str) -> None:
        """Create a named pipe if it doesn't already exist."""
        p = Path(path)
        if p.exists():
            if not p.is_fifo():
                raise RuntimeError(
                    f"{path} exists but is not a named pipe. Remove it first."
                )
            log.debug("Named pipe already exists: %s", path)
            return
        log.info("Creating named pipe: %s", path)
        os.mkfifo(path)


class PipelineError(Exception):
    """Raised when a subprocess in the decode pipeline exits unexpectedly."""


# ---------------------------------------------------------------------------
# Signal handling
# ---------------------------------------------------------------------------

_decoder: Optional[DabDecoder] = None


def _handle_signal(signum: int, _frame) -> None:  # type: ignore[type-arg]
    log.info("Received signal %d, stopping decoder.", signum)
    if _decoder:
        _decoder.stop()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    global _decoder

    parser = argparse.ArgumentParser(
        description="DAB+ decoder: welle-cli → ffmpeg → MP3 stream"
    )
    parser.add_argument(
        "--channel",
        required=True,
        help="DAB+ service label (e.g. 'NPO Radio 1') or ensemble block (e.g. '11D')",
    )
    output_group = parser.add_mutually_exclusive_group(required=True)
    output_group.add_argument(
        "--pipe",
        metavar="PATH",
        help="Named pipe to write MP3 stream to (created if absent)",
    )
    output_group.add_argument(
        "--stdout",
        action="store_true",
        help="Write MP3 stream to stdout",
    )
    parser.add_argument(
        "--device",
        default=DEVICE,
        help="DAB device string for welle-cli (default: auto)",
    )
    parser.add_argument(
        "--bitrate",
        default=MP3_BITRATE,
        help="MP3 bitrate (default: 128k)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    args = parser.parse_args()

    logging.getLogger().setLevel(args.log_level)

    _decoder = DabDecoder(
        channel=args.channel,
        output_pipe=args.pipe,
        use_stdout=args.stdout,
        device=args.device,
        bitrate=args.bitrate,
    )

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        _decoder.start()
    except RuntimeError as exc:
        log.critical("Fatal error: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
