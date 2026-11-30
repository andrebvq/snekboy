"""
Game Boy APU (audio processing unit), DMG.

Four channels: two square waves (1 with a frequency sweep), a wave channel
playing 32 4-bit samples from wave RAM, and a noise channel driven by a
15-bit (or 7-bit) linear-feedback shift register. Every register, the frame
sequencer and the DMG's wave RAM access rules are emulated, and all four
channels are heard.

How it runs (see the Developer's Logbook, "Sound, step by step"):

- The state changes only at register writes and frame-sequencer ticks. Both
  are applied at the exact T-cycle they happen, so what the CPU reads back
  (NR52's channel bits) is exact.
- The frame sequencer ticks 512 times a second, on each falling edge of bit
  12 of the CPU's 16-bit system counter (bit 4 of DIV). The CPU counts those
  edges in its timer code and calls tick(); a DIV write that clears the bit
  is an edge too.
- Between events every channel's output is a fixed function of time: a
  value held until the next "edge", then one step of a repeating pattern
  per period (8 duty steps, 32 wave samples, the 32,767 or 127 states of
  the noise register). So the samples for a stretch are only computed when
  the stretch ends (render), and only when an audio output wants them
  (`rendering`).

Sources: Pan Docs, "Audio" and "Audio Registers"; the gbdev wiki, "Gameboy
sound hardware"; Blargg's dmg_sound test ROMs and their source.
"""
from array import array
from bisect import bisect_right
from operator import add

CLOCK = 4194304                 # T-cycles per second
SAMPLE_RATE = 48000

# Square duty patterns, 8 steps each (Pan Docs: 12.5%, 25%, 50%, 75%)
DUTY = ((0, 0, 0, 0, 0, 0, 0, 1),
        (1, 0, 0, 0, 0, 0, 0, 1),
        (1, 0, 0, 0, 0, 1, 1, 1),
        (0, 1, 1, 1, 1, 1, 1, 0))

# Output scale: 4 channels x level 15 x master volume 8 = 480 at most
SCALE = 64

# Noise divisors (NR43 bits 0-2): the register clocks every divisor << shift
NOISE_DIVISOR = (8, 16, 32, 48, 64, 80, 96, 112)


def _prefix(levels):
    """Running sums: out[i] = levels[0] + ... + levels[i-1]."""
    out = [0] * (len(levels) + 1)
    for i, v in enumerate(levels):
        out[i + 1] = out[i] + v
    return out


def _lfsr_cycle(state, width7):
    """The states of the noise register from `state` until it repeats.
    One clock: x = bit 0 XOR bit 1; shift right; x goes into bit 14 (and
    bit 6 in 7-bit mode). The channel outputs high while bit 0 is 0."""
    states, s = [], state
    while True:
        states.append(s)
        x = (s ^ (s >> 1)) & 1
        s = (s >> 1) | (x << 14)
        if width7:
            s = (s & ~0x40) | (x << 6)
            s &= 0x7F
        if s == state:
            return states


# Square: the 8 levels of each duty pattern, +1 high and -1 low, and their sums
DUTY_LEVELS = [[1 if b else -1 for b in d] for d in DUTY]
DUTY_PREFIX = [_prefix(w) for w in DUTY_LEVELS]

# Noise, 15-bit mode: from 0x7FFF the register runs through all 32,767
# non-zero states. 7-bit mode: bits 0-6 run through 127 states on their own.
NOISE15 = _lfsr_cycle(0x7FFF, False)
NOISE15_INDEX = [0] * 0x8000
for _i, _s in enumerate(NOISE15):
    NOISE15_INDEX[_s] = _i
NOISE15_LEVELS = [-1 if s & 1 else 1 for s in NOISE15]
NOISE15_PREFIX = _prefix(NOISE15_LEVELS)
NOISE7 = _lfsr_cycle(0x7F, True)
NOISE7_INDEX = [0] * 0x80
for _i, _s in enumerate(NOISE7):
    NOISE7_INDEX[_s] = _i
