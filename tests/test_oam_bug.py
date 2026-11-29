"""The DMG OAM corruption bug, checked against Pan Docs "OAM Corruption Bug".

Formulas: a word-level reference written from the page, on random OAM.
Timing: which row the PPU reads in each M-cycle of mode 2.
Causes: which corruptions each instruction triggers, in which M-cycles."""
import random

import pytest

import src.cpu as cpu_module
from src.cpu import CPU
from src.memory import Memory
from src.ppu import corrupt_oam, OAM_WRITE, OAM_READ, OAM_READ_INC

W, R, RI = OAM_WRITE, OAM_READ, OAM_READ_INC


# --- the formulas ------------------------------------------------------------------

def _words(d):
    """OAM as 20 rows of 4 little-endian 16-bit words."""
    return [[d[0xFE00 + r * 8 + 2 * w] | (d[0xFE00 + r * 8 + 2 * w + 1] << 8) for w in range(4)]
            for r in range(20)]


def _reference(rows, row, kind):
    """Pan Docs, word by word."""
    rows = [list(r) for r in rows]
    if row == 0:
        return rows
    if kind == RI:
        if 4 <= row < 19:
            a, b, c, d = rows[row - 2][0], rows[row - 1][0], rows[row][0], rows[row - 1][2]
            rows[row - 1][0] = (b & (a | c | d)) | (a & c & d)
            rows[row] = list(rows[row - 1])
            rows[row - 2] = list(rows[row - 1])
        kind = R
    a, b, c = rows[row][0], rows[row - 1][0], rows[row - 1][2]
    rows[row][0] = (((a ^ c) & (b ^ c)) ^ c) if kind == W else (b | (a & c))
    rows[row][1:] = rows[row - 1][1:]
    return rows


@pytest.mark.parametrize("seed", range(40))
def test_corruption_formulas(seed):
    rng = random.Random(seed)
    for row in range(20):
        for kind in (W, R, RI):
            d = bytearray(0x10000)
            for a in range(0xFE00, 0xFEA0):
                d[a] = rng.randrange(256)
            before = _words(d)
            corrupt_oam(d, row, kind)
            assert _words(d) == _reference(before, row, kind), (row, kind)


def test_first_row_never_changes():
    d = bytearray(range(256)) * 256
    before = bytes(d)
    for kind in (W, R, RI):
        corrupt_oam(d, 0, kind)
    assert bytes(d) == before


# --- the row being read ---------------------------------------------------------------

def _cpu(program, ly=10, dot=8):
    """A CPU about to run `program` at 0x0150, with the PPU on line ly at dot
    `dot` of its OAM scan."""
    rom = bytearray(0x8000)
    rom[0x150:0x150 + len(program)] = bytes(program)
    rom[0x150 + len(program):0x152 + len(program)] = bytes([0x18, 0xFE])     # JR -2
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x150
    d = mem._data
    d[0xFF40] = 0x91
    cpu.run_until_cycle(4)                  # LCD on and synced
    p = cpu.ppu
    p.ly, p.cycle_counter, p._first_line = ly, dot, False
    p._phase = p.current_mode = p.MODE_OAM_SEARCH
    d[0xFF44] = ly
    cpu.registers._pc = 0x150
    return cpu


def test_scan_row_by_dot():
    cpu = _cpu([])
    p = cpu.ppu
    rows = []
    for dot in range(0, 80, 4):
        p.cycle_counter = dot
        rows.append(p.oam_scan_row())
    assert rows == list(range(1, 20)) + [None]
    p.cycle_counter = 8
    p._first_line = True
    assert p.oam_scan_row() is None                     # no OAM scan on the first line after LCD on
    p._first_line = False
    p._phase = p.MODE_VBLANK
    assert p.oam_scan_row() is None
    p._phase = p.MODE_PIXEL_TRANSFER
    assert p.oam_scan_row() is None


# --- causes ------------------------------------------------------------------------------

def _record(monkeypatch):
    calls = []
    real = cpu_module.corrupt_oam
    monkeypatch.setattr(cpu_module, "corrupt_oam", lambda d, row, kind: (calls.append((row, kind)), real(d, row, kind)))
    return calls


