"""
Game Boy APU (audio processing unit), DMG.

Four channels: two square waves (1 with a frequency sweep), a wave channel
playing 32 4-bit samples from wave RAM, and a noise channel. 0.9.10 emulates
every register and the frame sequencer for all four, and produces sound for
the two square channels; the wave and noise channels are silent until 0.9.11.

How it runs (see the Developer's Logbook, "Sound, step by step"):

- The state changes only at register writes and frame-sequencer ticks. Both
  are applied at the exact T-cycle they happen, so what the CPU reads back
  (NR52's channel bits) is exact.
- The frame sequencer ticks 512 times a second, on each falling edge of bit
  12 of the CPU's 16-bit system counter (bit 4 of DIV). The CPU counts those
  edges in its timer code and calls tick(); a DIV write that clears the bit
  is an edge too.
- Between events every channel's output is a fixed function of time, so the
  samples for a stretch are only computed when the stretch ends (render),
  and only when an audio output wants them (`rendering`).

Sources: Pan Docs, "Audio" and "Audio Registers"; the gbdev wiki, "Gameboy
sound hardware"; Blargg's dmg_sound test ROMs and their source.
"""
from array import array
from operator import add

CLOCK = 4194304                 # T-cycles per second
SAMPLE_RATE = 48000

# Square duty patterns, 8 steps each (Pan Docs: 12.5%, 25%, 50%, 75%)
DUTY = ((0, 0, 0, 0, 0, 0, 0, 1),
        (1, 0, 0, 0, 0, 0, 0, 1),
        (1, 0, 0, 0, 0, 1, 1, 1),
        (0, 1, 1, 1, 1, 1, 1, 0))

# Output scale: 4 channels x volume 15 x master volume 8 = 480 at most
SCALE = 64


class Channel:
    """State shared by all four channels: on/off, DAC, length counter."""

    def __init__(self, length_max):
        self.length_max = length_max    # 64, or 256 for the wave channel
        self.enabled = False            # NR52 bit: playing
        self.dac = False                # the channel's DAC is powered
        self.length = 0                 # length counter: counts down to 0
        self.length_on = False          # NRx4 bit 6
        self.freq = 0                   # 11-bit frequency (squares, wave)


class Square(Channel):
    def __init__(self):
        super().__init__(64)
        self.duty = 0
        self.vol = 0                    # current volume, 0-15
        self.env_initial = 0
        self.env_add = False
        self.env_period = 0
        self.env_timer = 0
        self.pos = 0                    # duty step 0-7
        self.next_edge = 0              # T-cycle the duty step next advances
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


