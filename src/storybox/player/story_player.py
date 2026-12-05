#!/usr/bin/env python3
import json, os, re, socket, subprocess, sys, tempfile, time, wave
from pathlib import Path
from threading import Event, Thread

BASE = Path("/home/admin")
CATALOG = BASE / "story-library.json"
STORIES_DIR = BASE / "stories"
PROMPTS_DIR = BASE / "story-prompts"
LIBRARY_DIR = BASE / ".local" / "share" / "storybox" / "library"
WELCOME_PROMPT = PROMPTS_DIR / "welcome.wav"
MPV_SOCKET = "/tmp/lunii-player.sock"
DEBOUNCE_SECONDS = 0.50

# GPIO lines used by physical buttons. GPIO 9 is reserved for the potentiometer.
BUTTONS = {6:"play_pause",1:"next",0:"previous",3:"ok",8:"home"}
ENCODER_CLK = 2   # Orange Pi physical pin 22 (PA2)
ENCODER_DT = 21   # Orange Pi physical pin 26 (PA21)
ENCODER_LINES = (ENCODER_CLK, ENCODER_DT)
POT_GPIO = 9      # Orange Pi physical pin 33
POT_SAMPLES = 15
POT_MIN_MS = 0.20
POT_MAX_MS = 1.05
POT_TIMEOUT_MS = 20
POT_FILTER_ALPHA = 0.50
POT_VOLUME_DEADBAND = 4
POT_CONFIRM_BATCHES = 2

last_press = {line:0.0 for line in BUTTONS}
QUADRATURE = {
    (0b00, 0b01): 1, (0b01, 0b11): 1,
    (0b11, 0b10): 1, (0b10, 0b00): 1,
    (0b01, 0b00): -1, (0b11, 0b01): -1,
    (0b10, 0b11): -1, (0b00, 0b10): -1,
}
selected_story, mode = 0, "menu"
selected_node_id = None
selected_choice_index = 0
TTS_FILES = []
PROMPT_CACHE = {}  # Up to 20 recently used spoken prompts
PROMPT_BUSY_UNTIL = 0.0


def safe_branch_audio(story_dir, relative_path):
    """Return an audio file only if it stays inside its installed story folder."""
    if not isinstance(relative_path, str) or not relative_path:
        return None

    relative = Path(relative_path)
    if relative.is_absolute() or ".." in relative.parts:
        return None

    root = Path(story_dir).resolve()
    target = (root / relative).resolve()

    try:
        target.relative_to(root)
    except ValueError:
        return None

    return target if target.is_file() else None


def stories():
    result = []

    # Keep the existing catalog and its original order.
    try:
        catalog = json.loads(CATALOG.read_text())
        if isinstance(catalog, list):
            for item in catalog:
                if not isinstance(item, dict):
                    continue
                filename = item.get("filename")
                if isinstance(filename, str):
                    path = STORIES_DIR / filename
                    if path.is_file():
                        legacy = dict(item)
                        legacy["_kind"] = "legacy"
                        result.append(legacy)
    except Exception as exc:
        print(f"Legacy story catalog warning: {exc}", flush=True)

    # Discover installed branching stories. No image files are read or used.
    try:
        if LIBRARY_DIR.is_dir():
            for story_dir in sorted(LIBRARY_DIR.iterdir()):
                if not story_dir.is_dir() or story_dir.is_symlink():
                    continue

                tree_file = story_dir / "tree.json"
                if not tree_file.is_file() or tree_file.is_symlink():
                    continue

                try:
                    tree = json.loads(tree_file.read_text())
                    nodes = tree.get("nodes")
                    root_id = tree.get("rootNodeId")

                    if not isinstance(nodes, dict) or not nodes:
                        continue
                    if not isinstance(root_id, str) or root_id not in nodes:
                        continue

                    root_node = nodes[root_id]
                    if not isinstance(root_node, dict):
                        continue
                    if root_node.get("id") != root_id:
                        continue

                    root_audio = safe_branch_audio(
                        story_dir, root_node.get("voiceAudioUrl")
                    )
                    if root_audio is None:
                        continue

                    result.append({
                        "_kind": "branching",
                        "_directory": str(story_dir),
                        "_tree": tree,
                        "id": story_dir.name,
                        "title": tree.get("title") or story_dir.name,
                        "language": tree.get("language", "en"),
                    })
                except Exception as exc:
                    print(
                        f"Skipping invalid branching story "
                        f"{story_dir.name}: {exc}",
                        flush=True,
                    )
    except Exception as exc:
        print(f"Branching library warning: {exc}", flush=True)

    return result