# Instruction, registers, expected (row, kind) list. The instruction starts at
# dot 8 of the scan: its M-cycles 1, 2, 3... read rows 3, 4, 5...
CASES = {
    "INC BC": ([0x03], dict(b=0xFE, c=0x10), [(4, W)]),
    "INC DE": ([0x13], dict(d=0xFE, e=0x10), [(4, W)]),
    "INC HL": ([0x23], dict(h=0xFE, l=0x10), [(4, W)]),
    "INC SP": ([0x33], dict(sp=0xFE10), [(4, W)]),
    "DEC BC": ([0x0B], dict(b=0xFE, c=0x10), [(4, W)]),
    "DEC DE": ([0x1B], dict(d=0xFE, e=0x10), [(4, W)]),
    "DEC HL": ([0x2B], dict(h=0xFE, l=0x10), [(4, W)]),
    "DEC SP": ([0x3B], dict(sp=0xFE10), [(4, W)]),
    "LD A,(HL+)": ([0x2A], dict(h=0xFE, l=0x10), [(4, RI)]),
    "LD A,(HL-)": ([0x3A], dict(h=0xFE, l=0x10), [(4, RI)]),
    "LD (HL+),A": ([0x22], dict(h=0xFE, l=0x10), [(4, W)]),
    "LD (HL-),A": ([0x32], dict(h=0xFE, l=0x10), [(4, W)]),
    "LD A,(HL)": ([0x7E], dict(h=0xFE, l=0x10), [(4, R)]),
    "LD (HL),A": ([0x77], dict(h=0xFE, l=0x10), [(4, W)]),
    "PUSH BC": ([0xC5], dict(sp=0xFE20), [(4, W), (5, W), (6, W)]),
    "POP BC": ([0xC1], dict(sp=0xFE20), [(4, RI), (5, R)]),
    "CALL nn": ([0xCD, 0x00, 0x02], dict(sp=0xFE20), [(6, W), (7, W), (8, W)]),
    "RST 38": ([0xFF], dict(sp=0xFE20), [(4, W), (5, W), (6, W)]),
    "RET": ([0xC9], dict(sp=0xFE20), [(4, RI), (5, R)]),
    "RETI": ([0xD9], dict(sp=0xFE20), [(4, RI), (5, R)]),
    "RET Z (taken)": ([0xC8], dict(sp=0xFE20, f=0x80), [(5, RI), (6, R)]),
    # Not causes: 16-bit additions, 8-bit increments, pairs outside FE00-FEFF
    "ADD HL,BC": ([0x09], dict(h=0xFE, l=0x10, b=0, c=1), []),
    "LD HL,SP+1": ([0xF8, 0x01], dict(sp=0xFE10), []),
    "ADD SP,1": ([0xE8, 0x01], dict(sp=0xFE10), []),
    "INC E": ([0x1C], dict(d=0xFE, e=0x10), []),
    "INC DE at FEF0": ([0x13], dict(d=0xFE, e=0xF0), [(4, W)]),     # FEA0-FEFF counts too
    "INC DE at FF00": ([0x13], dict(d=0xFF, e=0x00), []),
    "INC DE at FDFF": ([0x13], dict(d=0xFD, e=0xFF), []),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_instruction_causes(name, monkeypatch):
    program, regs, expected = CASES[name]
    cpu = _cpu(program)
    for k, v in regs.items():
        if k == "f":
            cpu.registers.flags.f = v
        else:
            setattr(cpu.registers, "_" + k, v)
    calls = _record(monkeypatch)
    cpu.step()
    assert calls == expected


def test_interrupt_dispatch_counts_as_a_push(monkeypatch):
    cpu = _cpu([0x00])
    cpu.registers._sp = 0xFE20
    cpu.ime = True
    d = cpu.memory._data
    d[0xFFFF], d[0xFF0F] = 0x04, 0x04       # timer interrupt pending
    calls = _record(monkeypatch)
    cpu.step()
    assert [k for _, k in calls] == [W, W, W]
    rows = [r for r, _ in calls]
    assert rows == list(range(rows[0], rows[0] + 3))


def test_nothing_outside_mode_2(monkeypatch):
    cpu = _cpu([0x13])
    cpu.registers._d, cpu.registers._e = 0xFE, 0x10
    p = cpu.ppu
    p._phase = p.current_mode = p.MODE_HBLANK
    p.cycle_counter = 300
    before = bytes(cpu.memory._data[0xFE00:0xFEA0])
    cpu.step()
    assert bytes(cpu.memory._data[0xFE00:0xFEA0]) == before


def test_frame_loop_triggers_it_too(monkeypatch):
    """The inline frame loop runs the same handlers as step()."""
    cpu = _cpu([0x13])
    cpu.registers._d, cpu.registers._e = 0xFE, 0x10
    calls = _record(monkeypatch)
    cpu.run_until_cycle(cpu.total_cycles + 8)
    assert calls == [(4, W)]
