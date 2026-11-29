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


def _program(seed):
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
    setup = [
        0x3E, rng.randrange(0x20) | rng.choice([0, 0x01, 0x02, 0x04, 0x07]), 0xE0, 0xFF,   # IE
        0x3E, rng.choice([0x00, 0x08, 0x10, 0x20, 0x40, 0x48, 0x78]), 0xE0, 0x41,          # STAT sources
        0x3E, rng.choice([0, 1, 153, 200, rng.randrange(154)]), 0xE0, 0x45,               # LYC
        0x3E, rng.choice([0, 4, 5, 6, 7]), 0xE0, 0x07,                                     # TAC
        0x3E, rng.randrange(256), 0xE0, 0x06,                                              # TMA
        0xAF, 0xE0, 0x0F,                                                                  # IF = 0
        0xFB if rng.random() < 0.85 else 0xF3,                                             # EI / DI
        0xC3, 0x00, 0x02,                                                                  # JP $0200
    ]
    rom[0x150:0x150 + len(setup)] = bytes(setup)
    loop = LOOPS[kind]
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
    [0xF0, 0x44, 0xFE, 0x90, 0x20, 0xFA],          # LDH A,(LY): I/O, changes on its own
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
