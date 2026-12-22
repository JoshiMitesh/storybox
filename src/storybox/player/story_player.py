#!/usr/bin/env python3
import hashlib, json, os, re, socket, subprocess, sys, tempfile, time, wave
from pathlib import Path
from threading import Event, Lock, Thread

# The TFT is optional: a display or GPIO failure must never stop audio playback.
try:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from storybox.display import TFTDisplay
except Exception as exc:
    TFTDisplay = None
    print(f"TFT module unavailable; continuing without display: {exc}", flush=True)

BASE = Path("/home/admin")
TTS_CACHE_DIR = Path("/opt/storybox/data/tts_cache")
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
PROMPT_CACHE = {}  # Up to 20 recently used spoken prompts
PROMPT_BUSY_UNTIL = 0.0
tft_display = None
display_lock = Lock()
node_audio_finished = False


def get_child_name():
    """Read the child name configured through device setup."""
    setup_file = BASE / ".local" / "share" / "storybox" / "setup.json"
    try:
        setup = json.loads(setup_file.read_text(encoding="utf-8"))
        if isinstance(setup, dict):
            return str(setup.get("child_name") or "").strip()
    except (OSError, ValueError, TypeError):
        pass
    return ""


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
        "--volume=50","--keep-open=yes","--force-window=no"])
def send(command):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(2); client.connect(MPV_SOCKET)
        client.sendall((json.dumps({"command":command})+"\n").encode())
        while not client.recv(4096).endswith(b"\n"): pass
def play(path):
    send(["loadfile",str(path),"replace"]); send(["set_property","pause",False])


def get_mpv_status():
    """Read MPV playback properties through its JSON IPC socket."""
    properties = ("time-pos", "duration", "pause", "eof-reached")
    result = {}
    pending = set(range(1, len(properties) + 1))
    deadline = time.monotonic() + 0.5
    buffer = b""

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.1)
            client.connect(MPV_SOCKET)

            for request_id, name in enumerate(properties, 1):
                request = {
                    "command": ["get_property", name],
                    "request_id": request_id,
                }
                client.sendall((json.dumps(request) + "\n").encode())

            while pending and time.monotonic() < deadline:
                try:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    buffer += chunk
                except socket.timeout:
                    continue

                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    try:
                        response = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue

                    request_id = response.get("request_id")
                    if request_id not in pending:
                        continue

                    pending.remove(request_id)
                    if response.get("error") == "success":
                        result[properties[request_id - 1]] = response.get("data")

    except Exception:
        pass

    return result


def get_persistent_prompt(message):
    """Load a saved Piper WAV or generate it once and save it permanently."""
    TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    filename = hashlib.sha256(message.encode("utf-8")).hexdigest() + ".wav"
    cache_path = TTS_CACHE_DIR / filename

    if cache_path.is_file():
        try:
            with wave.open(str(cache_path), "rb") as audio:
                duration = audio.getnframes() / audio.getframerate()
            if duration > 0:
                return str(cache_path), duration
        except Exception:
            print(f"Invalid cached prompt; regenerating: {message}", flush=True)
            try:
                cache_path.unlink()
            except FileNotFoundError:
                pass

    fd, temporary_file = tempfile.mkstemp(
        prefix=".tmp-", suffix=".wav", dir=str(TTS_CACHE_DIR)
    )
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
                temporary_file,
            ],
            input=message + "\n",
            text=True,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            timeout=120,
        )

        with wave.open(temporary_file, "rb") as audio:
            duration = audio.getnframes() / audio.getframerate()

        if duration <= 0:
            raise ValueError("Generated WAV has zero duration")

        os.replace(temporary_file, cache_path)
        return str(cache_path), duration

    except Exception:
        try:
            os.unlink(temporary_file)
        except FileNotFoundError:
            pass
        raise


def speak_text(message):
    """Play a prompt from the persistent Piper audio cache."""
    global PROMPT_BUSY_UNTIL

    if not message:
        return

    message = str(message).strip()
    if not message:
        return

    cached = PROMPT_CACHE.get(message)

    if cached and os.path.isfile(cached[0]):
        filename, duration = cached
    else:
        filename, duration = get_persistent_prompt(message)
        PROMPT_CACHE[message] = (filename, duration)

    play(filename)
    PROMPT_BUSY_UNTIL = time.monotonic() + duration + 0.25

    print(
        f"Piper prompt ready; duration={duration:.2f}s",
        flush=True,
    )

