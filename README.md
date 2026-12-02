# unraid_ipod_sync

Automatic, plug-and-play music sync from an Unraid server to an **iPod Classic (6th/7th Gen, stock firmware, FAT32)**.

When you plug your iPod into Unraid:
1. **Unassigned Devices (UD)** auto-mounts the iPod and triggers [`unraid/ipod_ud_script.sh`](unraid/ipod_ud_script.sh).
2. The script auto-detects the iPod's 16-character USB serial (`FirewireGuid`) for `hash58` database signing and spins up an **ephemeral Docker container** (`docker run --rm`, zero idle RAM when unplugged).
3. The sync engine mirrors your Unraid music library incrementally:
   - **FLAC / WAV / AIFF / high-res ALAC (>16-bit or >48 kHz):** Smart integer downsampling (`44.1/88.2/176.4 kHz` → `44.1 kHz`, `48/96/192 kHz` → `48 kHz`) to **16-bit ALAC** (`.m4a`), parallelized across CPU cores.
   - **MP3 / AAC / standard ALAC (≤16-bit, ≤48 kHz):** Copied directly as-is.
   - **OGG / Opus / WMA:** Transcoded to **256 kbps AAC** (`.m4a`).
   - **Album Art & Playlists:** Extracts embedded cover art (falling back to `cover.jpg` / `folder.jpg` / `front.jpg`) and imports `.m3u` / `.m3u8` playlists.
   - **Free-Space Guard:** Keeps a configurable reserve buffer (default 256 MB) so it skips remaining tracks gracefully if the iPod fills up.
4. A native `libgpod` C helper (`ipod-db-sync`) writes the signed `iTunesDB` + `ArtworkDB`.
5. The UD script flushes disk buffers, cleanly unmounts the iPod, and sends a completion summary through **Unraid's built-in notification system** (WebGUI + any configured Discord/Pushover/Telegram/Email agents).

---

## Setup on Unraid

### 1. Prerequisites
- Install the **Unassigned Devices** plugin from Unraid Community Applications.
- Ensure your iPod Classic is formatted **FAT32** (Windows-formatted).
- Configure your desired notification agents in Unraid (**Settings → Notification Settings**).

### 2. Get the Docker Image
Either **build locally on Unraid** (no registry needed):
```bash
git clone <your-repo-url> /mnt/user/appdata/unraid_ipod_sync
cd /mnt/user/appdata/unraid_ipod_sync
docker build -t unraid-ipod-sync:latest .
```
Or **pull from GHCR** (if you push this repo to GitHub, `.github/workflows/docker.yml` builds and publishes automatically):
```bash
docker pull ghcr.io/<your-github-user>/unraid_ipod_sync:latest
```

### 3. Attach the Unassigned Devices Script
1. Plug your iPod Classic into Unraid.
2. Go to **Main → Unassigned Devices** and locate your iPod's **FAT32 data partition** (typically the second partition, e.g. `sdX2`, labeled `IPOD` or similar).
3. Click the **Settings (gear icon)** next to that partition:
   - Toggle **Auto Mount** → **ON**.
   - Under **Device Script**, click **Default** (or enter a script name), paste the contents of [`unraid/ipod_ud_script.sh`](unraid/ipod_ud_script.sh), and edit the **User Configuration** block at the top:
     - `MUSIC_DIR`: your Unraid music share (e.g. `/mnt/user/media/music`)
     - `DOCKER_IMAGE`: `unraid-ipod-sync:latest` (or your GHCR image)
     - `SYNC_JOBS`: number of parallel `ffmpeg` workers (e.g. `4`)
   - Click **Save**.
4. Test it! Unmount and replug your iPod (or set `DRY_RUN="true"` first to verify everything in `/var/log/ipod_sync.log`).

---

## Troubleshooting

- **iPod shows "0 Songs" after sync:**
  iPod Classic 6th/7th Gen requires the 16-character `FirewireGuid` to sign `iTunesDB` (`hash58`). Check `/var/log/ipod_sync.log` to verify `Using FirewireGuid: ...` was detected. If your USB hub/controller hides the serial, find it once via `lsusb -v -d 05ac: | grep iSerial` (take the first 16 hex chars) and paste it into `IPOD_GUID="..."` in `ipod_ud_script.sh`.
- **View sync logs:**
  ```bash
  tail -f /var/log/ipod_sync.log
  ```

---

## Local Development & Testing

```bash
pip install -r requirements.txt pytest
pytest -v
```
