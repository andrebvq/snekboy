"""Memory bank controllers, checked against Pan Docs "MBCs"."""

from src.cartridge import MBC3, make_cartridge
from src.memory import Memory


def _rom(kind, banks, ram_code=0x00):
    """ROM where the first byte of every 16 KB bank holds its bank number."""
    rom = bytearray(banks * 0x4000)
    for b in range(banks):
        rom[b * 0x4000] = b & 0xFF
        rom[b * 0x4000 + 1] = b >> 8
    rom[0x147], rom[0x149] = kind, ram_code
    return bytes(rom)


def _mem(rom):
    mem = Memory()
    mem.load_rom(rom)
    mem.write_byte(0xFF50, 0x01)          # unmap the boot ROM, as at the end of boot
    return mem


def _bank_at_4000(mem):
    return mem.read_byte(0x4000) | (mem.read_byte(0x4001) << 8)


def test_header_selects_mapper():
    assert make_cartridge(_rom(0x00, 2)).name == "ROM only"
    assert make_cartridge(_rom(0x03, 4, 0x03)).name == "MBC1"
    assert make_cartridge(_rom(0x06, 4)).name == "MBC2"
    assert make_cartridge(_rom(0x10, 4, 0x03)).name == "MBC3"
    assert make_cartridge(_rom(0x1B, 4, 0x03)).name == "MBC5"


def test_ram_type_with_size_zero_gets_8kb():
    assert len(make_cartridge(_rom(0x02, 2, 0x00)).ram) == 0x2000
    assert len(make_cartridge(_rom(0x01, 2, 0x00)).ram) == 0     # MBC1 without RAM


def test_mbc1_rom_banking():
    mem = _mem(_rom(0x01, 128))           # 2 MB
    assert _bank_at_4000(mem) == 1
    mem.write_byte(0x2000, 0x05)
    assert _bank_at_4000(mem) == 5
    mem.write_byte(0x2000, 0x00)          # 0 selects bank 1
    assert _bank_at_4000(mem) == 1
    mem.write_byte(0x2000, 0x01)
    mem.write_byte(0x4000, 0x02)          # upper bits -> bank 0x41
    assert _bank_at_4000(mem) == 0x41
    assert mem.read_byte(0x0000) == 0     # mode 0: bank 0 fixed
    mem.write_byte(0x6000, 0x01)          # mode 1: upper bits also move 0x0000
    assert mem.read_byte(0x0000) == 0x40


def test_mbc1_bank_number_wraps_to_rom_size():
    mem = _mem(_rom(0x01, 4))             # 64 KB = 4 banks
    mem.write_byte(0x2000, 0x07)
    assert _bank_at_4000(mem) == 3


def test_mbc1_ram_enable_and_banks():
    mem = _mem(_rom(0x03, 4, 0x03))       # 32 KB RAM
    mem.write_byte(0xA000, 0x12)
    assert mem.read_byte(0xA000) == 0xFF  # disabled: writes ignored, reads 0xFF
    mem.write_byte(0x0000, 0x0A)
    mem.write_byte(0xA000, 0x12)
    assert mem.read_byte(0xA000) == 0x12
    mem.write_byte(0x6000, 0x01)
    mem.write_byte(0x4000, 0x02)          # RAM bank 2
    assert mem.read_byte(0xA000) == 0x00   # fresh bank is empty
    mem.write_byte(0xA000, 0x34)
    mem.write_byte(0x4000, 0x00)
    assert mem.read_byte(0xA000) == 0x12
    mem.write_byte(0x0000, 0x00)
    assert mem.read_byte(0xA000) == 0xFF


def test_mbc2_rom_bank_and_nibble_ram():
    mem = _mem(_rom(0x06, 16))
    mem.write_byte(0x2100, 0x03)          # address bit 8 set: ROM bank
    assert _bank_at_4000(mem) == 3
    mem.write_byte(0x0000, 0x0A)          # bit 8 clear: RAM enable
    mem.write_byte(0xA005, 0xAB)
    assert mem.read_byte(0xA005) == 0xFB  # only 4 bits stored, upper read as 1
    assert mem.read_byte(0xA205) == 0xFB  # 512 bytes, mirrored


def test_mbc3_rom_bank_7_bits():
    mem = _mem(_rom(0x13, 128, 0x03))
    mem.write_byte(0x2000, 0x45)
    assert _bank_at_4000(mem) == 0x45
    mem.write_byte(0x2000, 0x00)
    assert _bank_at_4000(mem) == 1


def test_mbc3_rtc_latch():
    now = [1000.0]
    cart = MBC3(_rom(0x10, 4, 0x03), 0x8000, battery=True, rtc=True, clock=lambda: now[0])
    cart.write_rom(0x0000, 0x0A)
    now[0] += 3 * 86400 + 2 * 3600 + 5 * 60 + 7
    cart.write_rom(0x6000, 0x00)
    cart.write_rom(0x6000, 0x01)          # latch
    regs = []
    for reg in range(0x08, 0x0D):
        cart.write_rom(0x4000, reg)
        regs.append(cart.read_ram(0xA000))
    assert regs == [7, 5, 2, 3, 0]
    now[0] += 60
    cart.write_rom(0x4000, 0x08)
    assert cart.read_ram(0xA000) == 7     # latched value doesn't move


def test_mbc5_bank_zero_and_ninth_bit():
    mem = _mem(_rom(0x19, 512))           # 8 MB
    mem.write_byte(0x2000, 0x00)
    assert _bank_at_4000(mem) == 0        # MBC5 allows bank 0 here
    mem.write_byte(0x2000, 0x23)
    mem.write_byte(0x3000, 0x01)
    assert _bank_at_4000(mem) == 0x123


