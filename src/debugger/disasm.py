"""Disassembler and side-effect-free memory reads for the debugger."""
import re

from src.memory import _IO_READ_MASK
from src.opcodes import OPCODES

# Names of the hardware registers, used in operands such as LDH A,(STAT)
IO_NAMES = {
    0xFF00: "P1", 0xFF01: "SB", 0xFF02: "SC", 0xFF04: "DIV", 0xFF05: "TIMA",
    0xFF06: "TMA", 0xFF07: "TAC", 0xFF0F: "IF", 0xFF40: "LCDC", 0xFF41: "STAT",
    0xFF42: "SCY", 0xFF43: "SCX", 0xFF44: "LY", 0xFF45: "LYC", 0xFF46: "DMA",
    0xFF47: "BGP", 0xFF48: "OBP0", 0xFF49: "OBP1", 0xFF4A: "WY", 0xFF4B: "WX",
    0xFF50: "BOOT", 0xFFFF: "IE",
}
for _a in range(0xFF10, 0xFF27):
    IO_NAMES.setdefault(_a, f"NR{(_a - 0xFF10) // 5 + 1}{(_a - 0xFF10) % 5}")
for _a, _n in ((0xFF24, "NR50"), (0xFF25, "NR51"), (0xFF26, "NR52")):
    IO_NAMES[_a] = _n

_R8 = ["B", "C", "D", "E", "H", "L", "(HL)", "A"]
_ROT = ["RLC", "RRC", "RL", "RR", "SLA", "SRA", "SWAP", "SRL"]
# CB opcodes follow a fixed pattern: 2 bits of group, 3 of operation/bit, 3 of register
CB_NAMES = [
    (f"{_ROT[(cb >> 3) & 7]} {_R8[cb & 7]}" if cb < 0x40 else
     f"{('BIT', 'RES', 'SET')[(cb >> 6) - 1]} {(cb >> 3) & 7},{_R8[cb & 7]}")
    for cb in range(256)
]


def addr_name(a: int) -> str:
    """$FF41 -> STAT; other addresses as $XXXX."""
    return IO_NAMES.get(a, f"${a:04X}")


def peek(memory, a: int) -> int:
    """Read a byte the way the CPU would see it, but without side effects:
    no tracer counts, no PPU access locks, no bus timing."""
    a &= 0xFFFF
    d = memory._data
    if a < 0x8000:
        if a < 0x100 and memory.boot_rom_enabled and memory.cartridge_data:
            return memory.cartridge_data[a]
        return d[a]
    if 0xA000 <= a < 0xC000 and memory.cartridge:
        return memory.cartridge.read_ram(a)
    if 0xE000 <= a < 0xFE00:
        return d[a - 0x2000]
    if a == 0xFF00:
        return memory.joypad.read_p1()
    if 0xFF00 <= a < 0xFF80:
        return d[a] | _IO_READ_MASK[a - 0xFF00]        # unused bits read 1
    return d[a]


def disassemble(read, addr: int):
    """Decode the instruction at addr. read(a) returns a byte.
    Returns (length, text)."""
    op = read(addr)
    if op == 0xCB:
        return 2, CB_NAMES[read((addr + 1) & 0xFFFF)]
    if op not in OPCODES:
        return 1, f"DB ${op:02X}   ; illegal opcode"
    name, length = OPCODES[op][0], OPCODES[op][1]
    if name.startswith("RST"):
        return 1, f"RST ${name[4:6]}"
    if op == 0x10:
        return 2, "STOP"
    if length == 3:
        nn = read((addr + 1) & 0xFFFF) | (read((addr + 2) & 0xFFFF) << 8)
        return 3, name.replace("nn", addr_name(nn) if nn >= 0xFF00 else f"${nn:04X}")
    if length == 2:
        n = read((addr + 1) & 0xFFFF)
        e = n - 256 if n > 127 else n
        if name.startswith("JR"):
            return 2, re.sub(r"\bn\b", f"${(addr + 2 + e) & 0xFFFF:04X}", name)
        if name.startswith("LDH"):
            return 2, name.replace("(n)", f"({addr_name(0xFF00 + n)})")
        if "SP" in name:                                # ADD SP,e / LD HL,SP+e
            return 2, name.replace("+n", f"{e:+d}").replace(",n", f",{e:+d}")
        return 2, re.sub(r"\bn\b", f"${n:02X}", name)
    return 1, name
