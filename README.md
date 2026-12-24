# StoryBox

**StoryBox** is an offline-first interactive audio-story player built for the **StoryBox device** running Armbian with a 32-bit ARM (armhf) userspace. It combines MPV audio playback, physical controls, spoken prompts, branching stories, and an optional 320 × 240 ILI9341 TFT interface.

The player is designed so a TFT initialization or rendering failure does not prevent audio playback.

## Highlights

- Offline audio playback using MPV and ALSA.
- 320 × 240 landscape ILI9341-compatible TFT display.
- Personalized startup welcome screen using the configured child's name.
- Story library screen with a highlighted selection.
- Playback screen with story title, play/pause state, elapsed time, duration, and progress bar.
- Branching-story screen with selectable choices.
- Native C GPIO driver for faster TFT transfers, with a Python gpiod fallback.
- Physical buttons and rotary encoder navigation.
- ADS1115-based potentiometer volume control, limited in software to **0–50%**.
- Piper text-to-speech prompts and a persistent prompt cache.
- Local device API on port 8089.
- Systemd services for the player, watcher, and local API.

## Hardware and platform

### Supported platform

- StoryBox hardware platform (Orange Pi PC Plus board).
- Armbian/Debian with ARMv7 and 32-bit armhf userspace.
- Linux GPIO character-device interface (/dev/gpiochip0).
- I²C bus 0 for the ADS1115 volume input.
- MPV with ALSA audio output.

### Display

The current display implementation targets a **320 × 240 ILI9341-compatible TFT in 8-bit parallel mode**. It uses these GPIO line offsets on gpiochip0:

| TFT signal | GPIO line offset |
|---|---:|
| RST | 13 |
| CS | 14 |
| RS / DC | 110 |
| WR | 68 |
| RD | 71 |
| D0 | 64 |
| D1 | 65 |
| D2 | 66 |
| D3 | 67 |
| D4 | 19 |
| D5 | 18 |
| D6 | 10 |
| D7 | 20 |

These are **Linux GPIO line offsets**, not physical header pin numbers. Verify the board revision and wiring before connecting the display. Do not assume that a similarly named pin on another Orange Pi model uses the same offset. Use a suitable common ground and observe the voltage requirements of the specific TFT module.

The native driver source is native/tft/tft_gpio.c. When native/tft/libstorybox_tft.so is present, the Python display module loads it. If the library is unavailable or cannot be loaded, the display module falls back to the Python gpiod implementation.

### Controls and volume input

The player uses GPIO events for the physical buttons and rotary encoder. The current button line mapping is defined in src/storybox/player/story_player.py:

| GPIO line | Action |
|---:|---|
| 6 | Play / pause |
| 1 | Next |
| 0 | Previous |
| 3 | Confirm / OK |
| 8 | Home |

The rotary encoder uses GPIO lines 2 and 21. The ADS1115 potentiometer input uses I²C bus 0, address 0x48, channel A0. The player maps the potentiometer range to 0–50% volume. Do not treat this software limit as a substitute for safe speaker/amplifier hardware design.

## Installation

> Installation instructions target a fresh supported StoryBox device (Orange Pi PC Plus hardware). Review the scripts before running them, and back up existing device data before reinstalling.

Install Git and clone the TFT development branch:

~~~bash
sudo apt-get update
sudo apt-get install -y git ca-certificates

git clone -b feature/orange-pi-tft-display https://github.com/JoshiMitesh/storybox.git
cd storybox

sudo bash scripts/setup-storybox.sh
sudo reboot
~~~

The setup script checks the supported OS and architecture, prepares the admin account when needed, and invokes the StoryBox installer to install runtime dependencies and services. It also runs repository verification.

Wi-Fi hotspot setup is **opt-in** and is not changed by the default installation. Only run this option when physically at the device and intending to configure the fallback hotspot:

~~~bash
sudo bash scripts/setup-storybox.sh --configure-wifi
~~~

After reboot, verify the device:

~~~bash
cd ~/storybox
bash scripts/verify.sh
bash scripts/verify.sh --device

sudo systemctl status storybox-player.service --no-pager
~~~

Physical wiring, speaker/amplifier connection, and local network access are hardware/setup tasks and must be checked on the device.

## How the player works

### Startup

1. The player starts MPV and waits for its IPC socket.
2. It attempts to initialize the TFT. A display failure is logged and audio playback can continue.
3. Story titles are prepared for navigation.
4. The display shows a personalized welcome using the child name in the local StoryBox setup data.
5. If the welcome audio prompt exists, it is played while the welcome screen remains visible.
6. The display transitions to the story library.

### Library and playback

- The library screen shows a scrollable list and highlights the current story.
- The playback screen shows the story title, playback state, elapsed time, total duration, and a progress bar.
- Branching nodes show the available choices in selectable cards.
- The display refreshes when the UI state changes rather than repeatedly sending an unchanged full frame. The renderer writes only the changed screen rectangle.

### Audio and volume

MPV provides audio playback through ALSA. The potentiometer is sampled through the ADS1115, filtered, and mapped to a volume value from **0 to 50 percent**. MPV's volume-max option is not used because the installed MPV version requires that setting to be at least 100; the application-level potentiometer mapping enforces the 50% operating ceiling.