def test_battery_ram_round_trip(tmp_path):
    rom = _rom(0x03, 4, 0x02)
    mem = _mem(rom)
    mem.write_byte(0x0000, 0x0A)
    mem.write_byte(0xA123, 0x5A)
    path = str(tmp_path / "game.sav")
    mem.cartridge.save(path)
    mem2 = _mem(rom)
    mem2.cartridge.load(path)
    mem2.write_byte(0x0000, 0x0A)
    assert mem2.read_byte(0xA123) == 0x5A


# --- MBC1 multicart (MBC1M): Pan Docs "MBC1", 1 MiB multi-game compilation carts ---

LOGO = bytes(range(0x30, 0x60))             # any 48 bytes: only equality with bank 0 matters


def _multicart(logo_in_bank_10=True, banks=64):
    rom = bytearray(_rom(0x01, banks))
    rom[0x104:0x134] = LOGO
    if logo_in_bank_10:
        rom[0x40000 + 0x104:0x40000 + 0x134] = LOGO
    return bytes(rom)


def _bank_at_0000(mem):
    return mem.read_byte(0x0000) | (mem.read_byte(0x0001) << 8)


def test_multicart_detected_by_second_header():
    assert make_cartridge(_multicart()).name == "MBC1 multicart"
    assert make_cartridge(_multicart(logo_in_bank_10=False)).name == "MBC1"
    assert make_cartridge(_multicart(banks=128)).name == "MBC1"       # only 1 MB carts
    partial = bytearray(_multicart())
    partial[0x40000 + 0x133] ^= 0xFF                                 # last logo byte differs
    assert make_cartridge(bytes(partial)).name == "MBC1"


def test_multicart_banking():
    """The 2-bit register selects bits 4-5, bit 4 of the 5-bit register is
    ignored, and bank 0 of a game still maps to its bank 1 at 4000."""
    for bank2 in range(4):
        for bank1 in range(32):
            for mode in (0, 1):
                mem = _mem(_multicart())
                mem.write_byte(0x6000, mode)
                mem.write_byte(0x4000, bank2)
                mem.write_byte(0x2000, bank1)
                low = (bank1 & 0x0F) if bank1 else 1           # 00 -> 01 uses all 5 bits
                assert _bank_at_4000(mem) == (bank2 << 4) | low, (bank2, bank1, mode)
                assert _bank_at_0000(mem) == ((bank2 << 4) if mode else 0), (bank2, bank1, mode)


def test_ordinary_1mb_mbc1_unchanged():
    mem = _mem(_multicart(logo_in_bank_10=False))
    mem.write_byte(0x4000, 1)
    mem.write_byte(0x2000, 0x13)
    assert _bank_at_4000(mem) == 0x33


# --- 1.0.1: saves that survive crashes, MBC3 register numbers with nothing behind them ---

def test_mbc3_unmapped_clock_registers_leave_ram_alone():
    """MBC3 0x4000 values 0x0D-0x0F select no clock register: reads give 0xFF
    and writes change nothing, rather than reaching a RAM bank."""
    cart = MBC3(_rom(0x10, 4, 0x03), 0x8000, battery=True, rtc=True, clock=lambda: 0.0)
    cart.write_rom(0x0000, 0x0A)
    for bank in range(4):
        cart.write_rom(0x4000, bank)
        cart.write_ram(0xA000, 0x40 + bank)
    for reg in (0x0D, 0x0E, 0x0F):
        cart.write_rom(0x4000, reg)
        assert cart.read_ram(0xA000) == 0xFF
        cart.write_ram(0xA000, 0x99)
    assert [cart.ram[b * 0x2000] for b in range(4)] == [0x40, 0x41, 0x42, 0x43]


def test_save_replaces_the_old_file_only_when_complete(tmp_path, monkeypatch):
    """A save that fails part-way (a crash, a full disk) leaves the previous
    .sav as it was, and no temporary file behind after a good save."""
    import os
    rom = _rom(0x03, 4, 0x02)
    mem = _mem(rom)
    mem.write_byte(0x0000, 0x0A)
    mem.write_byte(0xA000, 0x11)
    path = str(tmp_path / "game.sav")
    mem.cartridge.save(path)
    assert os.listdir(tmp_path) == ["game.sav"]
    mem.write_byte(0xA000, 0x22)

    def crash(*args):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", crash)
    try:
        mem.cartridge.save(path)
    except OSError:
        pass
    assert open(path, "rb").read()[0] == 0x11


def test_unreadable_clock_file_is_ignored(tmp_path):
    """A damaged .rtc (valid JSON of the wrong shape, or not JSON) must not stop
    the game from loading; the clock keeps its state."""
    path = tmp_path / "game.sav"
    for text in ("{}", "null", "[1, 2]", '{"halt": 0, "carry": 0, "seconds": "x", "time": 0}', "not json"):
        (tmp_path / "game.rtc").write_text(text)
        cart = MBC3(_rom(0x10, 4, 0x03), 0x8000, battery=True, rtc=True, clock=lambda: 50.0)
        cart.load(str(path))
        assert cart._rtc_seconds == 0 and cart._ref_time == 50.0


def test_clock_file_path_uses_the_real_extension(tmp_path):
    cart = MBC3(_rom(0x10, 4, 0x03), 0x8000, battery=True, rtc=True, clock=lambda: 50.0)
    cart.save(str(tmp_path / "game.save"))
    assert (tmp_path / "game.rtc").exists()
