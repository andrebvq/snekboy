"""Polling-loop skip (CPU._poll_skip): a loop that only re-reads RAM an
interrupt handler will change is skipped up to the next interrupt the CPU
could dispatch. It must give exactly the state that executing it gives."""
import random

import pytest

from src.cpu import CPU
from src.memory import Memory
from test_lazy_sync import _regs, _world

FRAME = 70224

# Polling loops at 0x0200, each followed by the code that runs when it exits:
# clear the flag, count the exit in C000, go back to the loop.
LOOPS = {
    "ldh": [0xF0, 0x80, 0xA7, 0x28, 0xFB],                     # LDH A,($80); AND A; JR Z
    "ld_wram": [0xFA, 0x00, 0xC1, 0xA7, 0x28, 0xFA],           # LD A,($C100); AND A; JR Z
    "bits": [0xF0, 0x80, 0xCB, 0x6F, 0x20, 0xFA,               # LDH A,($80); BIT 5,A; JR NZ
             0xCB, 0x77, 0x28, 0xF6],                          #   BIT 6,A; JR Z (back to the start)
}
FLAG = {"ldh": (0xE0, 0x80), "ld_wram": (0xEA, 0x00, 0xC1), "bits": (0xE0, 0x80)}
SET_VALUE = {"ldh": 1, "ld_wram": 1, "bits": 0x40}            # what a handler stores to end the loop


def _program(seed, halting=False):
    """halting: IE always has STAT, STAT sources weighted towards HBlank and
    LY=LYC, and half the time a HALT before each poll pass."""
    rng = random.Random(seed)
    kind = rng.choice(sorted(LOOPS))
    rom = bytearray(0x8000)
    # Handlers: count, record DIV and LY (timing-sensitive), sometimes end the loop
    for i, vec in enumerate((0x40, 0x48, 0x50, 0x58, 0x60)):
        rom[vec:vec + 3] = bytes([0xC3, 0x00, 0x10 + i])     # JP $1000 + i*256
        a = 0x1000 + i * 256
        ends = rng.random() < 0.7
        code = bytes([
            0xF5,                                       # PUSH AF
            0xF0, 0x04, 0xEA, 0x10 + i, 0xC0,           # LDH A,(DIV); LD ($C010+i),A
            0xF0, 0x44, 0xEA, 0x20 + i, 0xC0,           # LDH A,(LY); LD ($C020+i),A
            0x3E, SET_VALUE[kind] if ends else 0x00,    # LD A,value
            *FLAG[kind],                                # store to the flag
            0xF1, 0xD9,                                 # POP AF; RETI
        ])
        rom[a:a + len(code)] = code
    if halting:
        ie = rng.choice([0x02, 0x03, 0x07, 0x1F, 0x06])
        stat = rng.choice([0x08, 0x48, 0x40, 0x08, 0x48, 0x00])
        lyc = rng.choice([0, 1, 60, 143, 144, 153, rng.randrange(154)])
    else:
        ie = rng.randrange(0x20) | rng.choice([0, 0x01, 0x02, 0x04, 0x07])
        stat = rng.choice([0x00, 0x08, 0x10, 0x20, 0x40, 0x48, 0x78])
        lyc = rng.choice([0, 1, 153, 200, rng.randrange(154)])
    setup = [
        0x3E, ie, 0xE0, 0xFF,                                                              # IE
        0x3E, stat, 0xE0, 0x41,                                                            # STAT sources
        0x3E, lyc, 0xE0, 0x45,                                                             # LYC
        0x3E, rng.choice([0, 4, 5, 6, 7]), 0xE0, 0x07,                                     # TAC
        0x3E, rng.randrange(256), 0xE0, 0x06,                                              # TMA
        0xAF, 0xE0, 0x0F,                                                                  # IF = 0
        0xFB if rng.random() < 0.85 else 0xF3,                                             # EI / DI
        0xC3, 0x00, 0x02,                                                                  # JP $0200
    ]
    rom[0x150:0x150 + len(setup)] = bytes(setup)
    loop = LOOPS[kind]
    if halting and rng.random() < 0.5:
        # HALT first; the loop's branches back to the start now land on it
        loop = [0x76] + [b - 1 if i > 0 and loop[i - 1] in (0x20, 0x28) else b
                         for i, b in enumerate(loop)]
    after = [0xAF, *FLAG[kind],                          # XOR A; clear the flag
             0xFA, 0x00, 0xC0, 0x3C, 0xEA, 0x00, 0xC0,   # count the exit in C000
             0xC3, 0x00, 0x02]                           # JP $0200
    rom[0x200:0x200 + len(loop) + len(after)] = bytes(loop + after)
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x0150
    return cpu, kind, rng


