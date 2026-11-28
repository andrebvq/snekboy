"""Instruction recorder, breakpoints and stepping. No GUI code here, so it
can be tested without a display."""
from collections import deque


class BreakpointHit(Exception):
    """Raised before the instruction at a breakpoint runs, or before the
    instruction after a watched write. The frame loop settles all owed
    timer/PPU cycles on its way out, so the machine is in an exact state when
    this reaches the caller. args[0] describes the stop."""


class Recorder:
    """Attached to the CPU while the debugger is open (attach/detach). The CPU
    calls hook() before each instruction it runs (not for halted cycles).
    Write breakpoints ("watches") wrap memory.write_byte, only while at least
    one is set; a watched write stops before the next instruction."""

    def __init__(self, cpu, size=64):       # size None: keep everything
        self.cpu = cpu
        self.recent = deque(maxlen=size)    # (total_cycles, pc) of recent instructions
        self.counts = {}                    # pc -> times run, current frame
        self.last_counts = {}               # the same for the last completed frame
        self.breakpoints = set()            # changed in place only: hook() holds a reference
        self._skip = [None]                 # pc whose breakpoint is passed once on resume
        self.watches = set()                # addresses with a write breakpoint
        self._hit = [None]                  # description of a watched write, until reported
        self._attached = False
        self._saved_write = None            # what memory.write_byte was before wrapping
        self.hook = self._make_hook()

    def _make_hook(self):
        """The per-instruction callback, as a closure over locals: it runs for
        every instruction while the window is open, so lookups matter."""
        cpu, regs, bps, skip, hit = self.cpu, self.cpu.registers, self.breakpoints, self._skip, self._hit
        append, counts = self.recent.append, self.counts
        get = counts.get

        def hook():
            pc = regs._pc
            if hit[0] is not None:
                text, hit[0] = hit[0], None
                raise BreakpointHit(text)
            if pc in bps:
                if pc != skip[0]:
                    raise BreakpointHit(f"breakpoint {pc:04X}")
            skip[0] = None
            append((cpu.total_cycles, pc))
            counts[pc] = get(pc, 0) + 1
        return hook

    def record(self):
        """Note the next instruction without checking breakpoints (single step)."""
        pc = self.cpu.registers._pc
        self.recent.append((self.cpu.total_cycles, pc))
        self.counts[pc] = self.counts.get(pc, 0) + 1

    def end_frame(self):
        self.last_counts = dict(self.counts)
        self.counts.clear()

    def resume(self):
        """Continue past a breakpoint at the current pc."""
        self._skip[0] = self.cpu.registers._pc

    def toggle(self, pc: int):
        self.breakpoints.symmetric_difference_update({pc & 0xFFFF})

    # --- attaching and write breakpoints ----------------------------------------
    def attach(self):
        self._attached = True
        self.cpu._on_instruction = self.hook
        self._update_wrapper()

    def detach(self):
        self._attached = False
        self.cpu._on_instruction = None
        self._update_wrapper()

    def toggle_watch(self, address: int):
        address &= 0xFFFF
        if 0xE000 <= address < 0xFE00:          # echo RAM: watch the real byte
            address -= 0x2000
        self.watches.symmetric_difference_update({address})
        self._update_wrapper()

    def clear(self):
        self.breakpoints.clear()
        self.watches.clear()
        self._update_wrapper()

    def take_hit(self):
        """The pending watched-write description, if any (after a single step,
        which doesn't go through the hook)."""
        text, self._hit[0] = self._hit[0], None
        return text

    def _update_wrapper(self):
        mem = self.cpu.memory
        want = self._attached and bool(self.watches)
        if want and self._saved_write is None:
            self._saved_write = mem.__dict__.get("write_byte", False)   # e.g. the tracer's wrapper
            inner = mem.write_byte
            watches, hit, recent = self.watches, self._hit, self.recent
            from src.debugger.disasm import peek

            def write_byte(address, value):
                a = address - 0x2000 if 0xE000 <= address < 0xFE00 else address
                if a not in watches:
                    return inner(address, value)
                old = peek(mem, a)
                inner(address, value)
                by = f" by {recent[-1][1]:04X}" if recent else ""
                hit[0] = f"write ${a:04X} = ${value & 0xFF:02X}{by} (was ${old:02X})"
            mem.write_byte = write_byte
        elif not want and self._saved_write is not None:
            if self._saved_write is False:
                del mem.write_byte
            else:
                mem.write_byte = self._saved_write
            self._saved_write = None


# --- stepping -----------------------------------------------------------------

CYCLES_PER_LINE = 456


def step_instruction(cpu, recorder=None):
    """Run exactly one instruction. A halted or stopped CPU first runs until
    it wakes (at most one frame); an interrupt dispatch counts as one step.
    Returns the description of a watched write it made, or None."""
    if cpu.locked:
        return
    limit = cpu.total_cycles + 70224
    while (cpu.halted or cpu.stopped) and cpu.total_cycles < limit:
        cpu.step(limit)
    if cpu.halted or cpu.stopped:
        return
    if recorder is not None:
        recorder.record()
    cpu.step()
    return recorder.take_hit() if recorder is not None else None


def cycles_to_next_line(cpu) -> int:
    """T-cycles until LY moves to the next line (one line if the LCD is off)."""
    if not cpu.memory._data[0xFF40] & 0x80:
        return CYCLES_PER_LINE
    return max(4, CYCLES_PER_LINE - cpu.ppu.cycle_counter)
