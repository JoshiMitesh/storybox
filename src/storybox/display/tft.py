"""ILI9341 8-bit parallel TFT driver for Orange Pi PC Plus.

The display is 320x240 landscape. Updates are event-driven: the renderer
compares each new frame with the previous one and writes only the changed
rectangle, avoiding repeated full-screen transfers.
"""

import time

from PIL import Image, ImageChops, ImageDraw, ImageFont


CHIP = "/dev/gpiochip0"

# Orange Pi PC Plus GPIO offsets, verified with the working hardware test.
RST, CS, RS, WR, RD = 13, 14, 110, 68, 71
DATA = [64, 65, 66, 67, 19, 18, 10, 20]
ALL_LINES = [RST, CS, RS, WR, RD] + DATA

WIDTH = 320
HEIGHT = 240

BACKGROUND = (9, 16, 29)
PANEL = (19, 31, 49)
PANEL_SELECTED = (25, 57, 72)
CYAN = (36, 218, 220)
WHITE = (244, 248, 252)
MUTED = (151, 170, 190)
YELLOW = (255, 204, 92)


class TFTDisplay:
    """Small event-driven renderer for the tested 8-bit ILI9341 wiring."""

    def __init__(self):
        import gpiod
        from gpiod.line import Direction, Value

        self._gpiod = gpiod
        self._Value = Value
        self._chip = None
        self._request = None
        self._last_frame = None
        self._closed = False

        settings = {
            pin: gpiod.LineSettings(
                direction=Direction.OUTPUT,
                output_value=Value.INACTIVE,
            )
            for pin in ALL_LINES
        }

        try:
            self._chip = gpiod.Chip(CHIP)
            self._request = self._chip.request_lines(
                consumer="storybox-tft",
                config=settings,
            )

            # Idle levels match the confirmed standalone test.
            self._set(CS, Value.ACTIVE)
            self._set(WR, Value.ACTIVE)
            self._set(RD, Value.ACTIVE)
            self._set(RS, Value.ACTIVE)

            self._reset()
            self._initialize()
        except Exception:
            self.close()
            raise

    def _set(self, pin, value):
        self._request.set_value(pin, value)

    def _bus_write(self, byte):
        values = {
            pin: (
                self._Value.ACTIVE if (byte >> bit) & 1
                else self._Value.INACTIVE
            )
            for bit, pin in enumerate(DATA)
        }
        # Combine the data setup and WR-low edge in one GPIO ioctl.
        # This reduces each byte from three GPIO operations to two.
        values[WR] = self._Value.INACTIVE
        self._request.set_values(values)
        self._set(WR, self._Value.ACTIVE)

    def _command(self, command, data=None):
        self._set(CS, self._Value.INACTIVE)
        self._set(RS, self._Value.INACTIVE)
        self._bus_write(command)

        if data is not None:
            self._set(RS, self._Value.ACTIVE)
            for byte in data:
                self._bus_write(byte)

        self._set(CS, self._Value.ACTIVE)

    def _reset(self):
        self._set(RST, self._Value.ACTIVE)
        time.sleep(0.1)
        self._set(RST, self._Value.INACTIVE)
        time.sleep(0.1)
        self._set(RST, self._Value.ACTIVE)
        time.sleep(0.15)

    def _initialize(self):
        # Reuse the initialization sequence that succeeded on this panel.
        self._command(0x01)
        time.sleep(0.15)
        self._command(0x28)
        self._command(0xCF, [0x00, 0xC1, 0x30])
        self._command(0xED, [0x64, 0x03, 0x12, 0x81])
        self._command(0xE8, [0x85, 0x00, 0x78])
        self._command(0xCB, [0x39, 0x2C, 0x00, 0x34, 0x02])
        self._command(0xF7, [0x20])
        self._command(0xEA, [0x00, 0x00])
        self._command(0xC0, [0x23])
        self._command(0xC1, [0x10])
        self._command(0xC5, [0x3E, 0x28])
        self._command(0xC7, [0x86])

        # MADCTL: memory access control, landscape (MV) + BGR.
        self._command(0x36, [0x28])
        self._command(0x3A, [0x55])
        self._command(0xB1, [0x00, 0x18])
        self._command(0xB6, [0x08, 0x82, 0x27])
        self._command(0xF2, [0x00])
        self._command(0x26, [0x01])
        self._command(0xE0, [
            0x0F, 0x31, 0x2B, 0x0C, 0x0E, 0x08,
            0x4E, 0xF1, 0x37, 0x07, 0x10, 0x03,
            0x0E, 0x09, 0x00,
        ])
        self._command(0xE1, [
            0x00, 0x0E, 0x14, 0x03, 0x11, 0x07,
            0x31, 0xC1, 0x48, 0x08, 0x0F, 0x0C,
            0x31, 0x36, 0x0F,
        ])
        self._command(0x11)
        time.sleep(0.12)
        self._command(0x29)
        time.sleep(0.05)

    def _set_window(self, x, y, width, height):
        x2 = x + width - 1
        y2 = y + height - 1
        self._command(0x2A, [
            (x >> 8) & 0xFF, x & 0xFF,
            (x2 >> 8) & 0xFF, x2 & 0xFF,
        ])
        self._command(0x2B, [
            (y >> 8) & 0xFF, y & 0xFF,
            (y2 >> 8) & 0xFF, y2 & 0xFF,
        ])
        self._set(CS, self._Value.INACTIVE)
        self._set(RS, self._Value.INACTIVE)
        self._bus_write(0x2C)
        self._set(RS, self._Value.ACTIVE)

    def _write_region(self, image, x, y):
        width, height = image.size
        self._set_window(x, y, width, height)

        for red, green, blue in image.convert("RGB").getdata():
            color = (
                ((red & 0xF8) << 8)
                | ((green & 0xFC) << 3)
                | (blue >> 3)
            )
            self._bus_write((color >> 8) & 0xFF)
            self._bus_write(color & 0xFF)

        self._set(CS, self._Value.ACTIVE)

    @staticmethod
    def _font(size, bold=False):
        name = (
            "DejaVuSans-Bold.ttf" if bold
            else "DejaVuSans.ttf"
        )
        path = f"/usr/share/fonts/truetype/dejavu/{name}"
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            return ImageFont.load_default()

    @staticmethod
    def _wrap(draw, text, font, max_width):
        words = str(text or "").split()
        if not words:
            return [""]

        lines = []
        current = words[0]
        for word in words[1:]:
            candidate = current + " " + word
            if draw.textbbox((0, 0), candidate, font=font)[2] <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
        return lines

    def _base_frame(self, section):
        image = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND)
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, WIDTH, 5), fill=CYAN)
        draw.text((18, 17), "STORYBOX", font=self._font(22, True), fill=WHITE)
        draw.text(
            (WIDTH - 130, 24), "OFFLINE PLAYER",
            font=self._font(10, True), fill=MUTED,
        )
        draw.line((18, 54, WIDTH - 18, 54), fill=(48, 67, 88), width=1)
        draw.text((20, 67), section.upper(), font=self._font(12, True), fill=CYAN)
        return image, draw

    def _present(self, frame):
        if self._closed:
            return

        if self._last_frame is None:
            self._write_region(frame, 0, 0)
            self._last_frame = frame.copy()
            return

        bounds = ImageChops.difference(self._last_frame, frame).getbbox()
        if bounds is None:
            return

        left, top, right, bottom = bounds
        self._write_region(frame.crop(bounds), left, top)
        self._last_frame = frame.copy()

    def show_empty(self, message="No stories found"):
        image, draw = self._base_frame("Library")
        draw.rounded_rectangle((18, 91, 302, 187), radius=12, fill=PANEL)
        draw.text((34, 119), message, font=self._font(20, True), fill=WHITE)
        draw.text(
            (34, 154), "Sync stories to get started",
            font=self._font(12), fill=MUTED,
        )
        self._present(image)

    def show_menu(self, titles, index):
        """Render a scrollable story list with a blue selected-row highlight."""
        image, draw = self._base_frame("Your library")
        draw.text(
            (20, 68), f"{len(titles)} STORIES",
            font=self._font(10, True), fill=MUTED,
        )

        row_top = 88
        row_height = 27
        visible_rows = 5
        total = len(titles)
        selected = max(0, min(int(index), total - 1)) if total else 0
        first = max(0, min(selected - visible_rows // 2, total - visible_rows))
        first = max(0, first)

        for row in range(min(visible_rows, max(0, total - first))):
            item_index = first + row
            y = row_top + row * row_height
            is_selected = item_index == selected

            if is_selected:
                draw.rounded_rectangle(
                    (17, y, 303, y + 24),
                    radius=5,
                    fill=(20, 91, 190),
                )
                text_color = WHITE
                marker_color = (190, 225, 255)
            else:
                text_color = MUTED
                marker_color = (75, 103, 133)

            draw.text(
                (25, y + 5), ">" if is_selected else " ",
                font=self._font(12, True), fill=marker_color,
            )
            title = str(titles[item_index] or "Untitled")
            max_width = 248
            font = self._font(12, is_selected)
            while title and draw.textbbox((0, 0), title, font=font)[2] > max_width:
                title = title[:-2].rstrip() + "…"
            draw.text((43, y + 5), title, font=font, fill=text_color)

        if total:
            draw.text(
                (20, 229), f"{selected + 1} / {total}  •  NEXT / PREVIOUS",
                font=self._font(9, True), fill=CYAN,
            )
        else:
            draw.text((20, 120), "No stories found", font=self._font(16, True), fill=WHITE)

        self._present(image)

    def show_branching(self, story_title, node_title, choices, selected):
        image, draw = self._base_frame("Now playing")
        story_lines = self._wrap(draw, story_title, self._font(13, True), 276)
        draw.text((20, 88), story_lines[0][:42], font=self._font(13, True), fill=MUTED)

        node_lines = self._wrap(draw, node_title, self._font(19, True), 276)
        y = 111
        for line in node_lines[:2]:
            draw.text((20, y), line, font=self._font(19, True), fill=WHITE)
            y += 25

        if choices:
            choice = choices[selected % len(choices)]
            draw.rounded_rectangle(
                (18, 166, 302, 202), radius=8, fill=PANEL_SELECTED
            )
            label = self._wrap(draw, "▶ " + choice, self._font(13, True), 250)
            draw.text((29, 176), label[0][:38], font=self._font(13, True), fill=YELLOW)
            draw.text(
                (20, 214), f"CHOICE {selected + 1}/{len(choices)}  •  OK TO SELECT",
                font=self._font(10, True), fill=MUTED,
            )
        else:
            draw.text(
                (20, 185), "END OF STORY  •  PRESS OK",
                font=self._font(12, True), fill=CYAN,
            )

        self._present(image)

    def close(self):
        if self._closed:
            return
        self._closed = True

        if self._request is not None:
            try:
                self._request.release()
            except Exception:
                pass
            self._request = None

        if self._chip is not None:
            try:
                self._chip.close()
            except Exception:
                pass
            self._chip = None
