"""The debugger window: a second pygame window, redrawn once per emulated frame.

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

CODE_LINES = 18          # lines in the code panel
CODE_BEFORE = 5          # of which before the current instruction
RECENT_LINES = 14
STACK_WORDS = 8
SIZE = (1000, 760)
LEFT_W = 500             # width of the left column

BG, PANEL, EDGE = (28, 28, 34), (38, 38, 46), (64, 64, 78)
TEXT, DIM, HEAD = (222, 222, 228), (140, 140, 160), (150, 170, 230)
CURRENT, BREAK, BUTTON, INPUT = (58, 68, 112), (235, 95, 95), (58, 58, 74), (20, 20, 26)
HEX_KEYS = {getattr(pygame, f"K_{c}"): c for c in "0123456789abcdef"}


class DebuggerWindow:
    def __init__(self, cpu, recorder):
        self.cpu, self.rec = cpu, recorder
        self.commands = []                    # button clicks, read by the emulator
        self.window = Window(f"SnekBoy v{__version__} debugger", size=SIZE)
        try:                                  # beside the game window
            game = Window.from_display_module()
            self.window.position = (game.position[0] + game.size[0] + 12, game.position[1])
        except Exception:
            pass
        self.renderer = Renderer(self.window)
        self.surface = pygame.Surface(SIZE)
        self.font = pygame.font.SysFont("dejavusansmono,liberationmono,menlo,consolas,monospace", 13)
        self.line_h = self.font.get_linesize() + 1
        self._cache = {}                      # rendered text, reused between frames
        self._buttons = []                    # (rect, action)
        self._code_rows = []                  # (rect, address)
        self._input_rect = None
        self.input_text = None                # breakpoint address being typed, or None

    # --- events ---------------------------------------------------------------
    def owns(self, event) -> bool:
        return getattr(event, "window", None) is self.window

    def handle_event(self, event) -> bool:
        """Handle an event meant for this window. Returns True if it was used
        here; the game window handles everything else (game keys, D, F5-F8)."""
        if (event.type == pygame.WINDOWCLOSE and self.owns(event)) or \
                (event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE
                 and self.owns(event) and self.input_text is None):
            self.commands.append("debug")     # close button or ESC closes the debugger
            return True
        if event.type == pygame.MOUSEBUTTONDOWN and self.owns(event) and event.button == 1:
            self.input_text = None
            for rect, action in self._buttons:
                if rect.collidepoint(event.pos):
                    action()
                    return True
            for rect, addr in self._code_rows:
                if rect.collidepoint(event.pos):
                    self.rec.toggle(addr)
                    return True
            if self._input_rect and self._input_rect.collidepoint(event.pos):
                self.input_text = ""
            return True
        if event.type == pygame.KEYDOWN and self.input_text is not None:
            if event.key in HEX_KEYS and len(self.input_text) < 4:
                self.input_text += HEX_KEYS[event.key]
            elif event.key == pygame.K_BACKSPACE:
                self.input_text = self.input_text[:-1]
            elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self._add_breakpoint()
            elif event.key == pygame.K_ESCAPE:
                self.input_text = None
            return True                       # typing doesn't press game buttons
        return False

    def _add_breakpoint(self):
        if self.input_text:
            self.rec.toggle(int(self.input_text, 16))
        self.input_text = None

    # --- drawing helpers ----------------------------------------------------------
    def _text(self, s, x, y, color=TEXT):
        key = (s, color)
        img = self._cache.get(key)
        if img is None:
            if len(self._cache) > 3000:
                self._cache.clear()
            img = self._cache[key] = self.font.render(s, True, color)
        self.surface.blit(img, (x, y))

    def _panel(self, rect, title):
        pygame.draw.rect(self.surface, PANEL, rect)
        pygame.draw.rect(self.surface, EDGE, rect, 1)
        self._text(title, rect.x + 8, rect.y + 6, HEAD)
        return rect.x + 10, rect.y + 6 + self.line_h + 4

    def _button(self, label, x, y, action):
        w = self.font.size(label)[0] + 16
        rect = pygame.Rect(x, y, w, self.line_h + 8)
        pygame.draw.rect(self.surface, BUTTON, rect, border_radius=3)
        self._text(label, x + 8, y + 4)
        self._buttons.append((rect, action))
        return x + w + 6

    def _cmd(self, name):
        return lambda: self.commands.append(name)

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

    # --- frame ----------------------------------------------------------------------
    def update(self, paused, frame, fps, reason=""):
        cpu, regs, rec, mem = self.cpu, self.cpu.registers, self.rec, self.cpu.memory
        pc, lh = regs._pc, self.line_h
        read = lambda a: peek(mem, a)
        self.surface.fill(BG)
        self._buttons, self._code_rows = [], []

        # Top bar
        x = self._button("Run  F5" if paused else "Pause  F5", 10, 8, self._cmd("run"))
        x = self._button("Step  F6", x, 8, self._cmd("step"))
        x = self._button("Line  F7", x, 8, self._cmd("line"))
        x = self._button("Frame  F8", x, 8, self._cmd("frame"))
        state = "LOCKED (illegal opcode)" if cpu.locked else "halted" if cpu.halted else \
            "stopped" if cpu.stopped else ""
        status = ("PAUSED" + (f" - {reason}" if reason else "")) if paused else f"running  {fps:4.1f} fps"
        self._text(f"{status}   frame {frame}" + (f"   CPU {state}" if state else ""), x + 14, 12,
                   BREAK if paused else TEXT)

        # Code
        top = 8 + lh + 8 + 10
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
            self._code_rows.append((row, a))

        # Recent instructions
        recent = pygame.Rect(10, code.bottom + 10, LEFT_W - 20, SIZE[1] - code.bottom - 20)
        tx, ty = self._panel(recent, "RECENT INSTRUCTIONS   (T-cycle, address)")
        for i, (c, a) in enumerate(list(rec.recent)[-RECENT_LINES:]):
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
        self._input_rect = pygame.Rect(tx, ty, 90, lh + 8)
        pygame.draw.rect(self.surface, INPUT, self._input_rect)
        pygame.draw.rect(self.surface, HEAD if self.input_text is not None else EDGE, self._input_rect, 1)
        if self.input_text is not None:
            self._text(self.input_text.upper() + "_", tx + 6, ty + 4)
        else:
            self._text("address", tx + 6, ty + 4, DIM)
        bx = self._button("Add", tx + 96, ty, self._add_breakpoint)
        self._button("Clear", bx, ty, rec.breakpoints.clear)
        bps = sorted(rec.breakpoints)
        for i in range(0, len(bps), 4):
            self._text("  ".join(f"{a:04X}" for a in bps[i:i + 4]), tx, ty + lh + 16 + (i // 4) * lh, BREAK)
        if not bps:
            self._text("none", tx, ty + lh + 16, DIM)
        self._text("Click the box, type hex,", tx, bbox.bottom - 2 * lh - 6, DIM)
        self._text("Enter to add.", tx, bbox.bottom - lh - 6, DIM)

        # I/O registers, wrapped to the panel width
        io = pygame.Rect(rx, code.bottom + 10, rw, SIZE[1] - code.bottom - 20)
        tx, ty = self._panel(io, "I/O REGISTERS")
        width = (io.w - 20) // self.font.size("M")[0] - 10
        row = 0
        for name, value, text in decode_io(mem):
            for j, part in enumerate(textwrap.wrap(text, width) or [""]):
                self._text((f"{name:<5}{value:02X}  " if j == 0 else " " * 9) + part, tx, ty + row * lh)
                row += 1

        Texture.from_surface(self.renderer, self.surface).draw()
        self.renderer.present()

    def close(self):
        self.renderer = None
        self.window.destroy()
