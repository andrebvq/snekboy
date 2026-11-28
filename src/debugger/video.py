"""Video memory decoded for the debugger: tiles, background maps, sprites.

Pure functions on the memory array, no window code. Pixels are colour numbers
0-3 (before the palette), one byte each, row by row.
"""
from src.ppu import TILE_ROW

TILES = 384                     # 0x8000-0x97FF, 16 bytes each


class TileCache:
    """Decoded tiles, kept until their 16 bytes change. Each tile is 8 rows
    of 8 colour numbers, as bytes."""

    def __init__(self):
        self._raw = [None] * TILES
        self._rows = [None] * TILES

    def rows(self, d, tile: int):
        base = 0x8000 + tile * 16
        raw = bytes(d[base:base + 16])
        if raw != self._raw[tile]:
            self._raw[tile] = raw
            self._rows[tile] = [bytes(TILE_ROW[(raw[i] << 8) | raw[i + 1]]) for i in range(0, 16, 2)]
        return self._rows[tile]


def tile_index(tile_num: int, signed: bool) -> int:
    """Tile number from a map entry -> index 0-383 in VRAM.
    Signed addressing (LCDC bit 4 = 0) counts from 0x9000."""
    return 256 + ((tile_num ^ 0x80) - 0x80) if signed else tile_num


def tile_sheet(d, cache: TileCache, columns: int = 16) -> bytes:
    """All 384 tiles in a grid `columns` wide: (columns*8) x (384/columns*8) pixels."""
    width = columns * 8
    out = bytearray(width * (TILES // columns) * 8)
    for t in range(TILES):
        x, y = (t % columns) * 8, (t // columns) * 8
        for r, row in enumerate(cache.rows(d, t)):
            p = (y + r) * width + x
            out[p:p + 8] = row
    return bytes(out)


def map_pixels(d, cache: TileCache, base: int, signed: bool) -> bytes:
    """The 256x256 background map at base (0x9800 or 0x9C00)."""
    out = bytearray(256 * 256)
    for ty in range(32):
        for tx in range(32):
            rows = cache.rows(d, tile_index(d[base + ty * 32 + tx], signed))
            p = ty * 8 * 256 + tx * 8
            for r in range(8):
                out[p + r * 256:p + r * 256 + 8] = rows[r]
    return bytes(out)


def sprite_pixels(d, cache: TileCache, tile: int, flags: int, tall: bool) -> bytes:
    """One sprite as 8 x (8 or 16) colour numbers, with its flips applied."""
    tiles = (tile & 0xFE, tile | 1) if tall else (tile,)
    rows = [row for t in tiles for row in cache.rows(d, t)]
    if flags & 0x40:
        rows = rows[::-1]
    if flags & 0x20:
        rows = [row[::-1] for row in rows]
    return b"".join(rows)


def sprites(d):
    """The 40 OAM entries: dicts with index, x, y (screen position, raw - 8 /
    raw - 16), tile, flags, visible (any pixel on screen) and dropped (on at
    least one line where 10 earlier sprites already filled the line)."""
    tall = bool(d[0xFF40] & 0x04)
    height = 16 if tall else 8
    out = []
    for i in range(40):
        a = 0xFE00 + i * 4
        y, x = d[a] - 16, d[a + 1] - 8
        out.append({"index": i, "x": x, "y": y, "tile": d[a + 2], "flags": d[a + 3],
                    "visible": -8 < x < 160 and -height < y < 144, "dropped": False})
    for line in range(144):
        on = [s for s in out if s["y"] <= line < s["y"] + height]
        for s in on[10:]:               # the PPU takes the first 10 in OAM order
            s["dropped"] = True
    return out
