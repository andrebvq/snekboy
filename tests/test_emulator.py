"""The application loop: whatever stops it, the battery save is written."""
import os

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pytest

from src.emulator import Emulator


def _battery_rom(tmp_path):
    rom = bytearray(0x8000)
    rom[0x0100:0x0104] = bytes([0x00, 0xC3, 0x50, 0x01])    # NOP; JP 0x0150
    rom[0x0150:0x0153] = bytes([0xC3, 0x50, 0x01])          # JP 0x0150
    rom[0x147], rom[0x149] = 0x03, 0x02                     # MBC1+RAM+BATTERY, 8 KB
    path = tmp_path / "game.gb"
    path.write_bytes(bytes(rom))
    return str(path)


@pytest.mark.parametrize("stop", [KeyboardInterrupt, RuntimeError])
def test_save_is_written_however_the_loop_ends(tmp_path, stop):
    emu = Emulator(_battery_rom(tmp_path), enable_tracing=False, sound=False)
    mem = emu.cpu.memory
    mem.write_byte(0x0000, 0x0A)
    mem.write_byte(0xA000, 0x5A)

    def interrupted(target):
        raise stop("stopped")
    emu.cpu.run_until_cycle = interrupted
    try:
        emu.run()
    except stop:
        pass
    assert (tmp_path / "game.sav").read_bytes()[0] == 0x5A


def test_command_line_flags_in_any_order():
    from src.emulator import parse_args
    a = parse_args(["--no-sound", "game.gb"])
    assert a.rom == "game.gb" and a.no_sound and not a.trace
    a = parse_args(["game.gb", "--trace"])
    assert a.trace
    assert not parse_args(["game.gb", "--no-trace"]).trace     # old flag still accepted
    assert parse_args([]).rom is None
    with pytest.raises(SystemExit):
        parse_args(["game.gb", "--trace", "--no-trace"])


def test_tracing_is_off_unless_asked_for():
    emu = Emulator(sound=False)
    assert not emu.enable_tracing