class APU:
    def __init__(self, memory):
        self.memory = memory
        self.t = 0                      # T-cycles; advanced by the CPU's timer code
        self.power = True
        self.step = 0                   # next frame-sequencer step, 0-7
        self.ch1, self.ch2 = Square(), Square()
        self.ch3, self.ch4 = Channel(256), Channel(64)
        self.channels = (self.ch1, self.ch2, self.ch3, self.ch4)
        # Output
        self.rendering = False          # compute samples (an audio output is attached)
        self.cycles_per_sample = CLOCK / SAMPLE_RATE
        self.filter = True              # average each sample's interval (see _square_values)
        self.next_sample = 0.0          # T-cycle of the next sample
        self.samples = array("h")       # interleaved left, right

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
        for c in (self.ch1, self.ch2):
            c.duty = c.vol = c.env_initial = c.env_period = c.env_timer = 0
            c.env_add = False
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
                        c.enabled = False
        if s == 2 or s == 6:
            self._sweep_clock(t)
        if s == 7:
            for c in (self.ch1, self.ch2):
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
        if address >= 0xFF30:           # wave RAM
            d[address] = value
            return
        if self.rendering:
            self.render(self.t)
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
        if reg == 0:                    # NR30: DAC
            c.dac = bool(value & 0x80)
            if not c.dac:
                c.enabled = False
        elif reg == 1:                  # NR31: length
            c.length = 256 - value
        elif reg == 3:
            c.freq = (c.freq & 0x700) | value
        elif reg == 4:
            c.freq = (c.freq & 0xFF) | ((value & 7) << 8)
            self._length_enable(c, value)
            if value & 0x80:
                c.enabled = c.dac
                self._trigger_length(c)

    def _write_noise(self, reg, value):
        c = self.ch4
        if reg == 1:                    # NR41: length
            c.length = 64 - (value & 0x3F)
        elif reg == 2:                  # NR42: envelope, DAC
            c.dac = bool(value & 0xF8)
            if not c.dac:
                c.enabled = False
        elif reg == 4:
            self._length_enable(c, value)
            if value & 0x80:
                c.enabled = c.dac
                self._trigger_length(c)

    # --- sound ----------------------------------------------------------------

    def _square_values(self, c, start, n, step):
        """The channel's output at n samples, the first at T-cycle `start`,
        then every `step` cycles: +vol where the duty pattern is high, -vol
        where it is low.

        The duty step held at `start` lasts until c.next_edge (set with the
        period current when it began, which a frequency write since then does
        not change); after that, a new step every period. So time s is in
        step pos + 1 + (s - next_edge) // period, or still pos before next_edge.

        With `filter`, each sample is the average over its interval of
        `step` cycles instead of the value at its start (a box filter): a
        wave too fast for the sample rate averages out to its mean instead
        of folding back as a wrong, audible lower tone (aliasing)."""
        vol = c.vol
        if not (c.enabled and c.dac and vol):
            return None
        c.catch_up(int(start))
        period = c.period()
        pattern = DUTY[c.duty]
        p, edge = c.pos, c.next_edge
        # x: time in steps after the edge (negative before it)
        x0 = (start - edge) / period
        dx = step / period
        xs = [x0 + k * dx for k in range(n + 1)]
        p1 = p + 1
        if not self.filter:
            w = [vol if b else -vol for b in pattern]
            now = w[p]
            return [w[(p1 + int(x)) & 7] if x >= 0 else now for x in xs[:n]]
        if dx >= 8:                     # a whole wave is shorter than one sample
            mean = vol * (2 * sum(pattern) - 8) / 8
            return [mean] * n
        # g(x): integral of the wave (+1 high, -1 low) from the edge to x, in
        # steps. Before the edge, the current step's value times x. After it,
        # with the pattern rotated to start at step p+1: whole waves (`cycle`
        # each), the whole steps of the last wave (prefix sums `pre`) and the
        # fraction of the step x is in. Each sample is (g(next) - g(this)) / dx.
        w = [1 if pattern[(p1 + i) & 7] else -1 for i in range(8)]
        pre = [0] * 8
        for i in range(7):
            pre[i + 1] = pre[i] + w[i]
        cycle = pre[7] + w[7]
        w0 = 1 if pattern[p] else -1
        g = [x * w0 if x <= 0 else (i >> 3) * cycle + pre[i & 7] + (x - i) * w[i & 7]
             for x in xs for i in (int(x),)]
        scale = vol / dx
        return [(b - a) * scale for a, b in zip(g, g[1:])]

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
        routed = []                     # (values, to the left, to the right)
        for i, c in enumerate((self.ch1, self.ch2)):
            if not pan & (0x11 << i):
                continue
            v = self._square_values(c, start, n, step)
            if v is not None:
                routed.append((v, pan & (0x10 << i), pan & (0x01 << i)))
        samples = self.samples
        if not routed:
            samples.frombytes(bytes(4 * n))
            return
        out = [0] * (2 * n)
        if left_vol == right_vol and all(l and r for _, l, r in routed):
            # Every channel on both sides at the same volume (the usual case):
            # mix and convert once, then interleave
            mono = routed[0][0]
            for v, _, _ in routed[1:]:
                mono = list(map(add, mono, v))
            s = left_vol * SCALE
            mono = [int(x * s) for x in mono]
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
                s = vol * SCALE
                out[side::2] = [int(x * s) for x in mix]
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
