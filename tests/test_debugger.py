"""Debugger core (no window): the disassembler, breakpoints, single-stepping,
and that an open debugger does not change emulation."""
import random

import pytest

from src.cpu import CPU
from src.memory import Memory
from src.opcodes import OPCODES, CB_OPCODES
from src.debugger import BreakpointHit, Recorder, step_instruction, cycles_to_next_line
from src.debugger.disasm import disassemble, CB_NAMES
from test_lazy_sync import _regs, _world

FRAME = 70224


def _cpu(seed):
    """A program that keeps running: reads LY and DIV, stores to WRAM, spins
    in a delay loop and sometimes halts, with timer and VBlank interrupts on.
    The timer rate and loop length depend on the seed."""
    rng = random.Random(seed)
    rom = bytearray(0x8000)
    rom[0x40] = rom[0x50] = 0xD9                                # RETI
    rom[0x150:0x16E] = bytes([
        0x3E, rng.choice([4, 5, 6, 7]), 0xE0, 0x07,             # LD A,tac; LDH (TAC),A
        0x3E, 0x05, 0xE0, 0xFF,                                 # LD A,5; LDH (IE),A
        0xFB,                                                   # EI
        0xF0, 0x44, 0x47, 0xF0, 0x04, 0xA8,                     # 0159: LDH A,(LY); LD B,A; LDH A,(DIV); XOR B
        0xEA, 0x00, 0xC0,                                       # LD ($C000),A
        0x0E, rng.randrange(1, 60), 0x0D, 0x20, 0xFD,           # LD C,n; DEC C; JR NZ,-3
        0xCB, 0x7F, 0x28, 0x01, 0x76,                           # BIT 7,A; JR Z,+1; HALT
        0x18, 0xEB,                                             # JR $0159
    ])
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x0150
    return cpu


# --- disassembler ---------------------------------------------------------------

def _dis(*code, at=0x0200):
    mem = dict(enumerate(code, at))
    return disassemble(lambda a: mem.get(a, 0), at)


def test_lengths_match_the_opcode_table():
    for op, (name, length, *_) in OPCODES.items():
        if op != 0xCB:
            assert _dis(op, 0x12, 0x34)[0] == length, name
    assert _dis(0xCB, 0x7C)[0] == 2
    assert _dis(0xD3)[0] == 1                                   # illegal: one byte


def test_cb_names_follow_the_cpu_decoder():
    types = CPU()._op_types
    for cb in range(256):
        assert CB_NAMES[cb].split()[0] == types[('CB', cb)].name
    for cb, (name, *_) in CB_OPCODES.items():                   # the few spelled out in the table
        assert CB_NAMES[cb] == name


@pytest.mark.parametrize("code,text", [
    ((0x20, 0xFA), "JR NZ,$01FC"),                             # 0x0202 - 6
    ((0x18, 0x00), "JR $0202"),
    ((0xF0, 0x41), "LDH A,(STAT)"),
    ((0xE0, 0x46), "LDH (DMA),A"),
    ((0xFA, 0xA0, 0xC0), "LD A,($C0A0)"),
    ((0xEA, 0x0F, 0xFF), "LD (IF),A"),
    ((0xCD, 0x81, 0xFF), "CALL $FF81"),
    ((0xE8, 0xFE), "ADD SP,-2"),
    ((0xF8, 0x05), "LD HL,SP+5"),
    ((0x3E, 0x2F), "LD A,$2F"),
    ((0xFF,), "RST $38"),
    ((0xCB, 0x7C), "BIT 7,H"),
    ((0xCB, 0x36), "SWAP (HL)"),
    ((0x10, 0x00), "STOP"),
])
def test_operands_are_filled_in(code, text):
    assert _dis(*code)[1] == text


# --- breakpoints and stepping ------------------------------------------------------

def _to(cpu, target):
    """Plain stepping to target, as run_until_cycle does it."""
    while cpu.total_cycles < target:
        cpu.step(target)