## Services

| Service | Purpose |
|---|---|
| storybox-player.service | MPV audio, TFT UI, physical buttons, rotary encoder, and potentiometer |
| storybox-watcher.service | Story catalog and prompt maintenance |
| storybox-local-api.service | Local device API |
| storybox-wifi.service | Optional fallback Wi-Fi hotspot |

Useful commands:

~~~bash
sudo systemctl status storybox-player.service --no-pager
sudo systemctl restart storybox-player.service
sudo journalctl -fu storybox-player.service
sudo journalctl -u storybox-player.service -b --no-pager
~~~

Restart other services only when changing their own functionality:

~~~bash
sudo systemctl restart storybox-watcher.service
sudo systemctl restart storybox-local-api.service
~~~

## Local API

The API listens on port 8089. By default it is bound to localhost. To access it from another device on the same trusted network, edit /etc/storybox/local-api.env:

~~~ini
STORYBOX_API_HOST=0.0.0.0
STORYBOX_API_PORT=8089
~~~

Restart the API and find the device IP:

~~~bash
sudo systemctl restart storybox-local-api.service
hostname -I
~~~

Open http://<ORANGE-PI-IP>:8089/console from a device on the same trusted network. Complete the one-time registration shown by the console. Use the API documentation in docs/ for device API operations.

**Security:** Do not expose port 8089 to the public internet. Keep the API on a trusted local network.

## Data locations

| Data | Location |
|---|---|
| Installed application | /opt/storybox |
| Story library | /home/admin/.local/share/storybox/library |
| Piper prompt cache | /opt/storybox/data/tts_cache |
| API settings and authentication | /home/admin/.local/share/storybox |
| API environment | /etc/storybox/local-api.env |
| Welcome prompt | /home/admin/story-prompts/welcome.wav |

Do not delete the library, prompt cache, or API state unless you intentionally want to remove that data.

## Development

Clone the repository and install the project requirements:

~~~bash
cd ~/storybox
bash scripts/install-requirements.sh
source .venv/bin/activate
~~~

### Build the native TFT library

The native shared library is a build artifact and is ignored by Git. Build it on the target Orange Pi:

~~~bash
cd ~/storybox
gcc -O2 -Wall -Wextra -fPIC -shared \
  -o native/tft/libstorybox_tft.so \
  native/tft/tft_gpio.c
~~~

The Python driver automatically attempts to load this library. If it is absent, it uses the Python GPIO implementation instead.

The native GPIO test program can be built from its tracked source:

~~~bash
gcc -O2 -Wall -Wextra \
  -o native/tft/test_tft \
  native/tft/test_tft.c
~~~

Run hardware tests only on the intended Orange Pi with the display wired correctly. The test program accesses GPIO lines directly; do not run it while the StoryBox player is using the same TFT GPIO lines.

### Run checks

~~~bash
python3 -m py_compile \
  src/storybox/display/tft.py \
  src/storybox/player/story_player.py

PYTHONPATH=src .venv/bin/python -m pytest -q
git diff --check
~~~

### Main source locations

| Path | Description |
|---|---|
| src/storybox/player/story_player.py | Audio playback, controls, welcome flow, display integration, and volume input |
| src/storybox/display/tft.py | TFT rendering and Python GPIO fallback |
| native/tft/tft_gpio.c | Native C GPIO/TFT driver |
| native/tft/test_tft.c | Native TFT hardware test source |
| scripts/setup-storybox.sh | First-time device setup |
| systemd/ | Service unit files |
| docs/ | API documentation |

## Troubleshooting

### No audio and the player repeatedly restarts

Check the player journal and MPV:

~~~bash
sudo journalctl -u storybox-player.service -n 100 --no-pager
mpv --version
~~~

The player must be able to start MPV and create its IPC socket at /tmp/lunii-player.sock. Check the configured ALSA device and speaker/amplifier connection if MPV starts but there is no sound.

### TFT is blank or does not initialize

Check the player journal:

~~~bash
sudo journalctl -u storybox-player.service -n 100 --no-pager
ls -l /dev/gpiochip0
~~~

Confirm the ILI9341-compatible panel, 8-bit parallel wiring, GPIO line offsets, power, and common ground. If the native library is present but fails to load, the Python driver attempts its gpiod fallback.

### Potentiometer does not change volume

Check I²C is enabled and the ADS1115 is connected to bus 0 at address 0x48. Review the player journal for ADS1115/I²C errors. The software range is limited to 0–50%.

### Service status and logs

~~~bash
sudo systemctl status storybox-player.service --no-pager
sudo journalctl -u storybox-player.service -b --no-pager
~~~

## Safety and maintenance

- Do not commit passwords, tokens, Wi-Fi credentials, private keys, or device state.
- Do not delete /home/admin/.local/share/storybox while troubleshooting; it contains device and API data.
- Keep physical/local access available before changing Wi-Fi settings.
- Do not expose the local API directly to the public internet.
- Verify GPIO wiring and voltage compatibility before powering or testing the TFT.
- Back up the device's story library and API state before reinstalling or changing storage.

---

**Project:** https://github.com/JoshiMitesh/storybox  
**Active development branch:** feature/orange-pi-tft-display