def _state(cpu):
    d = cpu.memory._data
    return _regs(cpu), _world(cpu), bytes(d[0xC000:0xC200]), bytes(d[0xFF80:0xFFFF])


@pytest.mark.parametrize("seed", range(60))
def test_skip_gives_the_same_state_as_executing(seed):
    a, kind, rng = _program(seed)
    b, _, _ = _program(seed)
    b._poll_skip = lambda *args: None
    skipped = [0]
    orig = a._poll_skip

    def counting(head, jump, target):
        before = a.total_cycles
        orig(head, jump, target)
        skipped[0] += a.total_cycles - before
    a._poll_skip = counting
    end = 0
    for _ in range(25):
        end += rng.choice([1, 17, 456, 1234, FRAME, 2 * FRAME + 7])
        a.run_until_cycle(end)
        b.run_until_cycle(end)
        assert _state(a) == _state(b), (seed, kind, end)
    assert skipped[0] > 0 or not a.memory._data[0xFFFF] & 0x1F or not a.ime, "nothing was skipped"


def test_most_of_a_polling_frame_is_skipped():
    """Only VBlank enabled, no STAT source: the loop is skipped from one
    VBlank to the next, nearly the whole frame."""
    cpu, kind, _ = _program(0)
    d = cpu.memory._data
    cpu.run_until_cycle(100)
    d[0xFFFF], d[0xFF41], d[0xFF07] = 0x01, 0x00, 0x00
    cpu.run_until_cycle(3 * FRAME)
    skipped = [0]
    orig = cpu._poll_skip

    def counting(head, jump, target):
        before = cpu.total_cycles
        orig(head, jump, target)
        skipped[0] += cpu.total_cycles - before
    cpu._poll_skip = counting
    cpu.run_until_cycle(13 * FRAME)
    assert skipped[0] > 9 * FRAME


@pytest.mark.parametrize("body", [
    [0xF0, 0x04, 0xFE, 0x90, 0x20, 0xFA],          # LDH A,(DIV): changes every 256 cycles, no event
    [0xF0, 0x00, 0xE6, 0x01, 0x20, 0xFA],          # LDH A,(P1): the joypad
    [0xF0, 0x80, 0xE0, 0x81, 0x28, 0xFA],          # writes HRAM
    [0x3C, 0x20, 0xFD],                            # INC A: registers change each pass
    [0xFA, 0x00, 0xA0, 0xA7, 0x28, 0xFA],          # cartridge RAM (the clock can change it)
    [0x2A, 0xA7, 0x28, 0xFC],                      # LD A,(HL+): changes HL
])
def test_non_polling_loops_are_not_skipped(body):
    rom = bytearray(0x8000)
    code = body + [0x18, (-(len(body) + 2)) & 0xFF]                # and loop forever after an exit
    rom[0x150:0x150 + len(code)] = bytes(code)
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x0150
    cpu.registers._h, cpu.registers._l = 0xC0, 0x00
    head, jump = 0x150, 0x150 + len(body) - 2
    calls = []
    orig = cpu._poll_skip

    def watch(h, j, target):
        before = cpu.total_cycles
        orig(h, j, target)
        calls.append(cpu.total_cycles - before)
    cpu._poll_skip = watch
    cpu.run_until_cycle(2 * FRAME)
    assert calls and not any(calls)
    assert cpu._poll_loop(head, jump) is None


def test_debugger_hook_disables_the_skip():
    cpu, _, _ = _program(1)
    calls = []
    cpu._poll_skip = lambda *a: calls.append(a)
    cpu._on_instruction = lambda: None
    cpu.run_until_cycle(3 * FRAME)
    assert not calls


# --- the interrupt horizon against a conservative one ------------------------------

def _conservative_horizon(cpu):
    """0.9.5's limit: the next PPU event or TIMA overflow, whatever it requests."""
    def horizon(wake=False):
        d = cpu.memory._data
        if (cpu.memory._dma_busy or cpu._serial_bits or cpu._timer_overflow_cycles
                or cpu._tima_reloaded or d[0xFFFF] & d[0xFF0F] & 0x1F):
            return 0
        h = 1 << 30
        dots = cpu.ppu.dots_to_next_event()
        if dots is not None:
            h = dots
        tac = d[0xFF07]
        if tac & 0x04:
            shift = (10, 4, 6, 8)[tac & 0x03]
            c = cpu._system_counter
            overflow_at = ((c >> shift) + 256 - d[0xFF05]) << shift
            h = min(h, max(0, (((overflow_at - c + 3) >> 2) << 2) - 4))
        return h
    return horizon