def start_mpv():
    try: os.unlink(MPV_SOCKET)
    except FileNotFoundError: pass
    return subprocess.Popen(["mpv","--idle=yes","--really-quiet","--no-video","--no-audio-display",
        "--ao=alsa","--audio-device=alsa/plughw:0,0","--input-ipc-server="+MPV_SOCKET,
        "--volume=70","--keep-open=yes","--force-window=no"])
def send(command):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(2); client.connect(MPV_SOCKET)
        client.sendall((json.dumps({"command":command})+"\n").encode())
        while not client.recv(4096).endswith(b"\n"): pass
def play(path):
    send(["loadfile",str(path),"replace"]); send(["set_property","pause",False])

def speak_text(message):
    """Generate or reuse a locally cached Piper spoken prompt."""
    global PROMPT_BUSY_UNTIL

    if not message:
        return

    message = str(message).strip()
    if not message:
        return

    cached = PROMPT_CACHE.get(message)

    if cached:
        filename, duration = cached
        if os.path.isfile(filename):
            play(filename)
            PROMPT_BUSY_UNTIL = time.monotonic() + duration + 0.25
            print(
                f"Piper prompt cache hit; duration={duration:.2f}s",
                flush=True,
            )
            return
        PROMPT_CACHE.pop(message, None)

    fd, filename = tempfile.mkstemp(prefix="storybox-", suffix=".wav")
    os.close(fd)

    try:
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = (
            "/opt/piper:" + env.get("LD_LIBRARY_PATH", "")
        )

        subprocess.run(
            [
                "/opt/piper/piper",
                "--model",
                "/opt/piper/models/en_US-lessac-medium.onnx",
                "--output_file",
                filename,
            ],
            input=message + "\n",
            text=True,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            timeout=120,
        )

        with wave.open(filename, "rb") as audio:
            duration = audio.getnframes() / audio.getframerate()

        TTS_FILES.append(filename)
        PROMPT_CACHE[message] = (filename, duration)

        if len(PROMPT_CACHE) > 20:
            PROMPT_CACHE.pop(next(iter(PROMPT_CACHE)))

        play(filename)
        PROMPT_BUSY_UNTIL = time.monotonic() + duration + 0.25

        print(
            f"Piper prompt generated; duration={duration:.2f}s",
            flush=True,
        )

    except Exception:
        try:
            os.unlink(filename)
        except FileNotFoundError:
            pass
        raise






def announce(items):
    item = items[selected_story]
    if item.get("_kind") == "branching":
        speak_text(item.get("title", "Story"))
    else:
        play(PROMPTS_DIR / item["prompt"])


def play_branch_node(item, node_id):
    global selected_node_id, selected_choice_index

    tree = item["_tree"]
    node = tree["nodes"].get(node_id)
    if not isinstance(node, dict):
        raise ValueError(f"Branching story node not found: {node_id}")

    selected_node_id = node_id
    selected_choice_index = 0

    audio = safe_branch_audio(
        item["_directory"], node.get("voiceAudioUrl")
    )
    if audio is None:
        raise ValueError(f"Audio missing or unsafe for node: {node_id}")

    print(
        f"Branching story: {item.get('title')} | "
        f"node={node_id}",
        flush=True,
    )
    play(audio)


def announce_branch_choice(item):
    tree = item["_tree"]
    node = tree["nodes"][selected_node_id]
    choices = node.get("choices", [])

    if not choices:
        return

    choice = choices[selected_choice_index]
    target = tree["nodes"][choice["targetNodeId"]]
    speak_text(target.get("title") or "Choice")


def start_selected(items):
    global mode, selected_node_id, selected_choice_index

    item = items[selected_story]

    if item.get("_kind") == "branching":
        root_id = item["_tree"]["rootNodeId"]
        selected_node_id = root_id
        selected_choice_index = 0
        mode = "branching"
        play_branch_node(item, root_id)
    else:
        selected_node_id = None
        mode = "playing"
        play(STORIES_DIR / item["filename"])