def test_breakpoint_stops_exactly_before_its_instruction():
    """Frame runner + breakpoint must stop in the state that plain stepping
    reaches just before the same instruction; resuming must then finish
    exactly as an uninterrupted run."""
    hits = 0
    for seed in range(12):
        rng = random.Random(seed)
        start, end = rng.randrange(FRAME // 2, 2 * FRAME), 4 * FRAME
        ref = _cpu(seed)
        _to(ref, start)
        trail = []                                  # (pc, regs, world) before each instruction
        while ref.total_cycles < end and len(trail) < 400:
            if not ref.halted:
                trail.append((ref.registers._pc, _regs(ref), _world(ref)))
            ref.step(end)
        if len(trail) < 50:
            continue
        bp = trail[rng.randrange(20, len(trail))][0]
        expect = next(t for t in trail if t[0] == bp)

        cpu = _cpu(seed)
        cpu.run_until_cycle(start)
        rec = Recorder(cpu)
        rec.breakpoints.add(bp)
        cpu._on_instruction = rec.hook
        with pytest.raises(BreakpointHit):
            cpu.run_until_cycle(end)
        assert (_regs(cpu), _world(cpu)) == expect[1:], seed
        hits += 1

        rec.breakpoints.clear()
        rec.resume()
        cpu.run_until_cycle(end)
        _to(ref, end)
        assert (_regs(cpu), _world(cpu)) == (_regs(ref), _world(ref)), seed
    assert hits >= 8


def test_resume_passes_the_breakpoint_once():
    cpu = _cpu(3)
    rec = Recorder(cpu)
    cpu._on_instruction = rec.hook
    cpu.run_until_cycle(FRAME)
    rec.breakpoints.add(rec.recent[-1][1])          # an instruction in the running loop
    with pytest.raises(BreakpointHit):
        cpu.run_until_cycle(3 * FRAME)
    pc, cycles = cpu.registers._pc, cpu.total_cycles
    rec.resume()
    try:
        cpu.run_until_cycle(3 * FRAME)
    except BreakpointHit:
        assert cpu.total_cycles > cycles and cpu.registers._pc == pc   # stopped on a later visit


def test_open_debugger_does_not_change_emulation():
    for seed in range(6):
        plain, watched = _cpu(seed), _cpu(seed)
        rec = Recorder(watched)
        watched._on_instruction = rec.hook
        for f in range(1, 4):
            plain.run_until_cycle(f * FRAME)
            watched.run_until_cycle(f * FRAME)
            rec.end_frame()
            assert (_regs(plain), _world(plain)) == (_regs(watched), _world(watched))
        assert rec.recent and rec.last_counts


def test_single_steps_follow_the_executed_instructions():
    """Stepping one instruction at a time visits the same (cycle, pc) sequence
    the frame runner records."""
    for seed in range(8):
        run, stepped = _cpu(seed), _cpu(seed)
        rec = Recorder(run, size=None)              # keep every instruction
        run._on_instruction = rec.hook
        run.run_until_cycle(FRAME)
        seen = list(rec.recent)
        mine = Recorder(stepped, size=None)
        while len(mine.recent) < len(seen) and not stepped.locked:
            step_instruction(stepped, mine)
        assert list(mine.recent)[:len(seen)] == seen[:len(mine.recent)], seed


def test_line_step_moves_to_the_next_line():
    mem = Memory()
    rom = bytearray(0x8000)
    rom[0x100:0x102] = bytes([0x18, 0xFE])          # JR -2: spin
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.run_until_cycle(cpu.total_cycles + 12345)
    for _ in range(160):
        line = cpu.ppu.ly
        cpu.run_until_cycle(cpu.total_cycles + cycles_to_next_line(cpu))
        assert cpu.ppu.ly == (line + 1) % 154
        assert cpu.ppu.cycle_counter < 12               # overshoot: at most one JR


# --- window (headless, SDL dummy video driver) ----------------------------------------

def test_window_input_and_close(monkeypatch):
    """Clicks on code lines toggle breakpoints, typed hex adds one, ESC and the
    close button ask to close, and closing leaves no window behind."""
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    pygame = pytest.importorskip("pygame")
    pygame.init()
    pygame.display.set_mode((160, 144))
    from src.debugger.window import DebuggerWindow
    cpu = _cpu(1)
    rec = Recorder(cpu)
    cpu._on_instruction = rec.hook
    cpu.run_until_cycle(FRAME)
    rec.end_frame()
    try:
        win = DebuggerWindow(cpu, rec)
    except pygame.error as e:
        pytest.skip(f"no second window on this video driver: {e}")
    Ev = lambda t, **kw: pygame.event.Event(t, window=win.window, **kw)
    for _ in range(2):
        win.update(True, 1, 0.0, "paused")
        rect, addr = win._code_rows[3]
        assert win.handle_event(Ev(pygame.MOUSEBUTTONDOWN, pos=rect.center, button=1))
        assert addr in rec.breakpoints
        win.handle_event(Ev(pygame.MOUSEBUTTONDOWN, pos=rect.center, button=1))
        assert addr not in rec.breakpoints

    win.handle_event(Ev(pygame.MOUSEBUTTONDOWN, pos=win._input_rect.center, button=1))
    for key in (pygame.K_0, pygame.K_2, pygame.K_e, pygame.K_d, pygame.K_RETURN):
        assert win.handle_event(Ev(pygame.KEYDOWN, key=key))     # typing doesn't reach the game
    assert 0x02ED in rec.breakpoints

    assert not win.handle_event(Ev(pygame.KEYDOWN, key=pygame.K_z))   # game keys pass through
    win.handle_event(Ev(pygame.KEYDOWN, key=pygame.K_ESCAPE))
    win.handle_event(Ev(pygame.WINDOWCLOSE))
    assert win.commands == ["debug", "debug"]
    win.close()
    pygame.quit()
