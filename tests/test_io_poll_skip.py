"""0.9.9 shortcuts, each against the slow path it replaces.

- Loops that wait on LY or STAT are skipped up to the next change of what
  they read (CPU._poll_skip with an I/O kind).
- Serial transfers are counted arithmetically in the timer's fast path and
  are one more predictable event, instead of forcing every M-cycle through
  the exact path.

Each must give exactly the state that executing M-cycle by M-cycle gives."""
import random

import pytest

from src.cpu import CPU
from src.memory import Memory
from test_lazy_sync import _regs, _world

FRAME = 70224

# Loops at 0x0200. B holds the value waited for; the code after the loop
# records LY, STAT and DIV, moves B on and jumps back.
LOOPS = {
    "ly_equal": [0xF0, 0x44, 0xB8, 0x20, 0xFB],                    # LDH A,(LY); CP B; JR NZ
    "ly_below": [0xF0, 0x44, 0xB8, 0x38, 0xFB],                    # LDH A,(LY); CP B; JR C
    "ly_absolute": [0xFA, 0x44, 0xFF, 0xB8, 0x20, 0xFA],           # LD A,($FF44); CP B; JR NZ
    "stat_mode": [0xF0, 0x41, 0xE6, 0x03, 0xB8, 0x20, 0xF9],       # LDH A,(STAT); AND 3; CP B; JR NZ
    "stat_busy": [0xF0, 0x41, 0xCB, 0x4F, 0x20, 0xFA],             # LDH A,(STAT); BIT 1,A; JR NZ
    "stat_lyc": [0xF0, 0x41, 0xCB, 0x57, 0x28, 0xFA],              # LDH A,(STAT); BIT 2,A; JR Z
    "ram_then_ly": [0xF0, 0x80, 0xA7, 0x20, 0x05,                  # LDH A,($80); AND A; JR NZ,exit
                    0xF0, 0x44, 0xB8, 0x20, 0xF6],                 #   LDH A,(LY); CP B; JR NZ
}
# How B moves on after an exit (mod 154 for LY, mod 4 for modes)
STEP = {"ly_equal": 37, "ly_below": 53, "ly_absolute": 71, "stat_mode": 1,
        "stat_busy": 0, "stat_lyc": 0, "ram_then_ly": 89}


def _program(seed):
    rng = random.Random(seed)
    kind = rng.choice(sorted(LOOPS))
    rom = bytearray(0x8000)
    for i, vec in enumerate((0x40, 0x48, 0x50, 0x58, 0x60)):
        rom[vec:vec + 3] = bytes([0xC3, 0x00, 0x10 + i])     # JP $1000 + i*256
        code = bytes([
            0xF5,                                       # PUSH AF
            0xF0, 0x04, 0xEA, 0x10 + i, 0xC0,           # LDH A,(DIV); LD ($C010+i),A
            0xF0, 0x44, 0xEA, 0x20 + i, 0xC0,           # LDH A,(LY); LD ($C020+i),A
            0xFA, 0x30 + i, 0xC0, 0x3C, 0xEA, 0x30 + i, 0xC0,   # count calls in $C030+i
            0x3E, int(rng.random() < 0.5), 0xE0, 0x80,  # LD A,0/1; LDH ($80),A (ends ram_then_ly)
            0xF1, 0xD9,                                 # POP AF; RETI
        ])
        rom[0x1000 + i * 256:0x1000 + i * 256 + len(code)] = code
    lcdc = 0x91 if rng.random() < 0.9 else 0x11                      # sometimes the LCD is off
    setup = [
        0x3E, rng.choice([0x00, 0x01, 0x02, 0x03, 0x04, 0x07, 0x1F]), 0xE0, 0xFF,  # IE
        0x3E, rng.choice([0x00, 0x08, 0x10, 0x20, 0x40, 0x48, 0x78]), 0xE0, 0x41,  # STAT
        0x3E, rng.choice([0, 1, 60, 143, 152, 153, 200, rng.randrange(154)]), 0xE0, 0x45,  # LYC
        0x3E, rng.choice([0, 4, 5, 6, 7]), 0xE0, 0x07,                             # TAC
        0x3E, rng.randrange(256), 0xE0, 0x06,                                       # TMA
        0x3E, lcdc, 0xE0, 0x40,                                                     # LCDC
        0xAF, 0xE0, 0x0F,                                                           # IF = 0
        0x06, rng.randrange(154) if not kind.startswith("stat") else rng.randrange(4),  # LD B,n
        0xFB if rng.random() < 0.7 else 0xF3,                                       # EI / DI
        0xC3, 0x00, 0x02,                                                           # JP $0200
    ]
    rom[0x150:0x150 + len(setup)] = bytes(setup)
    loop = LOOPS[kind]
    wrap = 4 if kind.startswith("stat") else 154
    after = [
        0xF0, 0x44, 0xEA, 0x00, 0xC1,                   # LDH A,(LY); LD ($C100),A
        0xF0, 0x41, 0xEA, 0x01, 0xC1,                   # LDH A,(STAT); LD ($C101),A
        0xF0, 0x04, 0xEA, 0x02, 0xC1,                   # LDH A,(DIV); LD ($C102),A
        0xFA, 0x03, 0xC1, 0x3C, 0xEA, 0x03, 0xC1,       # count the exits in $C103
        0xAF, 0xE0, 0x80,                               # clear the RAM flag
        0x78, 0xC6, STEP[kind],                         # LD A,B; ADD step
        0xFE, wrap, 0x38, 0x02, 0xD6, wrap,             # CP wrap; JR C,+2; SUB wrap
        0x47,                                           # LD B,A
    ]
    if kind == "stat_lyc":                              # wait for the next line
        after += [0xF0, 0x45, 0x3C, 0xE0, 0x45]         # LDH A,(LYC); INC A; LDH (LYC),A
    after += [0xC3, 0x00, 0x02]                         # JP $0200
    rom[0x200:0x200 + len(loop) + len(after)] = bytes(loop + after)
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x0150
    return cpu, kind, rng