def handle(action):
    global selected_story, mode
    global selected_node_id, selected_choice_index
    global PROMPT_BUSY_UNTIL

    items = stories()
    if not items:
        return

    selected_story = min(selected_story, len(items) - 1)
    item = items[selected_story]

    print(f"Button: {action}", flush=True)

    if time.monotonic() < PROMPT_BUSY_UNTIL:
        print("Prompt is still playing; input ignored.", flush=True)
        return

    if action == "home":
        mode = "menu"
        selected_node_id = None
        selected_choice_index = 0
        play(WELCOME_PROMPT)
        return

    if mode == "branching" and item.get("_kind") == "branching":
        tree = item["_tree"]
        node = tree["nodes"][selected_node_id]
        choices = node.get("choices", [])

        if action in ("next", "previous"):
            if not choices:
                return

            if action == "next":
                selected_choice_index = (
                    selected_choice_index + 1
                ) % len(choices)
            else:
                selected_choice_index = (
                    selected_choice_index - 1
                ) % len(choices)

            print(
                f"Branch choice {selected_choice_index + 1}/"
                f"{len(choices)}",
                flush=True,
            )
            announce_branch_choice(item)
            return

        if action == "ok":
            if not choices:
                print("Branching story finished; returning to menu.", flush=True)
                mode = "menu"
                selected_node_id = None
                selected_choice_index = 0
                announce(items)
                return

            target_id = choices[selected_choice_index]["targetNodeId"]
            play_branch_node(item, target_id)
            return

        if action == "play_pause":
            send(["cycle", "pause"])
            return

    if action == "next":
        selected_story = (selected_story + 1) % len(items)
        start_selected(items) if mode != "menu" else announce(items)

    elif action == "previous":
        selected_story = (selected_story - 1) % len(items)
        start_selected(items) if mode != "menu" else announce(items)

    elif action == "ok" and mode == "menu":
        start_selected(items)

    elif action == "play_pause":
        start_selected(items) if mode == "menu" else send(["cycle", "pause"])

