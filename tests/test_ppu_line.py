"""Mid-line raster effects (0.9.12): the dot-by-dot line drawer in
src/ppu_line.py against the whole-line renderer, and the behaviour of
register writes made while a line is being drawn."""
import random
import types

import pytest

from src.memory import Memory
from src.ppu import PPU, LINE0_DELAY
from src.ppu_line import LineDrawer, WRITE_DOT, DRAW_START, write_transition


def _random_line(rnd):
    mem = Memory()
    ppu = PPU(mem)
    d = mem._data
    for a in range(0x8000, 0xA000):
        d[a] = rnd.randrange(256)
    for a in range(0xFE00, 0xFEA0):
        d[a] = rnd.randrange(256)
    for i in range(40):                             # sprites near and on screen
        d[0xFE00 + 4 * i] = rnd.randrange(0, 170)
        d[0xFE01 + 4 * i] = rnd.choice([rnd.randrange(0, 176), 0, 1, 7, 8, 167, 168])
    d[0xFF40] = 0x80 | rnd.randrange(128)
    for r in (0xFF42, 0xFF43, 0xFF47, 0xFF48, 0xFF49):
        d[r] = rnd.randrange(256)
    d[0xFF4B] = rnd.choice([rnd.randrange(0, 7), rnd.randrange(7, 167), rnd.randrange(167, 256)])
    ppu._wy_hit = rnd.random() < 0.7
    ppu._window_line = rnd.randrange(144)
    return mem, ppu, rnd.randrange(144)


@pytest.mark.parametrize("seed", range(150))
def test_drawer_without_writes_matches_the_whole_line_renderer(seed):
    """With no register change, drawing dot by dot gives the same line and
    window line counter as drawing it at once: sprites (10 per line, X 0-7
    and 160-168), the window (WX below 7, off screen), fine scroll, LCDC bits."""
    mem, ppu, ly = _random_line(random.Random(seed))
    d = mem._data
    start = ppu._window_line
    ppu._render_scanline(ly)
    fast, fast_window = list(ppu.screen_buffer[ly]), ppu._window_line
    ppu.screen_buffer[ly][:] = [9] * 160
    lcdc = d[0xFF40]
    drawer = LineDrawer(ppu, ly, ppu._sprite_lines(d, 16 if lcdc & 4 else 8)[ly], start)
    assert drawer.finish() == fast_window
    assert list(ppu.screen_buffer[ly]) == fast


def _plain_line(lcdc=0x91, scx=0):
    """Line 10, tile data: every tile row all colour 3, map all tile 0."""
    mem = Memory()
    ppu = PPU(mem)
    d = mem._data
    for a in range(0x8000, 0x8010):
        d[a] = 0xFF
    for a in range(0x9800, 0x9C00):
        d[a] = 0
    d[0xFF40], d[0xFF43] = lcdc, scx
    d[0xFF47] = 0xFC                    # colour 3 -> shade 3
    ppu._wy_hit = False
    mem._cpu = types.SimpleNamespace(ppu=ppu)   # register writes reach this PPU
    return mem, ppu


def _pixel_times(ppu, ly=10):
    """Dot at which each screen pixel leaves the drawer."""
    drawer = LineDrawer(ppu, ly, [], 0)
    times = {}
    while not drawer.done:
        before = drawer.pos
        drawer._tick()
        if drawer.pos != before and 0 <= before < 160:
            times[before] = drawer.dot
        drawer.dot += 1
    return times


@pytest.mark.parametrize("scx", [0, 3, 7])
def test_line_length_is_172_dots_plus_fine_scroll(scx):
    """The drawer's pixels: one per dot, the last one 172 + SCX % 8 dots
    after the drawer's first dot (which is DRAW_START after STAT shows mode 3)."""
    mem, ppu = _plain_line(scx=scx)
    times = _pixel_times(ppu)
    assert sorted(times) == list(range(160))
    assert all(times[x + 1] == times[x] + 1 for x in range(159))
    assert times[159] == ppu._mode3_start + DRAW_START + 172 + (scx & 7)