def _state(cpu):
    d = cpu.memory._data
    return (_regs(cpu), _world(cpu), cpu._serial_bits,
            bytes(d[0xC000:0xC200]), bytes(d[0xFF80:0xFFFF]))


def _counting(cpu):
    skipped = [0]
    orig = cpu._poll_skip

    def counting(head, jump, target):
        before = cpu.total_cycles
        orig(head, jump, target)
        skipped[0] += cpu.total_cycles - before
    cpu._poll_skip = counting
    return skipped


SKIPPED = {}


@pytest.mark.parametrize("seed", range(60))
def test_io_loop_skip_gives_the_same_state_as_executing(seed):
    a, kind, rng = _program(seed)
    b, _, _ = _program(seed)
    b._poll_skip = lambda *args: None
    skipped = _counting(a)
    end = 0
    for _ in range(20):
        end += rng.choice([1, 17, 452, 456, 1234, FRAME, 2 * FRAME + 7])
        a.run_until_cycle(end)
        b.run_until_cycle(end)
        assert _state(a) == _state(b), (seed, kind, end)
    SKIPPED[kind] = SKIPPED.get(kind, 0) + skipped[0]


def test_every_io_loop_kind_was_skipped():
    """The comparison above only means something if the skip took place."""
    if len(SKIPPED) < len(LOOPS):
        for seed in range(60):
            a, kind, _ = _program(seed)
            skipped = _counting(a)
            a.run_until_cycle(3 * FRAME)
            SKIPPED[kind] = SKIPPED.get(kind, 0) + skipped[0]
    assert all(SKIPPED.get(kind) for kind in LOOPS), SKIPPED


def test_a_line_wait_is_mostly_skipped():
    """Waiting for one line a frame, with no interrupt: most of the frame passes in skips."""
    rom = bytearray(0x8000)
    code = [0x06, 0x68, 0xF3] + LOOPS["ly_equal"] + [0x18, 0xF9]    # LD B,$68; DI; loop; JR back
    rom[0x150:0x150 + len(code)] = bytes(code)
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x0150
    cpu.memory._data[0xFF07] = 0
    cpu.run_until_cycle(FRAME)
    skipped = _counting(cpu)
    cpu.run_until_cycle(11 * FRAME)
    assert skipped[0] > 8 * FRAME