def potentiometer_volume_loop(stop_event):
    """Read the ADS1115 potentiometer and recover automatically from I2C errors."""
    import smbus

    POT_I2C_BUS = 0
    POT_I2C_ADDRESS = 0x48
    POT_ADC_REGISTER = 0x00
    POT_CONFIG_REGISTER = 0x01

    POT_RAW_MIN = 0
    POT_RAW_MAX = 26105
    POT_SAMPLES = 7
    POT_FILTER_ALPHA = 0.35
    POT_VOLUME_DEADBAND = 4
    POT_CONFIRM_BATCHES = 2
    RETRY_SECONDS = 2

    config = 0x4283
    config_swapped = ((config & 0xFF) << 8) | (config >> 8)

    while not stop_event.is_set():
        bus = None
        try:
            # Open and configure a fresh I2C connection on every retry.
            bus = smbus.SMBus(POT_I2C_BUS)
            bus.write_word_data(
                POT_I2C_ADDRESS,
                POT_CONFIG_REGISTER,
                config_swapped
            )
            if stop_event.wait(0.05):
                break

            print(
                "ADS1115 potentiometer volume control connected "
                "on I2C bus 0, address 0x48, channel A0.",
                flush=True
            )

            # Reset the filter and confirmation state after reconnecting.
            # The first valid batch resynchronizes MPV with the physical knob.
            filtered_raw = None
            last_volume = None
            pending_direction = 0
            pending_batches = 0
            pot_batch_count = 0

            while not stop_event.is_set():
                readings = []

                for _ in range(POT_SAMPLES):
                    if stop_event.is_set():
                        break

                    raw_word = bus.read_word_data(
                        POT_I2C_ADDRESS,
                        POT_ADC_REGISTER
                    )

                    # SMBus returns the two bytes in reverse order.
                    raw = ((raw_word & 0xFF) << 8) | (raw_word >> 8)

                    # Convert signed 16-bit ADC result.
                    if raw & 0x8000:
                        raw -= 0x10000

                    if 0 <= raw <= 32767:
                        readings.append(raw)

                    if stop_event.wait(0.01):
                        break

                if stop_event.is_set():
                    break

                if len(readings) >= 5:
                    pot_batch_count += 1
                    median_raw = sorted(readings)[len(readings) // 2]

                    if filtered_raw is None:
                        filtered_raw = median_raw
                    else:
                        filtered_raw = (
                            POT_FILTER_ALPHA * median_raw
                            + (1.0 - POT_FILTER_ALPHA) * filtered_raw
                        )

                    # With the current wiring, clockwise rotation lowers
                    # the ADC voltage and increases the volume.
                    position = (
                        POT_RAW_MAX - filtered_raw
                    ) / (POT_RAW_MAX - POT_RAW_MIN)

                    position = max(0.0, min(1.0, position))
                    volume = round(position * 100)

                    if pot_batch_count % 20 == 0:
                        print(
                            f"Pot ADC diagnostic: raw={median_raw}, "
                            f"filtered={filtered_raw:.1f}, volume={volume}%",
                            flush=True
                        )

                    if last_volume is None:
                        try:
                            send(["set_property", "volume", volume])
                            last_volume = volume
                            print(
                                f"Pot volume initialized: {volume}%",
                                flush=True
                            )
                        except Exception as exc:
                            print(
                                f"Potentiometer volume update failed: {exc}",
                                flush=True
                            )
                    else:
                        difference = volume - last_volume
                        direction = (
                            1 if difference > 0
                            else -1 if difference < 0
                            else 0
                        )

                        if abs(difference) >= POT_VOLUME_DEADBAND:
                            if direction == pending_direction:
                                pending_batches += 1
                            else:
                                pending_direction = direction
                                pending_batches = 1

                            if pending_batches >= POT_CONFIRM_BATCHES:
                                try:
                                    send(["set_property", "volume", volume])
                                    last_volume = volume
                                    print(
                                        f"Pot volume: {volume}% "
                                        f"(ADC raw {median_raw})",
                                        flush=True
                                    )
                                except Exception as exc:
                                    print(
                                        f"Potentiometer volume update failed: {exc}",
                                        flush=True
                                    )

                                pending_direction = 0
                                pending_batches = 0
                        else:
                            pending_direction = 0
                            pending_batches = 0

                if stop_event.wait(0.02):
                    break

        except Exception as exc:
            if not stop_event.is_set():
                print(
                    f"ADS1115 I2C error: {exc}. "
                    f"Reconnecting in {RETRY_SECONDS} seconds...",
                    flush=True
                )
        finally:
            if bus is not None:
                try:
                    bus.close()
                except Exception as exc:
                    print(f"ADS1115 close warning: {exc}", flush=True)

        if stop_event.wait(RETRY_SECONDS):
            break

def main():
    mpv=start_mpv()
    for _ in range(50):
        if os.path.exists(MPV_SOCKET): break
        time.sleep(.1)
    else: sys.exit("MPV socket failed")

    pot_stop = Event()
    pot_thread = Thread(
        target=potentiometer_volume_loop,
        args=(pot_stop,),
        name="storybox-pot-volume",
        daemon=True
    )
    pot_thread.start()

    gpio=subprocess.Popen(["gpiomon","-c","gpiochip0","-b","pull-up","-e","both",
        "--format","%E gpiochip0 %o",
        "6","1","0","3","8",str(ENCODER_CLK),str(ENCODER_DT)],
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
    pattern=re.compile(r"(falling|rising)\s+gpiochip0\s+(\d+)")
    # HW-040 channels idle high with the requested pull-ups.
    encoder_state = 0b11
    encoder_steps = 0
    if WELCOME_PROMPT.exists(): play(WELCOME_PROMPT)
    try:
        for output in gpio.stdout:
            match=pattern.search(output)
            if not match: continue
            edge=match.group(1)
            line=int(match.group(2))
            now=time.monotonic()
            if line in BUTTONS:
                # Existing pushbuttons remain active-low; ignore their rising edges.
                if edge != "falling": continue
                if now-last_press[line]>=DEBOUNCE_SECONDS:
                    last_press[line]=now
                    try:
                        handle(BUTTONS[line])
                    except Exception as exc:
                        print(f"Button handler failed: {exc}", flush=True)
            elif line in ENCODER_LINES:
                # Decode both channels together; one complete quadrature cycle is one click.
                previous_state=encoder_state
                level=1 if edge=="rising" else 0
                if line==ENCODER_CLK:
                    encoder_state=(encoder_state & 0b01) | (level << 1)
                else:
                    encoder_state=(encoder_state & 0b10) | level
                step=QUADRATURE.get((previous_state,encoder_state),0)
                if step:
                    encoder_steps += step
                elif previous_state != encoder_state:
                    # Ignore invalid two-bit jumps caused by contact bounce or missed edges.
                    encoder_steps=0
                if encoder_steps >= 10:
                    encoder_steps=0
                    try:
                        print("Rotary encoder: next",flush=True)
                        handle("next")
                    except Exception as exc:
                        print(f"Encoder handler failed: {exc}",flush=True)
                elif encoder_steps <= -10:
                    encoder_steps=0
                    try:
                        print("Rotary encoder: previous",flush=True)
                        handle("previous")
                    except Exception as exc:
                        print(f"Encoder handler failed: {exc}",flush=True)
    finally:
        pot_stop.set()
        pot_thread.join(timeout=3)
        gpio.terminate()
        try:
            gpio.wait(timeout=3)
        except subprocess.TimeoutExpired:
            gpio.kill()
            gpio.wait()

        mpv.terminate()
        try:
            mpv.wait(timeout=3)
        except subprocess.TimeoutExpired:
            mpv.kill()
            mpv.wait()

        for filename in TTS_FILES:
            try:
                os.unlink(filename)
            except FileNotFoundError:
                pass
            except OSError as exc:
                print(f"TTS cleanup warning: {exc}", flush=True)

if __name__=="__main__": main()
