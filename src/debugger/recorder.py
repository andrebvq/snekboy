"""Instruction recorder, breakpoints and stepping. No GUI code here, so it
can be tested without a display."""
from collections import deque


class BreakpointHit(Exception):
    """Raised before the instruction at a breakpoint runs. The frame loop
    settles all owed timer/PPU cycles on its way out, so the machine is in
    an exact state when this reaches the caller."""


class Recorder:
    """Attached to cpu._on_instruction while the debugger is open. The CPU
    calls hook() before each instruction it runs (not for halted cycles)."""

    def __init__(self, cpu, size: int = 64):
        self.cpu = cpu
        self.recent = deque(maxlen=size)    # (total_cycles, pc) of recent instructions
        self.counts = {}                    # pc -> times run, current frame
        self.last_counts = {}               # the same for the last completed frame
        self.breakpoints = set()
        self._skip = None                   # pc whose breakpoint is passed once on resume

    def hook(self):
        pc = self.cpu.registers._pc
        skip, self._skip = self._skip, None
        if pc in self.breakpoints and pc != skip:
            raise BreakpointHit(pc)
        self.recent.append((self.cpu.total_cycles, pc))
        self.counts[pc] = self.counts.get(pc, 0) + 1

    def record(self):
        """Note the next instruction without checking breakpoints (single step)."""
        pc = self.cpu.registers._pc
        self.recent.append((self.cpu.total_cycles, pc))
        self.counts[pc] = self.counts.get(pc, 0) + 1

    def end_frame(self):
        self.last_counts, self.counts = self.counts, {}

    def resume(self):
        """Continue past a breakpoint at the current pc."""
        self._skip = self.cpu.registers._pc

    def toggle(self, pc: int):
        self.breakpoints ^= {pc & 0xFFFF}


# --- stepping -----------------------------------------------------------------

CYCLES_PER_LINE = 456


def step_instruction(cpu, recorder=None):
    """Run exactly one instruction. A halted or stopped CPU first runs until
    it wakes (at most one frame); an interrupt dispatch counts as one step."""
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


def cycles_to_next_line(cpu) -> int:
    """T-cycles until LY moves to the next line (one line if the LCD is off)."""
    if not cpu.memory._data[0xFF40] & 0x80:
        return CYCLES_PER_LINE
    return max(4, CYCLES_PER_LINE - cpu.ppu.cycle_counter)