NOISE7_LEVELS = [-1 if s & 1 else 1 for s in NOISE7]
NOISE7_PREFIX = _prefix(NOISE7_LEVELS)


class Channel:
    """State shared by all four channels: on/off, DAC, length counter."""

    def __init__(self, length_max):
        self.length_max = length_max    # 64, or 256 for the wave channel
        self.enabled = False            # NR52 bit: playing
        self.dac = False                # the channel's DAC is powered
        self.length = 0                 # length counter: counts down to 0
        self.length_on = False          # NRx4 bit 6
        self.freq = 0                   # 11-bit frequency (squares, wave)
        self.next_edge = 0              # T-cycle of the next step of the pattern


class Enveloped(Channel):
    """A channel with a volume envelope (NRx2): squares and noise."""

    def __init__(self):
        super().__init__(64)
        self.vol = 0                    # current volume, 0-15
        self.env_initial = 0
        self.env_add = False
        self.env_period = 0
        self.env_timer = 0


class Square(Enveloped):
    def __init__(self):
        super().__init__()
        self.duty = 0
        self.pos = 0                    # duty step 0-7
        # Sweep (channel 1 only)
        self.sweep_period = 0
        self.sweep_negate = False
        self.sweep_shift = 0
        self.sweep_timer = 0
        self.sweep_on = False
        self.shadow = 0
        self.negate_used = False

    def period(self):
        return (2048 - self.freq) * 4   # T-cycles per duty step

    def catch_up(self, t):
        """Advance the duty step to time t with the current period."""
        if t >= self.next_edge:
            period = (2048 - self.freq) * 4
            n = (t - self.next_edge) // period + 1
            self.pos = (self.pos + n) & 7
            self.next_edge += n * period


class Wave(Channel):
    """Channel 3: 32 4-bit samples from wave RAM, high nibble first. At each
    edge the position advances and the byte holding the new sample is read
    into a buffer; the output is the buffered byte's nibble for the position."""

    def __init__(self, ram):
        super().__init__(256)
        self.ram = ram                  # the memory array; samples at FF30-FF3F
        self.shift = 4                  # NR32: 4 silent, 0 full, 1 half, 2 quarter
        self.pos = 0                    # sample 0-31
        self.buffer = 0                 # the byte read at the last edge
        self.last_read = -1             # T-cycle of the last edge (a wave RAM read)

    def period(self):
        return (2048 - self.freq) * 2   # T-cycles per sample

    def catch_up(self, t):
        if t >= self.next_edge:
            period = (2048 - self.freq) * 2
            n = (t - self.next_edge) // period + 1
            self.pos = (self.pos + n) & 31
            self.last_read = self.next_edge + (n - 1) * period
            self.next_edge += n * period
            self.buffer = self.ram[0xFF30 + (self.pos >> 1)]


class Noise(Enveloped):
    """Channel 4: a 15-bit linear-feedback shift register, clocked every
    divisor << shift T-cycles (never for shift 14 or 15)."""

    def __init__(self):
        super().__init__()
        self.divisor_code = 0           # NR43 bits 0-2
        self.shift = 0                  # NR43 bits 4-7
        self.width7 = False
        self.lfsr = 0x7FFF

    def period(self):
        """T-cycles per clock of the register; 0 for no clocks."""
        return NOISE_DIVISOR[self.divisor_code] << self.shift if self.shift < 14 else 0

    def catch_up(self, t):
        period = self.period()
        if not period or t < self.next_edge:
            return
        n = (t - self.next_edge) // period + 1
        self.next_edge += n * period
        self.lfsr = self.advance(self.lfsr, n, self.width7)

    @staticmethod
    def advance(s, n, width7):
        """The register after n clocks, with the cycle tables."""
        if not width7:
            return NOISE15[(NOISE15_INDEX[s] + n) % 32767] if s else 0
        if n > 8:
            # Bits 0-6 follow the 127-state cycle on their own; the other
            # bits are all overwritten within 8 clocks, so jump the low bits
            # to 8 clocks before the end and run those 8 for real
            low = s & 0x7F
            if low:
                low = NOISE7[(NOISE7_INDEX[low] + n - 8) % 127]
            s, n = low, 8
        for _ in range(n):
            x = (s ^ (s >> 1)) & 1
            s = (s >> 1) | (x << 14)
            s = (s & ~0x40) | (x << 6)
        return s