@pytest.mark.parametrize("k", range(8))
def test_a_sprite_stalls_6_dots_plus_its_wait_for_the_fetcher(k):
    """Pan Docs, "Mode 3 length": 6 + max(0, 5 - k) dots, k the sprite's
    position in its background tile (SCX 0)."""
    mem, ppu = _plain_line(lcdc=0x93)
    base = _pixel_times(ppu)[159]
    d = mem._data
    x = 16 + k                          # screen x 8 + k: in the second tile
    d[0xFE00], d[0xFE01], d[0xFE02], d[0xFE03] = 10 + 16, x, 0, 0
    drawer = LineDrawer(ppu, 10, [(x, 0xFE00)], 0)
    drawer.finish()
    assert drawer.dot - 1 - base == 6 + max(0, 5 - k)


def _write_during_drawing(ppu, mem, ly, at, address, value):
    """Run the PPU of line ly to dot `at`, then make the write as the CPU does."""
    ppu.ly = ly
    ppu.cycle_counter = 0
    ppu._phase = ppu.current_mode = ppu.MODE_OAM_SEARCH
    ppu._mode3_start = 80
    ppu._lcd_on = True
    ppu.step(at)
    mem.write_byte(address, value)


def test_a_palette_write_changes_the_line_from_that_pixel_on():
    mem, ppu = _plain_line()
    times = _pixel_times(ppu)
    _write_during_drawing(ppu, mem, 10, 150, 0xFF47, 0x00)     # colour 3 -> white
    ppu.step(456 - 150)
    row = ppu.screen_buffer[10]
    first_white = row.index(0)
    assert row[:first_white] == [3] * first_white and row[first_white:] == [0] * (160 - first_white)
    # the pixel leaving at the write's dot still reads old | new (DMG), white after it
    dot = 150 + WRITE_DOT[0xFF47]
    assert times[first_white - 1] == dot


def test_dmg_palette_write_reads_old_or_new_for_one_dot():
    assert write_transition(0xFF47, 0x1B, 0xE4) == 0x1B | 0xE4
    assert write_transition(0xFF43, 5, 9) == 5                 # the fetcher still sees the old value
    assert write_transition(0xFF40, 0x91, 0x93) == 0x93 & ~0x7B | 0x91 & 0x7B


def test_scx_written_mid_line_moves_the_tiles_fetched_after_it():
    mem, ppu = _plain_line()
    d = mem._data
    for col in range(32):
        d[0x9800 + 32 + col] = col & 1        # line 10 is map row 1: tiles 0,1,0,1...
    for a in range(0x8010, 0x8020):
        d[a] = 0x00                           # tile 1 is colour 0
    _write_during_drawing(ppu, mem, 10, 150, 0xFF43, 8)      # one tile to the left
    ppu.step(456 - 150)
    row = ppu.screen_buffer[10]
    # 8-pixel blocks alternate 3/0; after the write the phase flips once
    blocks = [row[x] for x in range(0, 160, 8)]
    flips = [i for i in range(1, 20) if blocks[i] == blocks[i - 1]]
    assert len(flips) == 1 and 0 < flips[0] < 19


def test_no_drawer_when_the_value_does_not_change_or_outside_drawing():
    mem, ppu = _plain_line()
    _write_during_drawing(ppu, mem, 10, 150, 0xFF47, 0xFC)     # same value
    assert ppu._drawer is None
    _write_during_drawing(ppu, mem, 11, 40, 0xFF47, 0x00)      # mode 2
    assert ppu._drawer is None
    _write_during_drawing(ppu, mem, 12, 150, 0xFF47, 0xE4)
    assert ppu._drawer is not None
    ppu.step(456 - 150)
    assert ppu._drawer is None                                  # finished at the end of the line


