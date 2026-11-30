"""Line drawing with bytes (0.9.6) against the list-based drawing of 0.9.5,
kept here as the reference: same screen, same background colour numbers,
same drawing time, on random video memory and registers."""
import random

import pytest

from src.memory import Memory
from src.ppu import PPU, TILE_ROW


class ReferencePPU(PPU):
    """0.9.5's line drawing, with one rule changed in 0.9.12: with the
    background off (LCDC bit 0) the window still starts, blank, and its line
    counter advances."""

    def _tile_line_pixels(self, d, map_row, first_col, tiles, signed, tile_line):
        pixels = []
        line_offset = tile_line * 2
        for i in range(tiles):
            tile_num = d[map_row + ((first_col + i) & 31)]
            if signed:
                addr = 0x9000 + ((tile_num ^ 0x80) - 0x80) * 16 + line_offset
            else:
                addr = 0x8000 + tile_num * 16 + line_offset
            pixels.extend(TILE_ROW[(d[addr] << 8) | d[addr + 1]])
        return pixels

    def _render_background_scanline(self, ly, lcdc):
        row = self.screen_buffer[ly]
        if not (lcdc & 0x01):
            row[:] = [0] * self.SCREEN_WIDTH
            self._bg_index = [0] * self.SCREEN_WIDTH
            return
        d = self.memory._data
        scy, scx, bgp = d[0xFF42], d[0xFF43], d[0xFF47]
        palette = [(bgp >> (i * 2)) & 0x03 for i in range(4)]
        tile_map_base = 0x9C00 if (lcdc & 0x08) else 0x9800
        signed = not (lcdc & 0x10)
        y_pos = (ly + scy) & 0xFF
        map_row = tile_map_base + (y_pos >> 3) * 32
        pixels = self._tile_line_pixels(d, map_row, scx >> 3, 21, signed, y_pos & 7)
        fine_x = scx & 7
        index = pixels[fine_x:fine_x + self.SCREEN_WIDTH]
        self._bg_index = index
        row[:] = [palette[c] for c in index]

    def _render_window_scanline(self, ly, lcdc):
        d = self.memory._data
        wx = d[0xFF4B]
        if not self._wy_hit or wx > 166:
            return False
        tile_map_base = 0x9C00 if (lcdc & 0x40) else 0x9800
        signed = not (lcdc & 0x10)
        window_y = self._window_line
        self._window_line += 1
        if not lcdc & 0x01:
            return True
        x_start = max(0, wx - 7)
        skip = x_start - (wx - 7)
        width = self.SCREEN_WIDTH - x_start
        bgp = d[0xFF47]
        palette = [(bgp >> (i * 2)) & 0x03 for i in range(4)]
        map_row = tile_map_base + (window_y >> 3) * 32
        pixels = self._tile_line_pixels(d, map_row, 0, (skip + width + 7) >> 3, signed, window_y & 7)
        pixels = pixels[skip:skip + width]
        self.screen_buffer[ly][x_start:] = [palette[c] for c in pixels]
        self._bg_index[x_start:] = pixels
        return True

    def _render_sprites_scanline(self, ly, lcdc, scx=0):
        height = 16 if (lcdc & 0x04) else 8
        d = self.memory._data
        found = []
        for addr in range(0xFE00, 0xFEA0, 4):
            top = d[addr] - 16
            if top <= ly < top + height:
                found.append((d[addr + 1], addr))
                if len(found) == 10:
                    break
        if not found:
            return 0
        found.sort()
        penalty = 0
        tiles_seen = set()
        for x_raw, _ in found:
            if x_raw < 168:
                pos = x_raw + (scx & 7)
                tile = pos >> 3
                penalty += 6
                if tile not in tiles_seen:
                    tiles_seen.add(tile)
                    penalty += max(0, 5 - (pos & 7))
        row = self.screen_buffer[ly]
        bg = self._bg_index
        taken = [False] * self.SCREEN_WIDTH
        for x_raw, addr in found:
            x0 = x_raw - 8
            if x0 <= -8 or x0 >= self.SCREEN_WIDTH:
                continue
            tile = d[addr + 2]
            flags = d[addr + 3]
            line = ly - (d[addr] - 16)
            if flags & 0x40:
                line = height - 1 - line
            if height == 16:
                tile = (tile & 0xFE) | (line >> 3)
                line &= 7
            tile_addr = 0x8000 + tile * 16 + line * 2
            pixels = TILE_ROW[(d[tile_addr] << 8) | d[tile_addr + 1]]
            if flags & 0x20:
                pixels = pixels[::-1]
            palette = d[0xFF49] if flags & 0x10 else d[0xFF48]
            behind = flags & 0x80
            for k in range(8):
                x = x0 + k
                if 0 <= x < self.SCREEN_WIDTH and not taken[x]:
                    c = pixels[k]
                    if c:
                        taken[x] = True
                        if not (behind and bg[x]):
                            row[x] = (palette >> (c * 2)) & 0x03
        return max(0, penalty - 3)


def _random_memory(rng):
    mem = Memory()
    d = mem._data
    for a in range(0x8000, 0xA000):
        d[a] = rng.randrange(256)
    for a in range(0xFE00, 0xFEA0, 4):
        # Crowd some lines so the 10-sprite limit and overlaps happen
        d[a] = rng.choice([rng.randrange(256), 16 + 40, 16 + 41, 16 + 100])
        d[a + 1] = rng.choice([rng.randrange(256), 0, 4, 8, 160, 164, 167, 168])
        d[a + 2], d[a + 3] = rng.randrange(256), rng.randrange(256)
    d[0xFF40] = 0x80 | rng.randrange(0x80)
    for r in (0xFF42, 0xFF43, 0xFF47, 0xFF48, 0xFF49):
        d[r] = rng.randrange(256)
    d[0xFF4A] = rng.randrange(150)
    d[0xFF4B] = rng.choice([0, 3, 7, 8, 100, 166, 167, rng.randrange(256)])
    return mem


@pytest.mark.parametrize("seed", range(30))
def test_lines_match_the_reference(seed):
    rng = random.Random(seed)
    mem = _random_memory(rng)
    new, ref = PPU(mem), ReferencePPU(mem)
    for frame, ly in ((f, ly) for f in range(3) for ly in range(144)):
        if ly == 0:                                  # several frames: the sprite table is reused
            for p in (new, ref):
                p._wy_hit, p._window_line = False, 0
        if ly == mem._data[0xFF4A]:
            new._wy_hit = ref._wy_hit = True
        if rng.random() < 0.1:                       # registers changed between lines
            mem._data[rng.choice([0xFF40, 0xFF43, 0xFF47, 0xFF48, 0xFF4B])] = rng.randrange(256)
            mem._data[0xFF40] |= 0x80
        if rng.random() < 0.1:                       # OAM changed between lines (0.9.9 caches the scan)
            mem._data[rng.randrange(0xFE00, 0xFEA0)] = rng.choice([rng.randrange(256), ly + 16, ly + 17])
        if rng.random() < 0.1:                       # tile data or map changed between lines
            mem._data[rng.randrange(0x8000, 0xA000)] = rng.randrange(256)
        a, b = new._render_scanline(ly), ref._render_scanline(ly)
        assert a == b, (seed, ly)
        assert list(new.screen_buffer[ly]) == list(ref.screen_buffer[ly]), (seed, ly)
        assert list(new._bg_index) == list(ref._bg_index), (seed, ly)
        assert new._window_line == ref._window_line