# DMG wave timing, in T-cycles (fitted to Blargg's dmg_sound 09, 10 and 12;
# see the Developer's Logbook, "Sound, step by step"):
WAVE_TRIGGER_DELAY = 6      # the first sample read comes one period + this after a trigger
WAVE_ACCESS_OFFSET = 0      # the CPU reaches wave RAM only between this many
WAVE_ACCESS_WINDOW = 2      # and this many more T-cycles after a sample read
WAVE_CORRUPT_LEAD = 1       # a retrigger 1 or 2 T-cycles before a sample read corrupts wave RAM


class APU:
    def __init__(self, memory):
        self.memory = memory
        self.t = 0                      # T-cycles; advanced by the CPU's timer code
        self.power = True
        self.step = 0                   # next frame-sequencer step, 0-7
        self.ch1, self.ch2 = Square(), Square()
        self.ch3, self.ch4 = Wave(memory._data), Noise()
        self.channels = (self.ch1, self.ch2, self.ch3, self.ch4)
        # Output
        self.rendering = False          # compute samples (an audio output is attached)
        self.cycles_per_sample = CLOCK / SAMPLE_RATE
        self.filter = True              # average each sample's interval (see _square_values)
        self.next_sample = 0.0          # T-cycle of the next sample
        self.samples = array("h")       # interleaved left, right
        self._wave_key = None           # (wave RAM, volume shift) of the cached levels
        self._wave_levels = None

    # --- boot and power --------------------------------------------------------

    def post_boot(self):
        """State the boot ROM leaves: power on, channel 1 on (its DAC on from
        NR12 = F3) after the start-up sound, at volume 0."""
        self.power = True
        c = self.ch1
        c.enabled = c.dac = True
        c.duty, c.env_initial, c.env_period = 2, 15, 3
        c.freq = 0x7C1 & 0x7FF
        self._status()

    def _power_off(self):
        d = self.memory._data
        for a in range(0xFF10, 0xFF26):
            d[a] = 0
        for c in self.channels:
            c.enabled = c.dac = c.length_on = False      # length counters keep their value (DMG)
            c.freq = 0
        for c in (self.ch1, self.ch2, self.ch4):
            c.vol = c.env_initial = c.env_period = c.env_timer = 0
            c.env_add = False
        self.ch1.duty = self.ch2.duty = 0
        self.ch3.shift = 4
        n = self.ch4
        n.divisor_code = n.shift = 0
        n.width7 = False
        c = self.ch1
        c.sweep_period = c.sweep_shift = c.sweep_timer = c.shadow = 0
        c.sweep_negate = c.sweep_on = c.negate_used = False
        self.power = False

    def _power_on(self):
        self.power = True
        self.step = 0                   # the next step is 0
        for c in (self.ch1, self.ch2):
            c.pos = 0
            c.next_edge = self.t + c.period()
        self.ch3.pos = 0
        self.ch3.buffer = 0

    def _status(self):
        d = self.memory._data
        v = 0x80 if self.power else 0
        for i, c in enumerate(self.channels):
            if c.enabled:
                v |= 1 << i
        d[0xFF26] = v

    # --- frame sequencer -------------------------------------------------------

    def tick(self, t):
        """One frame-sequencer step at T-cycle t: length on even steps, sweep on
        2 and 6, envelope on 7."""
        if not self.power:
            return
        if self.rendering:
            self.render(t)
        s = self.step
        self.step = (s + 1) & 7
        if not s & 1:
            for c in self.channels:
                if c.length_on and c.length:
                    c.length -= 1
                    if not c.length:
                        if c is self.ch3:
                            c.catch_up(t)       # its position stops here
                        c.enabled = False
        if s == 2 or s == 6:
            self._sweep_clock(t)
        if s == 7:
            for c in (self.ch1, self.ch2, self.ch4):
                if c.env_period:
                    c.env_timer -= 1
                    if c.env_timer <= 0:
                        c.env_timer = c.env_period
                        if c.env_add:
                            if c.vol < 15:
                                c.vol += 1
                        elif c.vol:
                            c.vol -= 1
        self._status()

    def ticks(self, t0, counter, n):
        """n falling edges of counter bit 12 in a batch that started at T-cycle
        t0 with the system counter at `counter`: the k-th is where the counter
        reaches the k-th multiple of 0x2000 after it."""
        base = ((counter >> 13) + 1) << 13
        for k in range(n):
            self.tick(t0 + base + (k << 13) - counter)

    def _sweep_calc(self):
        c = self.ch1
        delta = c.shadow >> c.sweep_shift
        if c.sweep_negate:
            c.negate_used = True
            new = c.shadow - delta
        else:
            new = c.shadow + delta
        if new > 2047:
            c.enabled = False
        return new

    def _sweep_clock(self, t):
        c = self.ch1
        c.sweep_timer -= 1
        if c.sweep_timer > 0:
            return
        c.sweep_timer = c.sweep_period or 8
        if c.sweep_on and c.sweep_period:
            new = self._sweep_calc()
            if new <= 2047 and c.sweep_shift:
                c.catch_up(t)
                c.shadow = c.freq = new
                d = self.memory._data
                d[0xFF13] = new & 0xFF
                d[0xFF14] = (d[0xFF14] & 0xF8) | (new >> 8)
                self._sweep_calc()      # checked again, not written back

    # --- registers ------------------------------------------------------------

    def write(self, address, value):
        """A CPU write to FF10-FF3F at the current time self.t."""
        d = self.memory._data
        if self.rendering:
            self.render(self.t)
        if address >= 0xFF30:           # wave RAM
            address = self._wave_ram_address(address)
            if address is not None:
                d[address] = value
            return
        if address == 0xFF26:
            on = bool(value & 0x80)
            if on and not self.power:
                self._power_on()
            elif not on and self.power:
                self._power_off()
            self._status()
            return
        if not self.power:
            # Powered off: only the length counters can be written (DMG)
            if address == 0xFF11:
                self.ch1.length = 64 - (value & 0x3F)
            elif address == 0xFF16:
                self.ch2.length = 64 - (value & 0x3F)
            elif address == 0xFF1B:
                self.ch3.length = 256 - value
            elif address == 0xFF20:
                self.ch4.length = 64 - (value & 0x3F)
            return
        if address > 0xFF26:
            return                      # FF27-FF2F: nothing there
        d[address] = value
        if address <= 0xFF14:
            self._write_square(self.ch1, address - 0xFF10, value)
        elif address <= 0xFF19:
            self._write_square(self.ch2, address - 0xFF15, value)
        elif address <= 0xFF1E:
            self._write_wave(address - 0xFF1A, value)
        elif 0xFF20 <= address <= 0xFF23:
            self._write_noise(address - 0xFF1F, value)
        self._status()

    def _wave_ram_address(self, address):
        """Where a CPU access to wave RAM goes. While the wave channel plays,
        the DMG lets the CPU reach only the byte the channel is reading, and
        only right at the moment it reads it; at any other moment reads give
        0xFF and writes are lost (None). Pan Docs, "Wave RAM"."""
        c = self.ch3
        if not c.enabled:
            return address
        t = self.t
        c.catch_up(t)
        if 0 <= t - c.last_read - WAVE_ACCESS_OFFSET < WAVE_ACCESS_WINDOW:
            return 0xFF30 + (c.pos >> 1)
        return None

    def read_wave_ram(self, address):
        address = self._wave_ram_address(address)
        return 0xFF if address is None else self.memory._data[address]

    def _length_enable(self, c, value):
        """NRx4 bit 6. Enabling the length counter while the next step does not
        clock it (an odd step) clocks it once at once; if that reaches 0 and
        the write is not a trigger, the channel stops."""
        was = c.length_on
        c.length_on = bool(value & 0x40)
        if c.length_on and not was and self.step & 1 and c.length:
            c.length -= 1
            if not c.length and not value & 0x80:
                c.enabled = False

    def _trigger_length(self, c):
        """On a trigger, a length counter at 0 restarts at its maximum, or one
        less if it is enabled and the next step does not clock it."""
        if not c.length:
            c.length = c.length_max
            if c.length_on and self.step & 1:
                c.length -= 1

    def _write_square(self, c, reg, value):
        t = self.t
        if reg == 0:                    # NR10 (channel 1 only)
            c.sweep_period = (value >> 4) & 7
            negate = bool(value & 0x08)
            if c.negate_used and c.sweep_negate and not negate:
                c.enabled = False       # leaving negate mode after using it
            c.sweep_negate = negate
            c.sweep_shift = value & 7
        elif reg == 1:                  # NRx1: duty, length
            c.duty = value >> 6
            c.length = 64 - (value & 0x3F)
        elif reg == 2:                  # NRx2: envelope, DAC
            c.env_initial = value >> 4
            c.env_add = bool(value & 0x08)
            c.env_period = value & 7
            c.dac = bool(value & 0xF8)
            if not c.dac:
                c.enabled = False
        elif reg == 3:                  # NRx3: frequency, low 8 bits
            c.catch_up(t)
            c.freq = (c.freq & 0x700) | value
        else:                           # NRx4: frequency high, length enable, trigger
            c.catch_up(t)
            c.freq = (c.freq & 0xFF) | ((value & 7) << 8)
            self._length_enable(c, value)
            if value & 0x80:
                c.enabled = c.dac
                self._trigger_length(c)
                c.next_edge = t + c.period()
                c.vol = c.env_initial
                c.env_timer = c.env_period or 8
                if c is self.ch1:
                    c.shadow = c.freq
                    c.sweep_timer = c.sweep_period or 8
                    c.sweep_on = bool(c.sweep_period or c.sweep_shift)
                    c.negate_used = False
                    if c.sweep_shift:
                        self._sweep_calc()

    def _write_wave(self, reg, value):
        c = self.ch3
        t = self.t
        if reg == 0:                    # NR30: DAC
            c.dac = bool(value & 0x80)
            if not c.dac:
                c.catch_up(t)
                c.enabled = False
        elif reg == 1:                  # NR31: length
            c.length = 256 - value
        elif reg == 2:                  # NR32: volume 0, 100%, 50%, 25%
            c.shift = (4, 0, 1, 2)[(value >> 5) & 3]
        elif reg == 3:                  # NR33: frequency, low 8 bits
            if c.enabled:
                c.catch_up(t)
            c.freq = (c.freq & 0x700) | value
        else:                           # NR34
            if c.enabled:
                c.catch_up(t)
            c.freq = (c.freq & 0xFF) | ((value & 7) << 8)
            self._length_enable(c, value)
            if value & 0x80:
                if c.enabled and WAVE_CORRUPT_LEAD <= c.next_edge - t < WAVE_CORRUPT_LEAD + 2:
                    # DMG: retriggered just before it reads a sample, the
                    # channel corrupts the start of wave RAM with the bytes
                    # it was about to read (gbdev wiki, "Obscure Behavior")
                    d = self.memory._data
                    offset = ((c.pos + 1) >> 1) & 15
                    if offset < 4:
                        d[0xFF30] = d[0xFF30 + offset]
                    else:
                        o = 0xFF30 + (offset & ~3)
                        d[0xFF30:0xFF34] = d[o:o + 4]
                c.enabled = c.dac
                self._trigger_length(c)
                c.pos = 0               # the buffered byte is kept
                c.next_edge = t + c.period() + WAVE_TRIGGER_DELAY
                c.last_read = -1

    def _write_noise(self, reg, value):
        c = self.ch4
        t = self.t
        if reg == 1:                    # NR41: length
            c.length = 64 - (value & 0x3F)
        elif reg == 2:                  # NR42: envelope, DAC
            c.env_initial = value >> 4
            c.env_add = bool(value & 0x08)
            c.env_period = value & 7
            c.dac = bool(value & 0xF8)
            if not c.dac:
                c.enabled = False
        elif reg == 3:                  # NR43: clock shift, width, divisor
            c.catch_up(t)
            had_clock = c.period()
            c.shift = value >> 4
            c.width7 = bool(value & 0x08)
            c.divisor_code = value & 7
            if not had_clock and c.period():
                c.next_edge = t + c.period()
        else:                           # NR44
            self._length_enable(c, value)
            if value & 0x80:
                c.enabled = c.dac
                self._trigger_length(c)
                c.lfsr = 0x7FFF
                c.next_edge = t + (c.period() or 0)
                c.vol = c.env_initial
                c.env_timer = c.env_period or 8

    # --- sound ----------------------------------------------------------------

    def _pattern(self, now, levels, prefix, s0, edge, period, times, step, amp):
        """A signal that holds `now` until `edge`, then steps through the
        repeating `levels` (P of them, from index s0), one per `period`,
        times `amp`, at the sample times `times` (n + 1 of them, `step`
        apart: the last is where the next stretch starts).

        Without `filter`: the n values at the sample times (point sampling).

        With `filter` (the default): each sample is the average over its
        interval (a box filter), so a pattern too fast for the sample rate
        averages out instead of folding back as a wrong, audible lower tone
        (aliasing). Returned as n + 1 running totals G, in units of samples:
        sample k is G[k+1] - G[k]. Channels are mixed by adding their totals,
        and the differences are taken once for the mix (render). The totals
        are exact: g(y), the integral up to position y (in steps, counted
        from index 0 of the pattern), is whole repeats of the pattern, plus
        the running sum `prefix` of the levels in the last repeat, plus the
        fraction of the step y is in."""
        P = len(levels)
        # Each position from its own time (not by adding step / period
        # repeatedly), so a sample exactly on an edge is on a whole step
        ys = [(x - edge) / period + s0 for x in times]
        if not self.filter:
            ys.pop()
            return [(levels[int(y) % P] if y >= s0 else now) * amp for y in ys]
        cycle = prefix[P]
        base = (s0 // P) * cycle + prefix[s0 % P]
        f = amp * period / step         # integral in steps -> sample units
        k = bisect_right(ys, s0)        # positions up to the edge: the held value
        head = [((y - s0) * now + base) * f for y in ys[:k]]
        tail = ys[k:]
        return head + [((i // P) * cycle + prefix[i % P] + (y - i) * levels[i % P]) * f
                       for y, i in zip(tail, map(int, tail))]

    def _constant(self, v, n):
        """A constant output in the form _pattern returns."""
        if not self.filter:
            return [v] * n
        return [v * k for k in range(n + 1)]

    def _channel(self, c, times, step):
        """A channel's output in the form _pattern returns, in units of one
        DAC step x 2, centred on 0 (the hardware's output capacitor removes
        the average); None while it is silent."""
        if not (c.enabled and c.dac):
            return None
        n = len(times) - 1
        t = int(times[0])
        if c is self.ch3:
            shift = c.shift
            if shift == 4:
                return None
            c.catch_up(t)
            key = (self.memory._data[0xFF30:0xFF40], shift)
            if key != self._wave_key:   # wave RAM or volume changed
                ram, mid = key[0], 15 >> shift
                levels = []
                for b in ram:
                    levels.append(2 * ((b >> 4) >> shift) - mid)
                    levels.append(2 * ((b & 15) >> shift) - mid)
                self._wave_key, self._wave_levels = key, (levels, _prefix(levels))
            levels, prefix = self._wave_levels
            b = c.buffer
            now = 2 * (((b & 15) if c.pos & 1 else (b >> 4)) >> shift) - (15 >> shift)
            return self._pattern(now, levels, prefix, c.pos + 1,
                                 c.next_edge, c.period(), times, step, 1)
        vol = c.vol
        if not vol:
            return None
        c.catch_up(t)
        if c is self.ch4:
            s = c.lfsr
            if c.width7:
                low = s & 0x7F
                if not low:                     # stuck: bit 0 stays 0, output high
                    return self._constant(vol, n)
                i, levels, prefix = NOISE7_INDEX[low], NOISE7_LEVELS, NOISE7_PREFIX
            elif not s:                         # stuck at 0 (after 7-bit mode): output high
                return self._constant(vol, n)
            else:
                i, levels, prefix = NOISE15_INDEX[s], NOISE15_LEVELS, NOISE15_PREFIX
            now = -1 if s & 1 else 1
            period = c.period()
            if not period:                      # no clocks: the output holds
                return self._constant(now * vol, n)
            return self._pattern(now, levels, prefix, i + 1, c.next_edge, period,
                                 times, step, vol)
        levels = DUTY_LEVELS[c.duty]
        return self._pattern(levels[c.pos], levels, DUTY_PREFIX[c.duty], c.pos + 1,
                             c.next_edge, c.period(), times, step, vol)

    def _values(self, c, start, n, step):
        """A channel's n sample values (or None while silent)."""
        v = self._channel(c, [start + k * step for k in range(n + 1)], step)
        if v is None or not self.filter:
            return v
        return [b - a for a, b in zip(v, v[1:])]

    _square_values = _values

    def render(self, t):
        """Compute the samples from the last rendered time up to T-cycle t."""
        start = self.next_sample
        if t <= start:
            return
        step = self.cycles_per_sample
        n = int((t - start) / step) + 1
        if start + (n - 1) * step >= t:
            n -= 1
        if n <= 0:
            return
        self.next_sample = start + n * step
        d = self.memory._data
        pan = d[0xFF25] if self.power else 0
        nr50 = d[0xFF24]
        left_vol = ((nr50 >> 4) & 7) + 1
        right_vol = (nr50 & 7) + 1
        routed = []                     # (output, to the left, to the right)
        times = [start + k * step for k in range(n + 1)]
        for i, c in enumerate(self.channels):
            if not pan & (0x11 << i):
                continue
            v = self._channel(c, times, step)
            if v is not None:
                routed.append((v, pan & (0x10 << i), pan & (0x01 << i)))
        samples = self.samples
        if not routed:
            samples.frombytes(bytes(4 * n))
            return
        filtered = self.filter

        def convert(mix, vol):
            s = vol * SCALE
            if filtered:                # running totals -> samples
                return [int((b - a) * s) for a, b in zip(mix, mix[1:])]
            return [int(x * s) for x in mix]

        out = [0] * (2 * n)
        if left_vol == right_vol and all(l and r for _, l, r in routed):
            # Every channel on both sides at the same volume (the usual case):
            # mix and convert once, then interleave
            mono = routed[0][0]
            for v, _, _ in routed[1:]:
                mono = list(map(add, mono, v))
            mono = convert(mono, left_vol)
            out[0::2] = mono
            out[1::2] = mono
            samples.extend(out)
            return
        for side, vol in ((0, left_vol), (1, right_vol)):
            mix = None
            for v, l, r in routed:
                if (r if side else l):
                    mix = v if mix is None else list(map(add, mix, v))
            if mix is not None:
                out[side::2] = convert(mix, vol)
        samples.extend(out)

    def take_samples(self):
        """Render up to now and hand over the samples (16-bit, interleaved
        left and right)."""
        self.render(self.t)
        out = self.samples
        self.samples = array("h")
        return out

    def start_rendering(self):
        self.rendering = True
        self.next_sample = float(self.t)
        self.samples = array("h")
