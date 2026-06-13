# DAB+ Tuner for Car Stereo

Stream DAB+ radio to your car stereo using a Raspberry Pi 5 (decoder/server) and a Raspberry Pi Zero 2W (USB gadget).

## Architecture

```
[DAB+ Antenna]
      |
[Pi 5]─────────────────────────────────────────
  welle-cli (DAB+ decode)                      |
  ffmpeg (MP3 encode @ 128kbps)                |
  Flask (HTTP API + MP3 stream on :5000)        |
      |                                         |
      | Local network (WiFi/Ethernet)           |
      |                                         |
[Pi Zero 2W]──────────────────────────────────[Car stereo USB]
  USB gadget (g_mass_storage)
  FAT32 image with playlist.m3u
  channel_syncer.py (keeps M3U updated)
```

## Hardware Requirements

- Raspberry Pi 5 with DAB+ USB stick (e.g. RTL-SDR or dedicated DAB stick)
- Raspberry Pi Zero 2W
- USB cable (data, not charge-only) from Zero 2W to car stereo
- Both Pis on the same local network (or direct Ethernet link)
- DAB+ antenna

## Pi 5 Setup

### 1. Install

```bash
git clone <this-repo> /opt/dab-tuner-src
cd /opt/dab-tuner-src/dab-tuner/pi5
sudo bash install.sh
```

### 2. Configure

Edit `/opt/dab-tuner/config.json` (created by install.sh):

```json
{
  "device": "auto",
  "gain": 40,
  "band": "BAND_III",
  "country": "NL"
}
```

Set `"device"` to your DAB stick's device string if auto-detection fails.

### 3. Initial channel scan

```bash
curl -X POST http://localhost:5000/scan
```

Watch `journalctl -u dab-channel-manager -f` for progress. Scan takes ~30 seconds.

### 4. API endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | /channels | List all discovered channels |
| GET | /favourites | Ordered favourites list |
| GET | /current | Current channel info |
| POST | /channel/{name} | Switch to named channel |
| POST | /scan | Start channel scan |
| GET | /stream | Live MP3 stream (chunked) |
| GET | /ui | Web UI for managing favourites |

### 5. Web UI

Open `http://<pi5-ip>:5000/ui` in a browser to manage favourites order.

---

## Pi Zero 2W Setup

### 1. Install

```bash
git clone <this-repo> /opt/dab-tuner-src
cd /opt/dab-tuner-src/dab-tuner/pi-zero
sudo bash install.sh
```

The installer will prompt for the Pi 5 IP address.

### 2. Reboot

```bash
sudo reboot
```

After reboot the Zero presents itself as a USB mass storage device. The car stereo will see a USB stick containing `playlist.m3u` and per-channel `.m3u` files.

### 3. Car stereo compatibility

Most modern car stereos support M3U playlists from USB. However behaviour varies:

- **Best case**: Stereo reads `playlist.m3u`, streams from `http://<pi5-ip>:5000/stream` directly.
- **Good case**: Stereo reads individual `<channel>.m3u` files, each pointing to `/channel/<name>/stream`.
- **Limited stereos**: May not follow HTTP URLs from USB. In this case use the Pi 5 web UI for channel control only.

### 4. Channel switching

- The channel_syncer updates the FAT32 image every 30 seconds with the latest channel list.
- To switch channels: use `http://<pi5-ip>:5000/ui` or `POST /channel/{name}`.
- Prev/next on the stereo navigates between files (individual channel streams).

---

## Netherlands DAB+ Channels (Band III)

Dutch DAB+ uses Band III (174–240 MHz), multiplex blocks:
- **Block 11D** (222.064 MHz) – NPO: Radio 1, Radio 2, 3FM, Radio 4, Radio 5
- **Block 7D** (194.064 MHz) – Commercials: Radio 538, Q-music, Sky Radio, 100%NL, etc.
- **Block 12B** (225.648 MHz) – Regional (varies by area)

welle-cli uses channel names like `11D`, `7D`, `12B`.

---

## Troubleshooting

### No DAB signal
```bash
# Check USB stick is detected
lsusb
# Try manual tune
welle-cli -c 11D -l  # list services on channel 11D
```

### Stream stutters
- Increase MP3 buffer: edit `BUFFER_SECONDS` in `dab_decoder.py`
- Check CPU usage on Pi 5: `htop`
- Reduce bitrate from 128k to 96k in `dab_decoder.py`

### Zero not recognised as USB
```bash
# Check gadget loaded
lsmod | grep g_mass_storage
# Check service
sudo systemctl status dab-usb-gadget
```

### M3U not updating
```bash
sudo systemctl status dab-channel-syncer
journalctl -u dab-channel-syncer -f
```

---

## File Structure

```
dab-tuner/
├── README.md
├── pi5/
│   ├── install.sh
│   ├── dab_decoder.py        # welle-cli → ffmpeg → MP3 pipe
│   ├── channel_manager.py    # Flask API + stream server
│   ├── web_ui.html           # Favourites management UI
│   └── systemd/
│       └── dab-channel-manager.service
└── pi-zero/
    ├── install.sh
    ├── usb_gadget_setup.sh   # Configfs USB mass storage setup
    ├── channel_syncer.py     # Keeps FAT32 image M3U updated
    └── systemd/
        ├── dab-usb-gadget.service
        └── dab-channel-syncer.service
```