def test_line_zero_draws_4_dots_earlier():
    assert LINE0_DELAY == -4


def test_boot_leaves_the_logo_in_video_memory():
    """The DMG boot ROM's logo: tiles 1-24 from the header, the registered
    mark as tile 25, at 0x9904-0x990F, 0x9910 and 0x9924-0x992F."""
    mem = Memory()
    d = mem._data
    d[0x0104:0x0134] = bytes(range(0xA0, 0xD0))
    mem.simulate_boot_rom()
    first = d[0x0104]                                   # 0xA0: nibbles A, 0
    assert d[0x8010] == d[0x8012] == 0b11001100         # A = 1010 -> 11 00 11 00
    assert d[0x8014] == d[0x8016] == 0
    assert d[0x8011] == 0                               # second bit plane untouched
    assert [d[0x8190 + 2 * i] for i in range(8)] == [0x3C, 0x42, 0xB9, 0xA5, 0xB9, 0xA5, 0x42, 0x3C]
    assert list(d[0x9904:0x9910]) == list(range(1, 13))
    assert d[0x9910] == 0x19
    assert list(d[0x9924:0x9930]) == list(range(13, 25))
    assert first == 0xA0


def _sprite_line(x):
    """Plain line 10 with sprites on and one sprite (tile 0, colour 3, OBP0
    white) at OAM X `x`."""
    mem, ppu = _plain_line(lcdc=0x93)
    d = mem._data
    d[0xFF48] = 0x00                                  # sprite colour 3 -> white
    d[0xFE00], d[0xFE01], d[0xFE02], d[0xFE03] = 10 + 16, x, 0, 0
    return mem, ppu, LineDrawer(ppu, 10, [(x, 0xFE00)], 0)


def test_sprites_switched_off_hide_a_fetched_sprite():
    """A sprite already fetched is not shown if sprites are off as its
    pixels leave (LCDC bit 1 is read at output)."""
    mem, ppu, drawer = _sprite_line(24)               # screen x 16-23
    while not drawer.obj:
        drawer._tick()
        drawer.dot += 1
    mem._data[0xFF40] = 0x91
    drawer.finish()
    assert ppu.screen_buffer[10][16:24] == [3] * 8    # background, not the white sprite


def test_sprites_switched_off_while_a_sprite_waits_drop_its_fetch():
    mem, ppu, base_drawer = _sprite_line(16)
    base_drawer.sprites = []
    base_drawer.finish()
    base = base_drawer.dot
    mem, ppu, drawer = _sprite_line(16)               # k = 0: waits for the fetcher
    while not drawer.obj_wait:
        drawer._tick()
        drawer.dot += 1
    mem._data[0xFF40] = 0x91
    drawer.finish()
    assert drawer.dot - base < 6                      # no 6-dot sprite fetch
    assert not drawer.obj


@pytest.mark.parametrize("address", [0x8004, 0x9833])     # line 10: tile row 2, map row 1
def test_hblank_video_memory_write_does_not_reach_the_line_already_drawn(address):
    """A line drawn dot by dot (a palette write in mode 3) is finished by its
    end on hardware: tile data or map written in HBlank, while the drawer is
    still behind, must not change the pixels after the palette write."""
    mem, ppu = _plain_line()
    d = mem._data
    for a in range(0x8010, 0x8020):
        d[a] = 0x00                     # tile 1: colour 0
    _write_during_drawing(ppu, mem, 10, 100, 0xFF47, 0x40)    # colour 3 -> shade 1
    ppu.step(300 - 100)                 # HBlank, the drawer still at dot ~100
    assert ppu._phase == ppu.MODE_HBLANK
    mem.write_byte(address, 0x00 if address < 0x9800 else 0x01)
    ppu.step(456 - 300)
    row = ppu.screen_buffer[10]
    first = row.index(1)
    assert row[:first] == [3] * first and row[first:] == [1] * (160 - first)
