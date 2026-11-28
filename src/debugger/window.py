"""The debugger window: a second pygame window, redrawn once per emulated frame
(every other frame while the game runs).

Three tabs: CPU (code, registers, stack, I/O), Memory (hex view, write
breakpoints) and Video (tiles, background map, sprites). Only the visible tab
is drawn.

It shares pygame's event queue with the game window, so the game keys and
D/F5-F8 work whichever window has focus. Uses pygame's SDL2 window API
(pygame._sdl2.video), available since pygame 2.0.
"""
import textwrap

import pygame
from pygame._sdl2.video import Window, Renderer, Texture

from src.version import __version__
from src.debugger.disasm import disassemble, peek
from src.debugger.io_decode import decode_io
from src.debugger import video
from src.debugger.timeline import MODE_NAMES, describe_access

CODE_LINES = 18          # lines in the code panel
CODE_BEFORE = 5          # of which before the current instruction
STACK_WORDS = 8
HEX_ROWS = 43            # rows of 16 bytes in the memory tab
SIZE = (1000, 860)
LEFT_W = 500             # width of the left column in the CPU tab
VIDEO_EVERY = 3          # while running, rebuild tile/map images every 3rd redraw

BG, PANEL, EDGE = (28, 28, 34), (38, 38, 46), (64, 64, 78)
TEXT, DIM, HEAD = (222, 222, 228), (140, 140, 160), (150, 170, 230)
CURRENT, BREAK, CHANGED = (58, 68, 112), (235, 95, 95), (240, 200, 90)
BUTTON, ACTIVE, INPUT = (58, 58, 74), (82, 92, 150), (20, 20, 26)
GREYS = [(255, 255, 255), (170, 170, 170), (85, 85, 85), (0, 0, 0)]
# Timeline colours: index by PPU mode (0 HBlank, 1 VBlank, 2 OAM search, 3 drawing)
TL_MODE = {0: 3, 1: 4, 2: 1, 3: 2, -1: 10}
_TL_BASE = [(40, 40, 48), (70, 120, 210), (235, 150, 60), (70, 110, 90), (90, 70, 130)]
TL_PALETTE = (_TL_BASE + [tuple(c * 55 // 100 for c in rgb) for rgb in _TL_BASE[1:]]
              + [(250, 225, 80), (12, 12, 14), (230, 110, 200)])
HEX_KEYS = {getattr(pygame, f"K_{c}"): c for c in "0123456789abcdef"}
TAB_KEYS = {pygame.K_F1: "cpu", pygame.K_F2: "memory", pygame.K_F3: "video", pygame.K_F4: "timeline"}
LIVE_EVERY = 20         # Live mode captures one frame in this many (about 3 a second)
REGIONS = [("ROM bank 0", 0x0000), ("ROM bank n", 0x4000), ("VRAM", 0x8000), ("Cart RAM", 0xA000),
           ("WRAM", 0xC000), ("OAM", 0xFE00), ("I/O", 0xFF00), ("HRAM", 0xFF80)]

# The pygame object for the game window. Window.from_display_module() stores a
# pointer to the object it returns inside the SDL window, and every later event
# from that window reads it. If the object were freed, those reads would hit
# freed memory and crash the process (segmentation fault), so it is created
# once and kept for the life of the process.
_game_window = None


def game_window():
    global _game_window
    if _game_window is None:
        _game_window = Window.from_display_module()
    return _game_window


class DebuggerWindow:
    def __init__(self, cpu, recorder, display=None):
        self.cpu, self.rec, self.display = cpu, recorder, display
        self.commands = []                    # button clicks, read by the emulator
        self.tab = "cpu"
        self.window = Window(f"SnekBoy v{__version__} debugger", size=SIZE)
        try:                                  # beside the game window
            game = game_window()
            self.window.position = (game.position[0] + game.size[0] + 12, game.position[1])
        except Exception:
            pass
        self.renderer = Renderer(self.window)
        self.surface = pygame.Surface(SIZE)
        self.font = pygame.font.SysFont("dejavusansmono,liberationmono,menlo,consolas,monospace", 13)
        self.line_h = self.font.get_linesize() + 1
        self.char_w = self.font.size("M")[0]
        self._cache = {}                      # rendered text, reused between frames
        self._clicks = []                     # (rect, action) for this frame's clickable areas
        self.input = None                     # [target, text] while typing an address
        self._input_rects = {}                # target -> rect of its input box
        self.mouse = (-1, -1)
        self.click_pos = (-1, -1)             # where the last click was, for actions that need it
        # Memory tab
        self.mem_addr = 0xC000
        self._snap, self._snap_at, self._changed = {}, None, set()
        # Video tab
        self.map_choice = "auto"              # "auto" (LCDC), 0x9800 or 0x9C00
        self.tiles = video.TileCache()
        self._video, self._video_age = None, 0
        # Timeline tab
        self.timeline = None                  # the last capture (a Timeline)
        self.live = False                     # capture regularly while running
        self.list_kind = "events"             # what the list under the diagram shows
        self.list_top = 0                     # first row shown in that list
        self._tl_image, self._tl_for = None, None

    # --- events ---------------------------------------------------------------
    def owns(self, event) -> bool:
        return getattr(event, "window", None) is self.window

    def handle_event(self, event) -> bool:
        """Handle an event meant for this window. Returns True if it was used
        here; the game window handles everything else (game keys, D, F5-F8)."""
        t = event.type
        if t == pygame.KEYDOWN and event.key in TAB_KEYS:
            self.tab = TAB_KEYS[event.key]
            return True
        if not self.owns(event):
            return False
        if t == pygame.WINDOWCLOSE or (t == pygame.KEYDOWN and event.key == pygame.K_ESCAPE
                                        and self.input is None):
            self.commands.append("debug")     # close button or ESC closes the debugger
            return True
        if t == pygame.MOUSEMOTION:
            self.mouse = event.pos
            return True
        if t == pygame.MOUSEWHEEL:            # (the old-style wheel buttons 4/5 carry no window)
            self._scroll(-3 * event.y)
            return True
        if t == pygame.MOUSEBUTTONDOWN:
            if event.button == 1:
                self.input = None
                self.click_pos = event.pos
                for rect, action in self._clicks:
                    if rect.collidepoint(event.pos):
                        action()
                        break
            return True
        if t == pygame.KEYDOWN and self.input is not None:
            target, text = self.input
            if event.key in HEX_KEYS and len(text) < 4:
                self.input[1] = text + HEX_KEYS[event.key]
            elif event.key == pygame.K_BACKSPACE:
                self.input[1] = text[:-1]
            elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self._submit()
            elif event.key == pygame.K_ESCAPE:
                self.input = None
            return True                       # typing doesn't press game buttons
        if t == pygame.KEYDOWN and event.key == pygame.K_c:
            self.commands.append("capture")
            return True
        if t == pygame.KEYDOWN and self.tab == "memory":
            rows = {pygame.K_PAGEUP: -HEX_ROWS, pygame.K_PAGEDOWN: HEX_ROWS,
                    pygame.K_UP: -1, pygame.K_DOWN: 1}.get(event.key)
            if rows:
                self._scroll(rows)
                return True
        return False

    def _scroll(self, rows):
        if self.tab == "timeline":
            self.list_top = max(0, self.list_top + rows)
        if self.tab == "memory":
            self.go_to(self.mem_addr + rows * 16)

    def go_to(self, address):
        self.mem_addr = max(0, min(0x10000 - HEX_ROWS * 16, address & ~0xF))

    def _submit(self):
        if self.input is None:
            return
        target, text = self.input
        self.input = None
        if not text:
            return
        if target == "bp":
            self.rec.toggle(int(text, 16))
        elif target == "goto":
            self.go_to(int(text, 16))

    def _start_input(self, target):
        return lambda: setattr(self, "input", [target, ""])

    # --- drawing helpers ----------------------------------------------------------
    def _text(self, s, x, y, color=TEXT):
        key = (s, color)
        img = self._cache.get(key)
        if img is None:
            if len(self._cache) > 4000:
                self._cache.clear()
            img = self._cache[key] = self.font.render(s, True, color)
        self.surface.blit(img, (x, y))

    def _panel(self, rect, title):
        pygame.draw.rect(self.surface, PANEL, rect)
        pygame.draw.rect(self.surface, EDGE, rect, 1)
        self._text(title, rect.x + 8, rect.y + 6, HEAD)
        return rect.x + 10, rect.y + 6 + self.line_h + 4

    def _button(self, label, x, y, action, active=False):
        w = self.font.size(label)[0] + 16
        rect = pygame.Rect(x, y, w, self.line_h + 8)
        pygame.draw.rect(self.surface, ACTIVE if active else BUTTON, rect, border_radius=3)
        self._text(label, x + 8, y + 4)
        self._clicks.append((rect, action))
        return x + w + 6

    def _input_box(self, target, x, y, width, hint):
        rect = pygame.Rect(x, y, width, self.line_h + 8)
        typing = self.input is not None and self.input[0] == target
        pygame.draw.rect(self.surface, INPUT, rect)
        pygame.draw.rect(self.surface, HEAD if typing else EDGE, rect, 1)
        if typing:
            self._text(self.input[1].upper() + "_", x + 6, y + 4)
        else:
            self._text(hint, x + 6, y + 4, DIM)
        self._clicks.append((rect, self._start_input(target)))
        self._input_rects[target] = rect
        return x + width + 6

    def _cmd(self, name):
        return lambda: self.commands.append(name)

    def _set_tab(self, name):
        return lambda: setattr(self, "tab", name)

    def _colours(self):
        colours = getattr(self.display, "COLORS", None)
        return list(colours) if colours else GREYS

    def _image(self, pixels, size, palette_byte, scale, transparent=False):
        """Colour numbers -> a pygame image through a Game Boy palette byte."""
        colours = self._colours()
        img = pygame.image.frombytes(pixels, size, "P")
        img.set_palette([colours[(palette_byte >> (2 * c)) & 3] for c in range(4)])
        if transparent:
            img.set_colorkey(0)
        return pygame.transform.scale(img, (size[0] * scale, size[1] * scale)) if scale != 1 else img

    # --- frame ----------------------------------------------------------------------
    def update(self, paused, frame, fps, reason=""):
        cpu = self.cpu
        self.surface.fill(BG)
        self._clicks, self._input_rects = [], {}
        lh = self.line_h

        # Top bar: controls and status
        x = self._button("Run  F5" if paused else "Pause  F5", 10, 8, self._cmd("run"))
        x = self._button("Step  F6", x, 8, self._cmd("step"))
        x = self._button("Line  F7", x, 8, self._cmd("line"))
        x = self._button("Frame  F8", x, 8, self._cmd("frame"))
        state = "LOCKED (illegal opcode)" if cpu.locked else "halted" if cpu.halted else \
            "stopped" if cpu.stopped else ""
        status = ("PAUSED" + (f" - {reason}" if reason else "")) if paused else f"running  {fps:4.1f} fps"
        self._text(f"{status}   frame {frame}" + (f"   CPU {state}" if state else ""), x + 14, 12,
                   BREAK if paused else TEXT)

        # Tabs
        ty = 8 + lh + 16
        x = 10
        for name, label in (("cpu", "CPU  F1"), ("memory", "Memory  F2"), ("video", "Video  F3"),
                            ("timeline", "Timeline  F4")):
            x = self._button(label, x, ty, self._set_tab(name), active=self.tab == name)
        top = ty + lh + 16

        getattr(self, f"_draw_{self.tab}")(top, paused)
        Texture.from_surface(self.renderer, self.surface).draw()
        self.renderer.present()

    # --- CPU tab ----------------------------------------------------------------
    def _listing(self, pc):
        """Instructions around pc. Code before pc can't be decoded backwards
        reliably, so start from an address known to be an instruction start
        (from the recent history) that decodes forward onto pc."""
        read = lambda a: peek(self.cpu.memory, a)
        known = {a for _, a in self.rec.recent} | set(self.rec.last_counts)
        start = pc
        for s in sorted(a for a in known if pc - 24 <= a < pc):
            a, n = s, 0
            while a < pc and n < 24:
                a += disassemble(read, a)[0]
                n += 1
            if a == pc:
                start = s
                break
        lines, a = [], start
        while len(lines) < CODE_LINES + 24:
            length, text = disassemble(read, a)
            lines.append((a, " ".join(f"{read(a + i):02X}" for i in range(length)), text))
            a = (a + length) & 0xFFFF
        at = next(i for i, l in enumerate(lines) if l[0] == pc)
        first = max(0, at - CODE_BEFORE)
        return lines[first:first + CODE_LINES]

    def _draw_cpu(self, top, paused):
        cpu, regs, rec, mem = self.cpu, self.cpu.registers, self.rec, self.cpu.memory
        pc, lh = regs._pc, self.line_h
        read = lambda a: peek(mem, a)

        # Code
        code = pygame.Rect(10, top, LEFT_W - 20, (CODE_LINES + 2) * lh + 10)
        tx, ty = self._panel(code, "CODE   (click a line: breakpoint on/off)")
        counts = rec.last_counts             # the last completed frame
        for i, (a, raw, text) in enumerate(self._listing(pc)):
            row = pygame.Rect(code.x + 2, ty + i * lh - 1, code.w - 4, lh)
            if a == pc:
                pygame.draw.rect(self.surface, CURRENT, row)
            n = counts.get(a, 0)
            mark = ("*" if a in rec.breakpoints else " ") + (">" if a == pc else " ")
            self._text(f"{mark} {a:04X}  {raw:<9} {text:<22} {f'x{n}' if n > 1 else ''}",
                       tx, ty + i * lh, BREAK if a in rec.breakpoints else TEXT)
            self._clicks.append((row, lambda a=a: rec.toggle(a)))

        # Recent instructions
        recent = pygame.Rect(10, code.bottom + 10, LEFT_W - 20, SIZE[1] - code.bottom - 20)
        tx, ty = self._panel(recent, "RECENT INSTRUCTIONS   (T-cycle, address)")
        n = (recent.bottom - ty - 6) // lh
        for i, (c, a) in enumerate(list(rec.recent)[-n:]):
            self._text(f"{c:>13,}  {a:04X}  {disassemble(read, a)[1]}", tx, ty + i * lh)

        # CPU, stack, breakpoints
        rx, rw = LEFT_W, SIZE[0] - LEFT_W - 10
        f = regs.flags.to_byte()
        flags = "".join(c if f & b else "-" for c, b in (("Z", 0x80), ("N", 0x40), ("H", 0x20), ("C", 0x10)))
        r16 = lambda h, l: (h << 8) | l
        cpu_lines = [
            f"AF {r16(regs._a, f):04X}   flags {flags}",
            f"BC {r16(regs._b, regs._c):04X}   DE {r16(regs._d, regs._e):04X}",
            f"HL {r16(regs._h, regs._l):04X}   SP {regs._sp:04X}",
            f"PC {pc:04X}   IME {'on' if cpu.ime else 'off'}",
            f"cycles {cpu.total_cycles:,}   LY {read(0xFF44)}",
        ]
        sp = regs._sp
        stack = [f"{(sp + 2 * i) & 0xFFFF:04X}  {read(sp + 2 * i) | (read(sp + 2 * i + 1) << 8):04X}"
                 for i in range(STACK_WORDS) if sp + 2 * i <= 0xFFFE]
        box = pygame.Rect(rx, top, rw // 2 - 5, (len(cpu_lines) + 2) * lh + 10)
        tx, ty = self._panel(box, "CPU")
        for i, s in enumerate(cpu_lines):
            self._text(s, tx, ty + i * lh)
        sbox = pygame.Rect(rx, box.bottom + 10, rw // 2 - 5, code.bottom - box.bottom - 10)
        tx, ty = self._panel(sbox, "STACK")
        for i, s in enumerate(stack):
            self._text(s, tx, ty + i * lh)

        bbox = pygame.Rect(rx + rw // 2 + 5, top, rw - rw // 2 - 5, code.h)
        tx, ty = self._panel(bbox, "BREAKPOINTS")
        x = self._input_box("bp", tx, ty, 90, "address")
        x = self._button("Add", x, ty, self._submit)
        self._button("Clear", x, ty, rec.clear)
        self._breakpoint_list(tx, ty + lh + 16, bbox)
        self._text("Click the box, type hex,", tx, bbox.bottom - 2 * lh - 6, DIM)
        self._text("Enter to add.", tx, bbox.bottom - lh - 6, DIM)

        # I/O registers, wrapped to the panel width
        io = pygame.Rect(rx, code.bottom + 10, rw, SIZE[1] - code.bottom - 20)
        tx, ty = self._panel(io, "I/O REGISTERS")
        width = (io.w - 20) // self.char_w - 10
        row = 0
        for name, value, text in decode_io(mem):
            for j, part in enumerate(textwrap.wrap(text, width) or [""]):
                self._text((f"{name:<5}{value:02X}  " if j == 0 else " " * 9) + part, tx, ty + row * lh)
                row += 1

    def _breakpoint_list(self, x, y, box):
        """Code breakpoints, then write breakpoints."""
        lh, rec = self.line_h, self.rec
        lines = []
        bps = sorted(rec.breakpoints)
        for i in range(0, len(bps), 3):
            lines.append(("code  " if i == 0 else "      ") + "  ".join(f"{a:04X}" for a in bps[i:i + 3]))
        ws = sorted(rec.watches)
        for i in range(0, len(ws), 3):
            lines.append(("write " if i == 0 else "      ") + "  ".join(f"{a:04X}" for a in ws[i:i + 3]))
        if not lines:
            self._text("none", x, y, DIM)
        for i, s in enumerate(lines):
            if y + i * lh < box.bottom - 3 * lh:
                self._text(s, x, y + i * lh, BREAK)

    # --- Memory tab ---------------------------------------------------------------
    def _draw_memory(self, top, paused):
        mem, rec, lh, cw = self.cpu.memory, self.rec, self.line_h, self.char_w
        start = self.mem_addr
        addrs = range(start, start + HEX_ROWS * 16)

        # Bytes that changed since the emulator last moved on
        values = {a: peek(mem, a) for a in addrs}
        if self._snap_at != (self.cpu.total_cycles, start):
            if self._snap_at is not None and self._snap_at[1] == start:
                self._changed = {a for a in addrs if values[a] != self._snap.get(a)}
            else:
                self._changed = set()
            self._snap, self._snap_at = values, (self.cpu.total_cycles, start)

        box = pygame.Rect(10, top, 75 * cw, SIZE[1] - top - 10)
        tx, ty = self._panel(box, "MEMORY   (click a byte: write breakpoint on/off)")
        marked = rec.watches | self._changed
        for r in range(HEX_ROWS):
            row = start + r * 16
            y = ty + r * lh
            self._text(f"{row:04X}", tx, y, DIM)
            vs = [values[row + i] for i in range(16)]
            if marked.isdisjoint(range(row, row + 16)):     # one text for the whole row
                self._text(" ".join(f"{v:02X}" for v in vs[:8]) + "  " +
                           " ".join(f"{v:02X}" for v in vs[8:]), tx + 6 * cw, y)
            else:
                for i, v in enumerate(vs):
                    a = row + i
                    colour = BREAK if a in rec.watches else CHANGED if a in self._changed else TEXT
                    self._text(f"{v:02X}", tx + (6 + 3 * i + (i >= 8)) * cw, y, colour)
            self._text("".join(chr(v) if 32 <= v < 127 else "." for v in vs), tx + 56 * cw, y, DIM)
        # One click area for all bytes; the byte comes from the click position
        hex_area = pygame.Rect(tx + 6 * cw - 2, ty, 48 * cw + 4, HEX_ROWS * lh)
        self._clicks.append((hex_area, lambda tx=tx, ty=ty: self._click_byte(tx, ty)))

        # Side panel: regions, go to, banks, write breakpoints
        sx = box.right + 10
        side = pygame.Rect(sx, top, SIZE[0] - sx - 10, box.h)
        tx, ty = self._panel(side, "GO TO")
        y = ty
        for i, (label, address) in enumerate(REGIONS):
            col = i % 2
            if col == 0 and i:
                y += lh + 14
            self._button(label, tx + col * 150, y, lambda a=address: self.go_to(a), active=start == address)
        y += lh + 22
        x = self._input_box("goto", tx, y, 90, "address")
        self._button("Go", x, y, self._submit)
        y += lh + 26

        self._text("CARTRIDGE", tx - 2, y, HEAD)
        y += lh + 4
        for line in _cartridge_lines(mem.cartridge):
            self._text(line, tx, y)
            y += lh
        y += 12
        self._text("WRITE BREAKPOINTS", tx - 2, y, HEAD)
        y += lh + 4
        ws = sorted(rec.watches)
        for i in range(0, len(ws), 4):
            self._text("  ".join(f"{a:04X}" for a in ws[i:i + 4]), tx, y, BREAK)
            y += lh
        if not ws:
            self._text("none", tx, y, DIM)
            y += lh
        self._button("Clear", tx, y + 6, lambda: [rec.toggle_watch(a) for a in sorted(rec.watches)])

        help_lines = ["yellow: changed since the", "emulator last moved on", "red: write breakpoint", "",
                      "Wheel, PgUp/PgDn, Up/Down", "scroll. The game stops after",
                      "the instruction that writes."]
        for i, s in enumerate(help_lines):
            self._text(s, tx, side.bottom - (len(help_lines) - i) * lh - 8, DIM)

    def _click_byte(self, tx, ty):
        x, y = self.click_pos
        col = (x - tx) // self.char_w - 6                    # character column in the hex part
        if col >= 24:
            col -= 1                                         # the gap after 8 bytes
        i, part = divmod(col, 3)
        if 0 <= i < 16 and part < 2:                         # on a byte, not between
            self.rec.toggle_watch(self.mem_addr + (y - ty) // self.line_h * 16 + i)

    # --- Video tab ----------------------------------------------------------------
    def _video_images(self, paused):
        """Tile sheet, map and sprite images; rebuilt every VIDEO_EVERY redraws
        while running (decoding in Python is the slow part), every redraw when paused."""
        self._video_age += 1
        if self._video is not None and not paused and self._video_age < VIDEO_EVERY:
            return self._video
        self._video_age = 0
        d = self.cpu.memory._data
        lcdc, bgp = d[0xFF40], d[0xFF47]
        base = (0x9C00 if lcdc & 0x08 else 0x9800) if self.map_choice == "auto" else self.map_choice
        signed = not lcdc & 0x10
        tall = bool(lcdc & 0x04)
        sprites = video.sprites(d)
        for s in sprites:
            pix = video.sprite_pixels(d, self.tiles, s["tile"], s["flags"], tall)
            pal = d[0xFF49] if s["flags"] & 0x10 else d[0xFF48]
            s["image"] = self._image(pix, (8, 16 if tall else 8), pal, 1 if tall else 2, transparent=True)
        self._video = {
            "tiles": self._image(video.tile_sheet(d, self.tiles), (128, 192), bgp, 2),
            "map": self._image(video.map_pixels(d, self.tiles, base, signed), (256, 256), bgp, 2),
            "base": base, "signed": signed, "sprites": sprites,
        }
        return self._video

    def _draw_video(self, top, paused):
        d, lh = self.cpu.memory._data, self.line_h
        v = self._video_images(paused)
        lcdc = d[0xFF40]

        tiles = pygame.Rect(10, top, 276, 384 + lh + 22)
        tx, ty = self._panel(tiles, "TILES  8000-97FF")
        self.surface.blit(v["tiles"], (tx, ty))
        tiles_area = pygame.Rect(tx, ty, 256, 384)

        mp = pygame.Rect(tiles.right + 10, top, 512 + 20, 512 + lh + 26)
        mx, my = self._panel(mp, f"BACKGROUND MAP  {v['base']:04X}")
        bx = mp.x + 230
        for label, choice in (("LCDC", "auto"), ("9800", 0x9800), ("9C00", 0x9C00)):
            bx = self._button(label, bx, mp.y + 3, self._map_choice(choice), active=self.map_choice == choice)
        my += 4
        self.surface.blit(v["map"], (mx, my))
        map_area = pygame.Rect(mx, my, 512, 512)
        # The visible screen: 160x144 at SCX, SCY, wrapping around the map
        scx, scy = d[0xFF43], d[0xFF42]
        self.surface.set_clip(map_area)
        for dx in (0, -256):
            for dy in (0, -256):
                pygame.draw.rect(self.surface, BREAK, (mx + 2 * (scx + dx), my + 2 * (scy + dy), 320, 288), 2)
        self.surface.set_clip(None)

        # Palettes under the tiles: colours 0-3 through BGP, OBP0, OBP1
        pal = pygame.Rect(10, tiles.bottom + 10, 276, mp.bottom - tiles.bottom - 10)
        px, py = self._panel(pal, "PALETTES  (colours 0-3)")
        colours = self._colours()
        for i, (name, a) in enumerate((("BGP", 0xFF47), ("OBP0", 0xFF48), ("OBP1", 0xFF49))):
            y = py + i * (lh + 8)
            self._text(f"{name:<5}{d[a]:02X}", px, y + 2)
            for c in range(4):
                sw = pygame.Rect(px + 90 + c * 40, y, 32, lh + 2)
                pygame.draw.rect(self.surface, colours[(d[a] >> (2 * c)) & 3], sw)
                pygame.draw.rect(self.surface, EDGE, sw, 1)

        # Info right of the map: the LCDC choices and what the mouse points at
        info = pygame.Rect(mp.right + 10, top, SIZE[0] - mp.right - 20, mp.h)
        tx, ty = self._panel(info, "INFO")
        lines = ["BG tiles", "  8800 signed" if v["signed"] else "  8000", "",
                 f"BG map {'9C00' if lcdc & 0x08 else '9800'}", f"  scroll {scx},{scy}", "",
                 f"window {'on' if lcdc & 0x20 else 'off'}", f"  map {'9C00' if lcdc & 0x40 else '9800'}"]
        if lcdc & 0x20:
            lines.append(f"  at {d[0xFF4B] - 7},{d[0xFF4A]}")
        lines += ["", "Point at a tile", "or the map:"]
        if tiles_area.collidepoint(self.mouse):
            t = (self.mouse[1] - tiles_area.y) // 16 * 16 + (self.mouse[0] - tiles_area.x) // 16
            lines += [f"> tile {t}", f"  at {0x8000 + 16 * t:04X}"]
        elif map_area.collidepoint(self.mouse):
            col, row = (self.mouse[0] - mx) // 16, (self.mouse[1] - my) // 16
            entry = v["base"] + row * 32 + col
            num = d[entry]
            lines += [f"> map {col},{row}", f"  at {entry:04X}", f"  tile ${num:02X}",
                      f"  at {0x8000 + 16 * video.tile_index(num, v['signed']):04X}"]
        for i, s in enumerate(lines):
            self._text(s, tx, ty + i * lh, CHANGED if i >= len(lines) - 4 and s.startswith((">", "  ")) and
                       ("Point" not in s) else TEXT)

        # Sprites: 4 columns of 10
        sp = pygame.Rect(10, mp.bottom + 10, SIZE[0] - 20, SIZE[1] - mp.bottom - 20)
        tx, ty = self._panel(sp, "SPRITES  (grey: off screen, red: dropped by the 10-per-line limit;"
                                 " X/Y flip, palette 0/1, B behind background)")
        col_w = (sp.w - 20) // 4
        row_h = (sp.bottom - ty - 4) // 10
        for s in v["sprites"]:
            x = tx + (s["index"] // 10) * col_w
            y = ty + (s["index"] % 10) * row_h
            self.surface.blit(s["image"], (x, y))
            f = s["flags"]
            flags = ("X" if f & 0x20 else "-") + ("Y" if f & 0x40 else "-") + \
                    ("1" if f & 0x10 else "0") + ("B" if f & 0x80 else "-")
            colour = BREAK if s["dropped"] else TEXT if s["visible"] else DIM
            self._text(f"{s['index']:2d} {s['x']:4d},{s['y']:4d} ${s['tile']:02X} {flags}", x + 22, y, colour)

    # --- Timeline tab -------------------------------------------------------------
    def live_due(self, frame):
        """Whether the emulator should capture this frame for Live mode."""
        return self.live and self.tab == "timeline" and frame % LIVE_EVERY == 0

    def _timeline_image(self, tl):
        """The frame diagram: one row of 3 pixels per line, one column per dot
        (scaled 2x). Two pixel rows show the PPU mode (darker while the CPU is
        halted), the third the STAT interrupt line (or OAM DMA)."""
        if self._tl_for is tl:
            return self._tl_image
        w, rows = 456, 154 * 3
        pix = bytearray(w * rows)
        for ly, dot, mode, stat, halted, dma, lcd in tl.samples:
            colour = (TL_MODE[mode] + (4 if halted else 0)) if lcd else 10
            lane = 11 if dma else 9 if stat else colour
            for line, a, b in ((ly, max(0, dot - 4), dot), (ly - 1, 452 + dot, 456)) if dot < 4 else ((ly, dot - 4, dot),):
                if 0 <= line < 154 and a < b:
                    p = line * 3 * w
                    pix[p + a:p + b] = bytes([colour]) * (b - a)
                    pix[p + w + a:p + w + b] = bytes([colour]) * (b - a)
                    pix[p + 2 * w + a:p + 2 * w + b] = bytes([lane]) * (b - a)
        img = pygame.image.frombytes(bytes(pix), (w, rows), "P")
        img.set_palette(TL_PALETTE)
        img = pygame.transform.scale(img, (w * 2, rows))
        for t, ly, dot, pc, address, value, is_write, blocked in tl.accesses:
            x, y = dot * 2, ly * 3
            if blocked:
                pygame.draw.rect(img, (255, 60, 60), (x - 1, y - 1, 5, 5))
            else:
                pygame.draw.rect(img, (120, 230, 255) if is_write else (255, 255, 255), (x, y, 2, 2))
        for t, ly, dot, text in tl.events:
            if text.startswith("request"):
                pygame.draw.rect(img, (255, 230, 0), (dot * 2 - 2, ly * 3 - 1, 5, 4), 1)
            elif text.startswith("dispatch"):
                pygame.draw.line(img, (255, 80, 255), (dot * 2, ly * 3 - 2), (dot * 2, ly * 3 + 4), 2)
        self._tl_image, self._tl_for = img, tl
        return img

    def _list_rows(self, tl):
        if self.list_kind == "events":
            return [f"{ly:3d}:{dot:3d}  {text}" for t, ly, dot, text in tl.events]
        return [f"{a[1]:3d}:{a[2]:3d}  {describe_access(a)}" for a in tl.accesses]

    def _set_list(self, kind):
        def set_kind():
            self.list_kind, self.list_top = kind, 0
        return set_kind

    def _toggle_live(self):
        self.live = not self.live

    def _draw_timeline(self, top, paused):
        lh, cw = self.line_h, self.char_w
        tl = self.timeline
        box = pygame.Rect(10, top, SIZE[0] - 20, 462 + 3 * lh + 34)
        tx, ty = self._panel(box, "TIMELINE   one frame, line by line (rows) and dot by dot (columns)")
        x = box.right - 10
        for label, action, active in (("Live", self._toggle_live, self.live),
                                      ("Capture  C", self._cmd("capture"), False)):
            x -= self.font.size(label)[0] + 22
            self._button(label, x, box.y + 3, action, active=active)
        gx, gy = box.x + 40, ty + lh + 2                   # diagram origin
        area = pygame.Rect(gx, gy, 912, 462)
        for dot in (0, 80, 252, 456):
            self._text(str(dot), gx + 2 * dot - (self.font.size(str(dot))[0] if dot == 456 else 0), ty, DIM)
        self._text("dot", gx + 2 * 160, ty, DIM)
        for line in (0, 36, 72, 108, 144, 153):
            self._text(f"{line:3d}", box.x + 6, gy + 3 * line - 6, DIM)
        if tl is None:
            pygame.draw.rect(self.surface, BG, area)
            self._text("No capture yet. Press C or click Capture to record the next frame;", gx + 20, gy + 200, DIM)
            self._text("Live captures about 3 frames a second while the game runs.", gx + 20, gy + 200 + lh, DIM)
        else:
            self.surface.blit(self._timeline_image(tl), area)
            pygame.draw.line(self.surface, EDGE, (gx, gy + 144 * 3), (gx + 912, gy + 144 * 3))
        # Legend
        ly0 = gy + 462 + 6
        x = gx
        for colour, label in ((TL_PALETTE[1], "OAM search"), (TL_PALETTE[2], "drawing"), (TL_PALETTE[3], "HBlank"),
                              (TL_PALETTE[4], "VBlank"), (TL_PALETTE[9], "STAT line (row base)"),
                              ((255, 255, 255), "read"), ((120, 230, 255), "write"), ((255, 60, 60), "blocked"),
                              ((255, 230, 0), "IRQ request"), ((255, 80, 255), "dispatch")):
            pygame.draw.rect(self.surface, colour, (x, ly0 + 3, 10, 10))
            self._text(label, x + 14, ly0)
            x += self.font.size(label)[0] + 26
        self._text("Darker colours: CPU halted. Positions are exact to the M-cycle (4 dots);"
                   " dispatches to the instruction.", gx, ly0 + lh + 2, DIM)

        # At the mouse / summary
        lower = box.bottom + 10
        left = pygame.Rect(10, lower, 540, SIZE[1] - lower - 10)
        px, py = self._panel(left, "AT THE MOUSE")
        lines = []
        if tl is not None:
            lines += tl.summary().replace(", drawing", "|drawing").split("|")
            if not tl.complete:
                lines.append("(stopped early by a breakpoint)")
            if area.collidepoint(self.mouse):
                ly = (self.mouse[1] - gy) // 3
                dot = (self.mouse[0] - gx) // 2
                lines.append("")
                lines.append(f"line {ly}, dot {dot}")
                info = tl.lines.get(ly)
                if info:
                    lines.append(f"drawing {info['length']} dots = 172 + {info['fine']} scroll"
                                 f" + {info['window']} window + {info['sprites']} sprites")
                    lines.append(f"sprites on this line: {info['sprites_on_line']}"
                                 + (" (10 drawn)" if info['sprites_on_line'] > 10 else ""))
                near = [a for a in tl.accesses if a[1] == ly and abs(a[2] - dot) <= 6]
                for a in near[:4]:
                    lines.append(f"{a[1]}:{a[2]}  {describe_access(a)}")
                for e in [e for e in tl.events if e[1] == ly and abs(e[2] - dot) <= 6][:2]:
                    lines.append(f"{e[1]}:{e[2]}  {e[3]}")
            else:
                lines += ["", "Point at the diagram for the line, the dot,",
                          "the drawing time of the line and what happened there."]
        for i, s in enumerate(lines[: (left.bottom - py) // lh]):
            self._text(s[:64], px, py + i * lh, TEXT)

        right = pygame.Rect(left.right + 10, lower, SIZE[0] - left.right - 20, left.h)
        rx, ry = self._panel(right, "IN ORDER")
        bx = right.right - 10
        for label, kind in (("Accesses", "accesses"), ("Events", "events")):
            bx -= self.font.size(label)[0] + 22
            self._button(label, bx, right.y + 3, self._set_list(kind), active=self.list_kind == kind)
        if tl is not None:
            rows = self._list_rows(tl)
            n = (right.bottom - ry - 4) // lh
            self.list_top = min(self.list_top, max(0, len(rows) - n))
            for i, s in enumerate(rows[self.list_top:self.list_top + n]):
                self._text(s[:52], rx, ry + i * lh)
            if len(rows) > n:
                self._text(f"{self.list_top + 1}-{min(len(rows), self.list_top + n)} of {len(rows)} (wheel)",
                           right.x + 8 + self.font.size("IN ORDER")[0] + 12, right.y + 6, DIM)

    def _map_choice(self, choice):
        def set_choice():
            self.map_choice = choice
            self._video = None
        return set_choice

    def close(self):
        self.renderer = None
        self.window.destroy()


def _cartridge_lines(cart):
    if cart is None:
        return ["no cartridge"]
    lines = [type(cart).__name__ + f", {cart.rom_banks} ROM banks",
             f"ROM bank at 4000: {cart.bankn}" + (f", at 0000: {cart.bank0}" if cart.bank0 else "")]
    if cart.ram:
        bank = getattr(cart, "ram_bank", None)
        if bank is None:
            bank = cart.bank2 if getattr(cart, "mode", 0) and len(cart.ram) > 0x2000 else 0
        what = f"RTC register {bank:02X}" if bank >= 0x08 else f"RAM bank {bank}"
        lines.append(f"{what}, {'enabled' if cart.ram_enabled else 'disabled'}")
    else:
        lines.append("no cartridge RAM")
    return lines
