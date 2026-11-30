"""
Dot-by-dot drawing of one line, for lines whose display registers change
while the line is being drawn (mid-line raster effects).

The PPU normally draws a whole line at once when pixel transfer (mode 3)
starts. That is exact as long as no register the drawing depends on changes
before the line ends. When a program changes one (SCX, SCY, LCDC, a palette,
WX) during mode 3, the PPU creates a LineDrawer for that line, which replays
the line from the start of mode 3 one dot at a time, up to the moment of the
write, using the old value; the write then lands and the drawer continues
with the new one when the next write, or the end of mode 3, asks it to.

The model is the DMG's pixel pipeline (Pan Docs, "Rendering", "Pixel FIFO";
Mealybug Tearoom test notes):

- A background fetcher makes 8 pixels in 6 dots: the tile number (stage B,
  reading the map with SCX, SCY and the LCDC map bits), then the two bytes of
  the tile's row (stages 0 and 1, each reading SCY and the LCDC tile-data bit
  again). It hands them over when the background FIFO is empty.
- One pixel leaves the FIFO per dot. The first tile of a line is fetched and
  thrown away; then the low 3 bits of SCX, read when the first real tile is
  fetched, drop that many pixels.
- When the next pixel is where a sprite starts, output waits for the fetcher
  to finish its tile, then 6 dots more while the sprite's row is fetched; its
  pixels go where no earlier sprite has a visible pixel.
- When the next pixel is at WX - 7 (window enabled, WY reached this frame),
  the FIFO is cleared and the fetcher starts over on the window, 6 dots. A
  window switched off mid-line is left at the next tile fetch.
- Palettes and the background enable bit are applied as each pixel leaves.
"""

from .ppu import TILE_ROW, palette_table


# Registers the drawer follows, and the dot (from the PPU's position at the
# start of the CPU's write M-cycle) at which a write reaches it.
WRITE_DOT = {0xFF40: 0, 0xFF42: 0, 0xFF43: 0, 0xFF47: 0, 0xFF48: 0, 0xFF49: 0, 0xFF4B: 1}
# LCDC bits read by the fetcher; the others are read as pixels leave.
LCDC_FETCH_BITS = 0x7B


def write_transition(address, old, new):
    """The value the PPU sees during the dot a write takes. The fetcher still
    sees the old value (it reads one dot ahead of the pixels leaving); a
    palette reads old | new on the DMG."""
    if address == 0xFF40:
        return (old & LCDC_FETCH_BITS) | (new & ~LCDC_FETCH_BITS & 0xFF)
    if 0xFF47 <= address <= 0xFF49:
        return old | new
    return old

FETCH_DOTS = 6      # B, 0, 1: two dots each
# A sprite stalls output 6 + max(0, 5 - k) dots, k its position in the
# background tile (Pan Docs, "Mode 3 length"): the dot it is found, the wait
# for the fetcher to reach the last dot of its tile, then 5 more.
OBJ_DOTS = 5
# Dots before the end of a sprite fetch at which its two row bytes are read
OBJ_LO_AT = 3
OBJ_HI_AT = 1

# First dot the drawer runs, relative to the start of pixel transfer (fitted)
DRAW_START = 2
# Dots after mode 3 ends (as STAT shows it) in which the last pixels still leave
DRAW_TAIL = 8