@pytest.mark.parametrize("body, kind", [
    ([0xF0, 0x80, 0xA7, 0x28, 0xFB], 0),
    ([0xF0, 0x44, 0xB8, 0x20, 0xFB], 1),
    ([0xFA, 0x44, 0xFF, 0xB8, 0x20, 0xFA], 1),
    ([0xF0, 0x41, 0xE6, 0x03, 0x20, 0xFA], 2),
    ([0xF0, 0x44, 0xB8, 0x28, 0x05, 0xF0, 0x41, 0xA7, 0x20, 0xF7], 2),
])
def test_loop_kinds(body, kind):
    rom = bytearray(0x8000)
    rom[0x150:0x150 + len(body)] = bytes(body)
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    assert cpu._poll_loop(0x150, 0x150 + len(body) - 2)[1] == kind


def _lcd_at(dots):
    """A PPU with the LCD on, `dots` T-cycles after it was switched on."""
    cpu, _, _ = _program(0)
    d = cpu.memory._data
    d[0xFF40] = 0x11
    cpu.ppu.step(4)                     # off
    d[0xFF40] = 0x91
    cpu.ppu.step(4)                     # on: line 0, dot 4
    cpu.ppu.step(dots)
    return cpu.ppu, d


def _first_change(ppu, d):
    ly, t = d[0xFF44], 0
    while d[0xFF44] == ly:
        ppu.step(4)
        t += 4
    return t


@pytest.mark.parametrize("seed", range(20))
def test_dots_to_ly_change(seed):
    """Stepping the PPU 4 dots at a time, LY first changes exactly where
    dots_to_ly_change said it would, through a whole frame from a random start."""
    rng = random.Random(seed)
    ppu, d = _lcd_at(rng.randrange(0, FRAME, 4))
    for _ in range(170):
        n = ppu.dots_to_ly_change()
        t = _first_change(ppu, d)
        assert t >= n and t - n < 4, (ppu.ly, n, t)


def test_dots_to_ly_change_around_the_frame_end():
    """From every dot of lines 151 to 153 and 0 (where LY reads 153, then 0 early)."""
    for start in range(151 * 456 - 4, 155 * 456 - 4, 4):
        ppu, d = _lcd_at(start)
        n = ppu.dots_to_ly_change()
        t = _first_change(ppu, d)
        assert t >= n and t - n < 4, (start, ppu.ly, ppu.cycle_counter, n, t)


# --- serial ----------------------------------------------------------------------

def _serial_program(seed):
    """Start internally clocked transfers over and over, wait for each with a
    RAM flag set by the serial handler, HALT, or a busy loop on SC; timer and
    PPU interrupts mixed in."""
    rng = random.Random(seed)
    rom = bytearray(0x8000)
    for i, vec in enumerate((0x40, 0x48, 0x50, 0x58, 0x60)):
        rom[vec:vec + 3] = bytes([0xC3, 0x00, 0x10 + i])
        code = bytes([
            0xF5, 0xF0, 0x04, 0xEA, 0x10 + i, 0xC0,     # PUSH AF; record DIV
            0xF0, 0x01, 0xEA, 0x20 + i, 0xC0,           # record SB
            0x3E, 0x01, 0xE0, 0x80,                     # LDH ($80),1: the waiting loop ends
            0xF1, 0xD9,
        ])
        rom[0x1000 + i * 256:0x1000 + i * 256 + len(code)] = code
    ie = rng.choice([0x08, 0x09, 0x0C, 0x0F, 0x00, 0x1F])
    wait = rng.choice(["flag", "halt", "sc"])
    setup = [
        0x3E, ie, 0xE0, 0xFF,
        0x3E, rng.choice([0x00, 0x08, 0x40]), 0xE0, 0x41,
        0x3E, rng.choice([0, 4, 5, 6, 7]), 0xE0, 0x07,
        0xAF, 0xE0, 0x0F,
        0xFB if rng.random() < 0.8 else 0xF3,
        0xC3, 0x00, 0x02,
    ]
    rom[0x150:0x150 + len(setup)] = bytes(setup)
    start = [0x3E, rng.randrange(256), 0xE0, 0x01,     # LDH (SB),n
             0x3E, 0x81, 0xE0, 0x02]                    # LDH (SC),$81: start, internal clock
    if rng.random() < 0.3:
        start += [0xAF, 0xE0, 0x04]                     # reset DIV mid-transfer
    if wait == "flag":
        loop = [0xF0, 0x80, 0xA7, 0x28, 0xFB]           # LDH A,($80); AND A; JR Z
    elif wait == "halt":
        loop = [0x76, 0x00]                             # HALT; NOP
    else:
        loop = [0xF0, 0x02, 0xCB, 0x7F, 0x20, 0xFA]     # LDH A,(SC); BIT 7,A; JR NZ
    after = [0xAF, 0xE0, 0x80,
             0xFA, 0x00, 0xC1, 0x3C, 0xEA, 0x00, 0xC1,  # count the transfers
             0xF0, 0x01, 0xEA, 0x01, 0xC1,              # last SB
             0xC3, 0x00, 0x02]
    code = start + loop + after
    rom[0x200:0x200 + len(code)] = bytes(code)
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x0150
    return cpu, rng, wait


