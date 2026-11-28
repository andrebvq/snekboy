"""Hardware registers explained in words, for the debugger."""
from src.debugger.disasm import peek

_INTS = ("VBlank", "STAT", "Timer", "Serial", "Joypad")
_MODES = ("HBlank", "VBlank", "OAM search", "pixel transfer")
_RATES = ("4096 Hz", "262144 Hz", "65536 Hz", "16384 Hz")


def _ints(v):
    names = [n for i, n in enumerate(_INTS) if v >> i & 1]
    return ", ".join(names) if names else "none"


def _shades(v):
    return " ".join(str(v >> (2 * i) & 3) for i in range(4))


def decode_io(memory):
    """[(name, value, explanation)] for the registers that matter most."""
    r = lambda a: peek(memory, a)
    lcdc, stat, tac, p1, sc = r(0xFF40), r(0xFF41), r(0xFF07), r(0xFF00), r(0xFF02)
    rows = [
        ("LCDC", lcdc, "LCD {} | BG {} | tiles {} | BG map {} | window {} (map {}) | sprites {} {}".format(
            "on" if lcdc & 0x80 else "OFF", "on" if lcdc & 1 else "off",
            "8000" if lcdc & 0x10 else "8800", "9C00" if lcdc & 8 else "9800",
            "on" if lcdc & 0x20 else "off", "9C00" if lcdc & 0x40 else "9800",
            "on" if lcdc & 2 else "off", "8x16" if lcdc & 4 else "8x8")),
        ("STAT", stat, "mode {} ({}) | LY=LYC {} | interrupts: {}".format(
            stat & 3, _MODES[stat & 3], "yes" if stat & 4 else "no",
            ", ".join(n for b, n in ((0x40, "LYC"), (0x20, "OAM"), (0x10, "VBlank"), (0x08, "HBlank"))
                      if stat & b) or "none")),
        ("LY", r(0xFF44), f"line {r(0xFF44)}{' (VBlank)' if r(0xFF44) >= 144 else ''} | LYC {r(0xFF45)}"),
        ("SCX", r(0xFF43), f"scroll X {r(0xFF43)}, Y {r(0xFF42)} | window X {r(0xFF4B) - 7}, Y {r(0xFF4A)}"),
        ("BGP", r(0xFF47), f"shades for colours 0-3: {_shades(r(0xFF47))} | OBP0 {_shades(r(0xFF48))} | OBP1 {_shades(r(0xFF49))}"),
        ("TAC", tac, "timer {} | {} | DIV ${:02X} | TIMA ${:02X} | TMA ${:02X}".format(
            "on" if tac & 4 else "off", _RATES[tac & 3], r(0xFF04), r(0xFF05), r(0xFF06))),
        ("IE", r(0xFFFF), "enabled: " + _ints(r(0xFFFF))),
        ("IF", r(0xFF0F), "requested: " + _ints(r(0xFF0F))),
        ("P1", p1, "reading {} | pressed lines: {}".format(
            " + ".join(n for b, n in ((0x10, "d-pad"), (0x20, "buttons")) if not p1 & b) or "nothing",
            "".join("x" if not p1 & (1 << i) else "." for i in range(3, -1, -1)))),
        ("SC", sc, "serial {} | {} clock | SB ${:02X}".format(
            "transferring" if sc & 0x80 else "idle", "internal" if sc & 1 else "external", r(0xFF01))),
    ]
    return rows