class LineDrawer:
    def __init__(self, ppu, ly, sprites, window_line):
        self.d = ppu.memory._data
        self.ly = ly
        self.row = ppu.screen_buffer[ly]
        self.wy_hit = ppu._wy_hit
        self.dot = ppu._mode3_start + DRAW_START  # next dot to run
        self.pos = -8                   # screen x of the next pixel out (the first tile is thrown away)
        self.fifo = []                  # background colour numbers waiting to leave
        # fetcher
        self.fstep = 0                  # dots into the current fetch (FETCH_DOTS = ready)
        self.fx = 0                     # tile counter across the line
        self.first = True               # the thrown-away first fetch
        self.tile = 0
        self.lo = 0
        self.hi = 0
        self.window = False             # fetching the window
        self.wx_triggered = False       # the window has started (until WIN_EN goes off)
        # window line counter: used, and advanced at each activation
        self.wline = window_line
        self.win_used = False
        # sprites: (x, OAM address) sorted by x then OAM order; next one to check
        self.sprites = sprites
        self.si = 0
        self.obj = {}                   # screen x -> (colour, attributes)
        self.obj_wait = False           # waiting for the fetcher before a sprite fetch
        self.obj_dots = 0               # dots left in a sprite fetch
        self.obj_addr = 0
        self.obj_lo = 0
        self.obj_hi = 0
        self.done = False
        # During the dot an LCDC write takes, the sprite search already sees
        # the new value (set here), while the rest still reads the old bits
        self.lcdc_now = None

    # --- the background / window fetcher ---------------------------------------

    def _row_address(self, lcdc):
        """Address of the current tile's row: tile-data bit and (background)
        SCY are read again at each of stages 0 and 1."""
        if self.window:
            line = self.wline & 7
        else:
            line = (self.ly + self.d[0xFF42]) & 7
        t = self.tile
        if lcdc & 0x10:
            return 0x8000 + t * 16 + line * 2
        return 0x9000 + ((t ^ 0x80) - 0x80) * 16 + line * 2

    def _fetch_tick(self):
        d = self.d
        f = self.fstep
        if f < FETCH_DOTS:
            lcdc = d[0xFF40]
            if f == 0:
                if self.window and not lcdc & 0x20:
                    self.window = False         # switched off: background from this tile
                if self.window:
                    base = 0x9C00 if lcdc & 0x40 else 0x9800
                    self.tile = d[base + ((self.wline >> 3) & 31) * 32 + (self.fx & 31)]
                else:
                    scx = d[0xFF43]
                    if self.drop_pending:
                        # SCX's low bits, read at the first real fetch: that
                        # many more pixels are thrown away before x = 0
                        self.pos -= scx & 7
                        self.drop_pending = False
                    base = 0x9C00 if lcdc & 0x08 else 0x9800
                    y = (self.ly + d[0xFF42]) & 0xFF
                    self.tile = d[base + (y >> 3) * 32 + (((scx >> 3) + self.fx) & 31)]
            elif f == 2:
                self.lo = d[self._row_address(lcdc)]
            elif f == 4:
                self.hi = d[self._row_address(lcdc) + 1]
            self.fstep = f + 1
        if self.fstep == FETCH_DOTS and not self.fifo:
            self.fifo = list(TILE_ROW[(self.lo << 8) | self.hi])
            self.fstep = 0
            if self.first:
                self.first = False
                self.drop_pending = True
            else:
                self.fx += 1

    drop_pending = False

    # --- one dot ---------------------------------------------------------------

    def _tick(self):
        d = self.d
        if self.obj_dots:
            n = self.obj_dots
            if n == OBJ_LO_AT:
                self.obj_lo = self.d[self._obj_row_address()]
            elif n == OBJ_HI_AT:
                self.obj_hi = self.d[self._obj_row_address() + 1]
            self.obj_dots = n - 1
            if n == 1:
                self._merge_sprite()
            return
        self._fetch_tick()
        obj_on = (d[0xFF40] if self.lcdc_now is None else self.lcdc_now) & 0x02
        if self.obj_wait:
            if not obj_on:
                self.obj_wait = False   # sprites switched off: the fetch is dropped
                return
            if self.fstep >= FETCH_DOTS - 1:
                self.obj_wait = False
                self.obj_dots = OBJ_DOTS
            return
        if not self.fifo:
            return
        pos = self.pos
        lcdc = d[0xFF40]
        if not lcdc & 0x20:
            self.wx_triggered = False   # off: a later match starts the window afresh
        elif not self.wx_triggered and self.wy_hit and pos == d[0xFF4B] - 7:
            self.wx_triggered = True
            self.window = True
            if self.win_used:
                self.wline += 1
            self.win_used = True
            self.fifo = []
            self.fx = 0
            self.fstep = 0
            return
        if (self.wx_triggered and self.window and self.fstep == 0 and self.fx >= 2
                and pos == d[0xFF4B] - 7):
            # WX matched again while the window shows, as the fetcher is about
            # to read a window tile number: one pixel of colour 0 is inserted
            self._put(pos, 0, lcdc)
            self.pos = pos + 1
            return
        sprites = self.sprites
        if self.si < len(sprites) and obj_on:
            x, addr = sprites[self.si]
            if x == pos + 8:
                self.si += 1
                self.obj_addr = addr
                if self.fstep >= FETCH_DOTS - 1:
                    self.obj_dots = OBJ_DOTS
                else:
                    self.obj_wait = True
                return
        while self.si < len(sprites) and sprites[self.si][0] < pos + 8:
            self.si += 1                # passed while sprites were off
        c = self.fifo.pop(0)
        if 0 <= pos:
            self._put(pos, c, lcdc)
        self.pos = pos + 1

    def _put(self, pos, c, lcdc):
        """Colour pixel `pos`: background/window colour c, or a sprite's."""
        d = self.d
        bg_on = lcdc & 0x01
        if not bg_on:
            c = 0                       # background and window blank: white
        o = self.obj.get(pos)
        if o is not None and lcdc & 0x02 and not (o[1] & 0x80 and c):
            self.row[pos] = palette_table(d[0xFF49] if o[1] & 0x10 else d[0xFF48])[o[0]]
        else:
            self.row[pos] = palette_table(d[0xFF47])[c] if bg_on else 0
        if pos == 159:
            self.done = True

    def _obj_row_address(self):
        """Address of the sprite's row; the size bit is read for each byte."""
        d = self.d
        addr = self.obj_addr
        height = 16 if d[0xFF40] & 0x04 else 8
        tile = d[addr + 2]
        line = (self.ly - (d[addr] - 16)) & 15
        if d[addr + 3] & 0x40:
            line = height - 1 - line
        if height == 16:
            tile = (tile & 0xFE) | ((line >> 3) & 1)
        return 0x8000 + tile * 16 + (line & 7) * 2

    def _merge_sprite(self):
        d = self.d
        addr = self.obj_addr
        flags = d[addr + 3]
        pixels = TILE_ROW[(self.obj_lo << 8) | self.obj_hi]
        if flags & 0x20:
            pixels = pixels[::-1]
        x0 = d[addr + 1] - 8
        obj = self.obj
        for k in range(8):
            c = pixels[k]
            if c and x0 + k not in obj:
                obj[x0 + k] = (c, flags)

    # --- driving ---------------------------------------------------------------

    def run_to(self, dot):
        """Run the dots before `dot` (a dot of the line)."""
        while self.dot < dot and not self.done:
            self._tick()
            self.dot += 1

    def finish(self):
        """Draw the rest of the line; return the window line counter after it."""
        limit = self.dot + 456
        while not self.done and self.dot < limit:
            self._tick()
            self.dot += 1
        return self.wline + 1 if self.win_used else self.wline