@pytest.mark.parametrize("seed", range(80))
def test_horizon_matches_a_conservative_one(seed):
    a, _, rng = _program(seed, halting=True)
    b, _, _ = _program(seed, halting=True)
    b._poll_horizon = _conservative_horizon(b)
    end = 0
    for _ in range(20):
        end += rng.choice([1, 456, 1234, FRAME, 2 * FRAME + 7])
        a.run_until_cycle(end)
        b.run_until_cycle(end)
        assert _state(a) == _state(b), (seed, end)


@pytest.mark.parametrize("seed", range(120))
def test_horizon_is_never_past_a_request(seed):
    """Advance only the hardware, M-cycle by M-cycle, to the first request of
    an enabled interrupt: the horizon must not lie beyond it. With only the
    LY=LYC source (and no VBlank or timer) it must be exactly there."""
    cpu, _, rng = _program(seed, halting=True)
    cpu.run_until_cycle(rng.randrange(2 * FRAME, 4 * FRAME))
    d = cpu.memory._data
    d[0xFF0F] = 0
    d[0xFF45] = rng.choice([0, 1, 2, 77, 143, 144, 152, 153])
    only_lyc = seed % 3 == 0
    if only_lyc:                        # make the exact case: STAT with only LY=LYC, no timer
        d[0xFF07], d[0xFFFF] = 0, 0x02
        d[0xFF41] = (d[0xFF41] & 0x87) | 0x40
    checked = False
    for wake in (True, False):
        h = cpu._poll_horizon(wake=wake)
        if h == 0 or h >= 1 << 29:
            continue
        enabled = d[0xFFFF] & 0x1F if (cpu.ime or wake) else 0
        t = 0
        saved = (bytes(d), cpu._system_counter, cpu._timer_overflow_cycles, cpu._tima_reloaded,
                 cpu.ppu.__dict__.copy())
        while not d[0xFF0F] & enabled and t < h + 8:
            cpu._advance(4)
            t += 4
        requested = d[0xFF0F] & enabled
        assert t >= h or not requested, (seed, wake, t, h)
        # Exact when the LY=LYC line is the only limit (the running timer limits it too)
        exact = (enabled & 0x02 and d[0xFF41] & 0x78 == 0x40 and not enabled & 0x05
                 and not saved[0][0xFF07] & 0x04)
        if exact and d[0xFF45] <= 153:
            assert requested and t - h < 4, (seed, wake, t, h)
            checked = True
        d[:] = saved[0]
        cpu._system_counter, cpu._timer_overflow_cycles, cpu._tima_reloaded = saved[1:4]
        cpu.ppu.__dict__.update(saved[4])
    assert checked or not only_lyc or d[0xFF45] > 153


def test_a_pass_that_leaves_the_loop_is_not_taken_as_a_repeat():
    """A forward JR that leaves the loop, runs code with a side effect and
    jumps back to the loop's JR in exactly one pass's time, registers
    unchanged, is not a polling loop: its writes must all happen."""
    rom = bytearray(0x8000)
    rom[0x0150:0x0154] = bytes([0xAF, 0xC3, 0x00, 0x02])          # XOR A; JP $0200
    rom[0x0200:0x0203] = bytes([0xA7, 0x28, 0x2D])                # AND A; JR Z,$0230
    rom[0x0203:0x020D] = bytes(10)                                # 10 NOPs (path not taken)
    rom[0x020D:0x020F] = bytes([0x28, 0xF1])                      # JR Z,$0200
    rom[0x0230:0x0237] = bytes([0xEA, 0x00, 0xC2, 0x00,           # LD ($C200),A; NOP
                                0xC3, 0x0D, 0x02])                # JP $020D
    counts = []
    for lazy in (True, False):
        mem = Memory()
        mem.load_rom(bytes(rom))
        cpu = CPU(mem)
        cpu.simulate_boot()
        cpu.registers._pc = 0x0150
        mem.write_byte(0xFFFF, 0x00)
        writes = [0]
        inner = mem.write_byte

        def write(address, value):
            if address == 0xC200:
                writes[0] += 1
            return inner(address, value)
        mem.write_byte = write
        end = cpu.total_cycles + 3 * FRAME
        if lazy:
            cpu.run_until_cycle(end)
        else:
            while cpu.total_cycles < end:
                cpu.step(end)
        counts.append((writes[0], cpu.total_cycles))
    assert counts[0] == counts[1]
    assert counts[0][0] > 3000