def preload_story_titles(items):
    """Load or generate all story and branching-node announcement audio."""
    TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    titles = []
    seen = set()

    def add_title(value):
        title = str(value or "").strip()
        if title and title not in seen:
            seen.add(title)
            titles.append(title)

    for item in items:
        add_title(item.get("title") or "Story")

        tree = item.get("_tree", {})
        nodes = tree.get("nodes", {})

        if isinstance(nodes, dict):
            for node in nodes.values():
                if isinstance(node, dict):
                    add_title(node.get("title"))

    print(f"Checking {len(titles)} story and node titles...", flush=True)

    for title in titles:
        try:
            filename = hashlib.sha256(
                title.encode("utf-8")
            ).hexdigest() + ".wav"
            cache_path = TTS_CACHE_DIR / filename

            was_cached = cache_path.is_file()
            audio_file, duration = get_persistent_prompt(title)
            PROMPT_CACHE[title] = (audio_file, duration)

            if was_cached:
                print(f"Loaded cached title: {title}", flush=True)
            else:
                print(f"Preloaded title: {title}", flush=True)

        except Exception as exc:
            print(f"Title preload failed: {title}: {exc}", flush=True)

    print(
        f"Title preload complete: {len(PROMPT_CACHE)} cached prompts.",
        flush=True,
    )

def announce(items):
    item = items[selected_story]
    speak_text(item.get("title", "Story"))


def play_branch_node(item, node_id):
    global selected_node_id, selected_choice_index, node_audio_finished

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
    node_audio_finished = False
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
    root_id = item["_tree"]["rootNodeId"]
    selected_node_id = root_id
    selected_choice_index = 0
    mode = "branching"
    play_branch_node(item, root_id)


def _handle_action(action):
    global selected_story, mode
    global selected_node_id, selected_choice_index
    global PROMPT_BUSY_UNTIL

    items = stories()
    if not items:
        return

    selected_story = min(selected_story, len(items) - 1)
    item = items[selected_story]

    print(f"Button: {action}", flush=True)

    rotary_actions = (
        "next",
        "previous",
        "branch_clockwise",
        "branch_anticlockwise",
    )

    if (
        time.monotonic() < PROMPT_BUSY_UNTIL
        and action not in rotary_actions
    ):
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

        if action in ("branch_clockwise", "branch_anticlockwise"):
            if not choices:
                return

            target_index = 1 if action == "branch_clockwise" else 0
            target_index = min(target_index, len(choices) - 1)

            if selected_choice_index != target_index:
                selected_choice_index = target_index
                print(
                    f"Branch choice {selected_choice_index + 1}/"
                    f"{len(choices)}",
                    flush=True,
                )
                announce_branch_choice(item)
            return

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


def _refresh_display_unlocked():
    """Render library, playback progress, or branching choices."""
    global tft_display, mode
    global selected_node_id, selected_choice_index, node_audio_finished

    if tft_display is None:
        return

    try:
        items = stories()
        if not items:
            tft_display.show_empty()
            return

        current = min(selected_story, len(items) - 1)
        item = items[current]

        if mode == "branching" and item.get("_kind") == "branching":
            tree = item.get("_tree", {})
            nodes = tree.get("nodes", {})
            node = nodes.get(selected_node_id, {})
            if not isinstance(node, dict):
                node = {}

            choices = node.get("choices", [])
            if not isinstance(choices, list):
                choices = []

            status = get_mpv_status()
            if status.get("eof-reached") is True:
                node_audio_finished = True

            if node_audio_finished:
                if choices:
                    labels = []
                    for choice in choices:
                        target = nodes.get(choice.get("targetNodeId"), {})
                        labels.append(
                            str(target.get("title") or "Continue")
                            if isinstance(target, dict) else "Continue"
                        )

                    tft_display.show_branching(
                        item.get("title", "Story"),
                        node.get("title", "Playing"),
                        labels,
                        selected_choice_index,
                    )
                else:
                    print("Final story audio finished; returning to library.", flush=True)
                    mode = "menu"
                    selected_node_id = None
                    selected_choice_index = 0
                    tft_display.show_menu(
                        [entry.get("title", "Story") for entry in items],
                        current,
                    )
            else:
                tft_display.show_playback(
                    item.get("title", "Story"),
                    elapsed=status.get("time-pos") or 0,
                    duration=status.get("duration") or 0,
                    paused=bool(status.get("pause", False)),
                )
        else:
            tft_display.show_menu(
                [entry.get("title", "Story") for entry in items],
                current,
            )

    except Exception as exc:
        print(f"TFT update failed; disabling display: {exc}", flush=True)
        try:
            tft_display.close()
        except Exception:
            pass
        tft_display = None


def refresh_display():
    """Serialize TFT access from buttons and the refresh thread."""
    with display_lock:
        _refresh_display_unlocked()


def display_refresh_loop(stop_event):
    """Keep playback progress and audio-end transitions updated."""
    while not stop_event.wait(0.5):
        refresh_display()