def _exact_serial(cpu):
    """0.9.8's handling: during a transfer, every M-cycle through the exact
    timer path, and no budget, horizon or HALT skip."""
    update, budget, horizon, halt = (cpu._update_timers, cpu._sync_budget,
                                     cpu._poll_horizon, cpu._halt_skip)
    cpu._update_timers = lambda m: cpu._update_timers_exact(m) if cpu._serial_bits else update(m)
    cpu._sync_budget = lambda: 0 if cpu._serial_bits else budget()
    cpu._poll_horizon = lambda wake=False: 0 if cpu._serial_bits else horizon(wake)
    cpu._halt_skip = lambda deadline: 1 if cpu._serial_bits else halt(deadline)


@pytest.mark.parametrize("seed", range(60))
def test_serial_batch_gives_the_same_state_as_exact(seed):
    a, rng, wait = _serial_program(seed)
    b, _, _ = _serial_program(seed)
    _exact_serial(b)
    end = 0
    for _ in range(20):
        end += rng.choice([1, 4, 100, 512, 1234, 4096, FRAME // 3])
        a.run_until_cycle(end)
        b.run_until_cycle(end)
        assert _state(a) == _state(b), (seed, end)
    if wait == "sc":                    # a busy wait on SC always sees the end
        assert a.memory._data[0xC100] >= 2, "transfers completed"


@pytest.mark.parametrize("seed", range(80))
def test_serial_in_the_timer_fast_path(seed):
    """_update_timers with a transfer running against the M-cycle loop."""
    rng = random.Random(seed)
    pair = []
    for _ in range(2):
        mem = Memory()
        mem.load_rom(bytes(0x8000))
        cpu = CPU(mem)
        pair.append(cpu)
    counter = rng.randrange(0, 0x10000, 4)
    bits = rng.randint(1, 8)
    sb, tac, tima = rng.randrange(256), rng.choice([0, 4, 5, 6, 7]), rng.randrange(200)
    cycles = rng.choice([1, 2, 63, 127, 128, 129, 300, 1024, 2000])
    for cpu in pair:
        d = cpu.memory._data
        cpu._system_counter, cpu._serial_bits = counter, bits
        d[0xFF01], d[0xFF02], d[0xFF07], d[0xFF05], d[0xFF0F] = sb, 0x81, tac, tima, 0
    pair[0]._update_timers(cycles)
    pair[1]._update_timers_exact(cycles)
    a, b = pair
    assert (a._system_counter, a._serial_bits, bytes(a.memory._data[0xFF00:0xFF10])) == \
           (b._system_counter, b._serial_bits, bytes(b.memory._data[0xFF00:0xFF10]))


def test_a_serial_transfer_no_longer_forces_the_exact_path():
    a, _, _ = next(p for p in map(_serial_program, range(100)) if p[2] == "sc")
    calls = [0]
    exact = a._update_timers_exact

    def counting(m):
        calls[0] += m
        exact(m)
    a._update_timers_exact = counting
    a.memory._data[0xFF07] = 0
    a.run_until_cycle(4 * FRAME)
    assert a.memory._data[0xC100] > 10
    assert calls[0] < FRAME // 4 // 10
