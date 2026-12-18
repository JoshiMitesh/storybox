# StoryBox

Offline audio-story player for **Orange Pi PC Plus** (Armbian, 32-bit ARM).

## Features

- Offline story playback with MPV and ALSA.
- Physical buttons and rotary-encoder navigation.
- Branching stories with spoken choice names.
- Piper text-to-speech (TTS) prompts.
- Persistent TTS cache at `/opt/storybox/data/tts_cache`; generated prompts are reused after reboot.
- Local device API on port `8089`.

## Requirements

- Orange Pi PC Plus with Armbian/Debian `armhf` (ARMv7).
- Internet connection for first installation.
- Speaker/audio output and the supported buttons, rotary encoder and ADS1115 wiring.
- A terminal on the Orange Pi.

## Install

Run on a fresh supported device:

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
git clone -b final_working_storybox https://github.com/JoshiMitesh/storybox.git
cd storybox
sudo bash scripts/setup-storybox.sh
sudo reboot
```

The installer installs system packages, Piper and its voice, configures I²C0, installs the app under `/opt/storybox`, and enables the player, watcher and local API. It preserves existing StoryBox data and API settings.

Wi-Fi hotspot setup is **optional** and is not changed by the default install. Only use `--configure-wifi` if you are physically at the device and intend to configure the fallback hotspot:

```bash
sudo bash scripts/setup-storybox.sh --configure-wifi
```

## Verify

After reboot:

```bash
cd ~/storybox
bash scripts/verify.sh
bash scripts/verify.sh --device
systemctl status storybox-player.service --no-pager
```

## Controls

- Turn the rotary encoder clockwise: next story / next branch choice.
- Turn it anticlockwise: previous story / previous branch choice.
- Two consecutive detents in the same direction trigger one navigation action.
- Opposite-direction movement resets the detent count.
- Inputs are ignored while the spoken selection announcement is playing and for one second afterwards.
- Physical buttons provide play/pause, select, home, next and previous actions.

## Services

| Service | Purpose |
|---|---|
| `storybox-player.service` | Buttons, rotary encoder and audio playback |
| `storybox-watcher.service` | Story catalog and prompt maintenance |
| `storybox-local-api.service` | Local device API |
| `storybox-wifi.service` | Optional fallback Wi-Fi hotspot |

Useful commands:

```bash
sudo systemctl status storybox-player.service --no-pager
sudo systemctl restart storybox-player.service
sudo journalctl -fu storybox-player.service
sudo journalctl -u storybox-player.service -b --no-pager
```

Restart other services only when changing their own functionality:

```bash
sudo systemctl restart storybox-watcher.service
sudo systemctl restart storybox-local-api.service
```

## Local API

The API listens on port `8089`. By default it is bound to localhost. To access it from another device on the same trusted network, edit `/etc/storybox/local-api.env`:

```ini
STORYBOX_API_HOST=0.0.0.0
STORYBOX_API_PORT=8089
```

Then run:

```bash
sudo systemctl restart storybox-local-api.service
hostname -I
```

Open `http://<ORANGE-PI-IP>:8089/console` on the same trusted network. Complete the one-time registration shown by the console. Use Postman with the API documentation in `docs/` for device API operations.

**Do not expose port 8089 to the public internet.** Keep the API on a trusted local network.

## Data locations

| Data | Location |
|---|---|
| Installed application | `/opt/storybox` |
| Story library | `/home/admin/.local/share/storybox/library` |
| Piper prompt cache | `/opt/storybox/data/tts_cache` |
| API settings and authentication | `/home/admin/.local/share/storybox` |
| API environment | `/etc/storybox/local-api.env` |

Do not delete the library, prompt cache, or API state unless you intentionally want to remove that data.

## Development

```bash
cd ~/storybox
bash scripts/install-requirements.sh
source .venv/bin/activate
PYTHONPATH=src python -m pytest -q
bash scripts/verify.sh
```

Player source: `src/storybox/player/story_player.py`  
Installer: `scripts/setup-storybox.sh`  
Systemd units: `systemd/`  
API documentation: `docs/`

## Safety

- Do not commit passwords, tokens, Wi-Fi credentials, private keys or device state.
- Do not delete `/home/admin/.local/share/storybox` to troubleshoot; it contains device and API data.
- Keep physical/local access available before changing Wi-Fi settings.