def handle(action):
    """Keep navigation logic unchanged and refresh the optional display."""
    try:
        _handle_action(action)
    finally:
        refresh_display()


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
                    volume = min(50, round(position * 50))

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

    global tft_display
    if TFTDisplay is not None:
        try:
            tft_display = TFTDisplay()
            print("TFT display initialized: 320x240 landscape.", flush=True)
        except Exception as exc:
            tft_display = None
            print(f"TFT initialization failed; audio remains available: {exc}", flush=True)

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
    encoder_click_count = 0
    encoder_direction = 0
    encoder_lockout_until = 0.0

    # Prepare every story title before accepting rotary input.
    preload_items = stories()
    preload_story_titles(preload_items)
    print("All story-title preload attempts finished.", flush=True)

    # Show the personalized welcome before opening the library.
    if tft_display is not None:
        try:
            with display_lock:
                tft_display.show_welcome(get_child_name())
        except Exception as exc:
            print(f"Welcome display failed: {exc}", flush=True)

    if WELCOME_PROMPT.exists():
        play(WELCOME_PROMPT)
        # Keep the welcome screen visible while its audio prompt plays.
        welcome_deadline = time.monotonic() + 20.0
        while time.monotonic() < welcome_deadline:
            if get_mpv_status().get("eof-reached") is True:
                break
            time.sleep(0.1)
    else:
        time.sleep(2.5)

    # Transition to the existing library screen.
    refresh_display()

    display_stop = Event()
    display_thread = None

    if tft_display is not None:
        display_thread = Thread(
            target=display_refresh_loop,
            args=(display_stop,),
            name="storybox-tft-refresh",
            daemon=True,
        )
        display_thread.start()

    try:
        for output in gpio.stdout:
            match = pattern.search(output)
            if not match:
                continue

            edge = match.group(1)
            line = int(match.group(2))
            now = time.monotonic()

            if line in BUTTONS:
                # Existing pushbuttons remain active-low; ignore their rising edges.
                if edge != "falling":
                    continue
                if now - last_press[line] >= DEBOUNCE_SECONDS:
                    last_press[line] = now
                    try:
                        handle(BUTTONS[line])
                    except Exception as exc:
                        print(f"Button handler failed: {exc}", flush=True)

            elif line in ENCODER_LINES:
                previous_state = encoder_state
                level = 1 if edge == "rising" else 0

                if line == ENCODER_CLK:
                    encoder_state = (encoder_state & 0b01) | (level << 1)
                else:
                    encoder_state = (encoder_state & 0b10) | level

                step = QUADRATURE.get((previous_state, encoder_state), 0)

                # Always update the physical state, but discard movement during lockout.
                if now < encoder_lockout_until:
                    encoder_steps = 0
                    encoder_click_count = 0
                    encoder_direction = 0
                    continue

                if step:
                    encoder_steps += step
                elif previous_state != encoder_state:
                    # Ignore invalid two-bit jumps caused by bounce or missed edges.
                    encoder_steps = 0

                completed_direction = 0

                if encoder_steps >= 4:
                    completed_direction = 1
                    encoder_steps = 0
                elif encoder_steps <= -4:
                    completed_direction = -1
                    encoder_steps = 0

                if completed_direction:
                    if completed_direction != encoder_direction:
                        encoder_direction = completed_direction
                        encoder_click_count = 1
                    else:
                        encoder_click_count += 1

                    print(
                        f"Rotary detent: direction={encoder_direction}, "
                        f"count={encoder_click_count}/2",
                        flush=True,
                    )

                    if encoder_click_count >= 2:
                        direction = encoder_direction
                        encoder_click_count = 0
                        encoder_direction = 0
                        encoder_steps = 0

                        if mode == "branching":
                            action = (
                                "branch_clockwise"
                                if direction > 0
                                else "branch_anticlockwise"
                            )
                        else:
                            action = "next" if direction > 0 else "previous"

                        try:
                            print(f"Rotary encoder: {action}", flush=True)
                            handle(action)
                        except Exception as exc:
                            print(f"Encoder handler failed: {exc}", flush=True)
                        finally:
                            # Wait for the spoken announcement to finish, then 1 extra second.
                            encoder_lockout_until = (
                                max(time.monotonic(), PROMPT_BUSY_UNTIL) + 1.0
                            )
    finally:
        display_stop.set()
        if display_thread is not None:
            display_thread.join(timeout=2)

        pot_stop.set()
        pot_thread.join(timeout=3)
        gpio.terminate()
        try:
            gpio.wait(timeout=3)
        except subprocess.TimeoutExpired:
            gpio.kill()
            gpio.wait()

        if tft_display is not None:
            try:
                tft_display.close()
            except Exception as exc:
                print(f"TFT shutdown warning: {exc}", flush=True)

        mpv.terminate()
        try:
            mpv.wait(timeout=3)
        except subprocess.TimeoutExpired:
            mpv.kill()
            mpv.wait()

if __name__=="__main__": main()
