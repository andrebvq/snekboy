"""The debugger window (Dear PyGui). Redrawn once per emulated frame."""
import dearpygui.dearpygui as dpg

from src.version import __version__
from src.debugger.disasm import disassemble, peek
from src.debugger.io_decode import decode_io

CODE_LINES = 18          # lines in the code panel
CODE_BEFORE = 5          # of which before the current instruction
RECENT_LINES = 14
STACK_WORDS = 8
KEYS = {"mvKey_D": "debug", "mvKey_F5": "run", "mvKey_F6": "step", "mvKey_F7": "line", "mvKey_F8": "frame"}


class DebuggerWindow:
    def __init__(self, cpu, recorder):
        self.cpu, self.rec = cpu, recorder
        self.commands = []                    # key presses and button clicks, read by the emulator
        self._code_addr = [None] * CODE_LINES
        dpg.create_context()
        self._build()
        dpg.create_viewport(title=f"SnekBoy v{__version__} debugger", width=900, height=720)
        dpg.set_viewport_vsync(False)         # never hold up the emulator
        dpg.setup_dearpygui()
        dpg.show_viewport()
        dpg.set_primary_window("main", True)

    # --- layout -------------------------------------------------------------
    def _cmd(self, name):
        return lambda *_: self.commands.append(name)

    def _build(self):
        with dpg.handler_registry():
            for key, cmd in KEYS.items():
                dpg.add_key_press_handler(getattr(dpg, key), callback=self._cmd(cmd))
        with dpg.window(tag="main"):
            with dpg.group(horizontal=True):
                dpg.add_button(tag="b_run", label="Pause  F5", callback=self._cmd("run"))
                dpg.add_button(label="Step  F6", callback=self._cmd("step"))
                dpg.add_button(label="Line  F7", callback=self._cmd("line"))
                dpg.add_button(label="Frame  F8", callback=self._cmd("frame"))
                dpg.add_spacer(width=16)
                dpg.add_text("", tag="status")
            with dpg.group(horizontal=True):
                with dpg.child_window(width=470, height=330, label="code"):
                    dpg.add_text("CODE   (click a line: breakpoint on/off)", color=(150, 150, 170))
                    for i in range(CODE_LINES):
                        dpg.add_selectable(tag=f"code{i}", label="", callback=self._click_code, user_data=i)
                with dpg.child_window(width=-1, height=330):
                    dpg.add_text("CPU", color=(150, 150, 170))
                    dpg.add_text("", tag="cpu")
                    dpg.add_spacer(height=6)
                    dpg.add_text("STACK", color=(150, 150, 170))
                    dpg.add_text("", tag="stack")
                    dpg.add_spacer(height=6)
                    dpg.add_text("BREAKPOINTS", color=(150, 150, 170))
                    with dpg.group(horizontal=True):
                        dpg.add_input_text(tag="bp_in", hint="address, e.g. 02ED", width=150,
                                           hexadecimal=True, on_enter=True, callback=self._add_bp)
                        dpg.add_button(label="Add", callback=self._add_bp)
                        dpg.add_button(label="Clear all", callback=self._clear_bps)
                    dpg.add_text("", tag="bps")
            with dpg.group(horizontal=True):
                with dpg.child_window(width=470, height=-1):
                    dpg.add_text("RECENT INSTRUCTIONS   (T-cycle, address)", color=(150, 150, 170))
                    dpg.add_text("", tag="recent")
                with dpg.child_window(width=-1, height=-1):
                    dpg.add_text("I/O REGISTERS", color=(150, 150, 170))
                    dpg.add_text("", tag="io", wrap=0)

    # --- callbacks ------------------------------------------------------------
    def _click_code(self, sender, app_data, i):
        if self._code_addr[i] is not None:
            self.rec.toggle(self._code_addr[i])

    def _add_bp(self, *_):
        text = dpg.get_value("bp_in").strip()
        if text:
            self.rec.toggle(int(text, 16))
            dpg.set_value("bp_in", "")

    def _clear_bps(self, *_):
        self.rec.breakpoints.clear()

    # --- drawing --------------------------------------------------------------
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

    def update(self, paused, frame, fps, reason=""):
        """Redraw. Returns False once the user has closed the window."""
        if not dpg.is_dearpygui_running():
            return False
        cpu, regs, rec = self.cpu, self.cpu.registers, self.rec
        pc = regs._pc
        mem = cpu.memory
        state = "LOCKED (illegal opcode)" if cpu.locked else "halted" if cpu.halted else \
            "stopped" if cpu.stopped else ""
        dpg.set_item_label("b_run", "Run  F5" if paused else "Pause  F5")
        dpg.set_value("status", ("PAUSED" + (f" - {reason}" if reason else "") if paused else
                                 f"running  {fps:4.1f} fps") + f"   frame {frame}" + (f"   CPU {state}" if state else ""))

        counts = rec.last_counts if not paused else {**rec.last_counts, **rec.counts}
        for i, (a, raw, text) in enumerate(self._listing(pc)):
            mark = ">" if a == pc else " "
            bp = "*" if a in rec.breakpoints else " "
            n = counts.get(a, 0)
            dpg.set_item_label(f"code{i}", f"{bp}{mark} {a:04X}  {raw:<9} {text:<20} {f'x{n}' if n > 1 else ''}")
            dpg.set_value(f"code{i}", a == pc)
            self._code_addr[i] = a

        f = regs.flags.to_byte()
        flags = "".join(c if f & b else "-" for c, b in (("Z", 0x80), ("N", 0x40), ("H", 0x20), ("C", 0x10)))
        r16 = lambda h, l: (h << 8) | l
        dpg.set_value("cpu", "\n".join([
            f"AF {r16(regs._a, f):04X}   flags {flags}",
            f"BC {r16(regs._b, regs._c):04X}   DE {r16(regs._d, regs._e):04X}",
            f"HL {r16(regs._h, regs._l):04X}   SP {regs._sp:04X}",
            f"PC {pc:04X}   IME {'on' if cpu.ime else 'off'}",
            f"cycles {cpu.total_cycles:,}   LY {peek(mem, 0xFF44)}",
        ]))
        sp = regs._sp
        dpg.set_value("stack", "\n".join(
            f"{(sp + 2 * i) & 0xFFFF:04X}  {peek(mem, sp + 2 * i) | (peek(mem, sp + 2 * i + 1) << 8):04X}"
            for i in range(STACK_WORDS) if sp + 2 * i <= 0xFFFE))
        dpg.set_value("bps", "  ".join(f"{a:04X}" for a in sorted(rec.breakpoints)) or "none")

        read = lambda a: peek(mem, a)
        dpg.set_value("recent", "\n".join(
            f"{c:>13,}  {a:04X}  {disassemble(read, a)[1]}" for c, a in list(rec.recent)[-RECENT_LINES:]))
        dpg.set_value("io", "\n".join(f"{n:<5}{v:02X}  {t}" for n, v, t in decode_io(mem)))
        dpg.render_dearpygui_frame()
        return True

    def close(self):
        dpg.destroy_context()
