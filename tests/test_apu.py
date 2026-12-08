"""APU (0.9.10, 0.9.11): the frame sequencer's timing, lazy rendering of all
four channels against a cycle-by-cycle reference, the anti-aliasing filter
against numeric integration, the wave RAM access rules, the noise register,
and the rate control that keeps the sound card fed.

The register behaviour itself (lengths, trigger, sweep, power) is checked by
Blargg's dmg_sound ROMs 01-08 and 11, run by the test-ROM harness."""
import random

import pytest

from src.apu import APU, DUTY, NOISE7, NOISE15, SCALE, Noise, Square, Wave
from src.audio import MAX_ADJUST, TARGET, SampleQueue, rate_ratio
from src.cpu import CPU
from src.memory import Memory

FRAME = 70224


def _cpu(program=b"", start=0x150):
    rom = bytearray(0x8000)
    rom[start:start + len(program)] = program
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = start
    return cpu


# --- frame sequencer timing ---------------------------------------------------

def _tick_log(cpu):
    """Record (APU time, system counter at that time) of every tick."""
    log = []
    apu = cpu.memory.apu
    orig = apu.tick

    def tick(t):
        log.append((t, apu.step))
        orig(t)
    apu.tick = tick
    return log


def _div_program(seed):
    """Busy loops of random length, DIV resets, HALT with the timer, and
    sound register writes."""
    rng = random.Random(seed)
    code = [0x3E, 0x04, 0xE0, 0xFF, 0x3E, rng.choice([4, 5, 6, 7]), 0xE0, 0x07, 0xFB]
    for _ in range(30):
        kind = rng.randrange(4)
        if kind == 0:                                   # LD B,n; DEC B; JR NZ
            code += [0x06, rng.randrange(1, 256), 0x05, 0x20, 0xFD]
        elif kind == 1:                                 # reset DIV
            code += [0xE0, 0x04]
        elif kind == 2:                                 # HALT (timer interrupt wakes)
            code += [0x76, 0x00]
        else:                                           # trigger channel 2
            code += [0x3E, 0xF0, 0xE0, 0x17, 0x3E, 0xC0, 0xE0, 0x19]
    code += [0x18, 0xFE]
    rom = bytearray(0x8000)
    rom[0x50] = 0xD9                                    # timer vector: RETI
    rom[0x150:0x150 + len(code)] = bytes(code)
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x150
    return cpu


@pytest.mark.parametrize("seed", range(20))
def test_ticks_match_the_exact_timer_path(seed):
    """Ticks counted in batches (fast path, HALT and lazy sync) at the same
    times and steps as M-cycle by M-cycle."""
    a, b = _div_program(seed), _div_program(seed)
    exact = b._update_timers_exact
    b._update_timers = exact
    la, lb = _tick_log(a), _tick_log(b)
    a.run_until_cycle(4 * FRAME)
    b.run_until_cycle(4 * FRAME)
    assert la == lb
    assert len(la) > 20
    assert a.memory.apu.t == b.memory.apu.t


def test_a_tick_every_8192_cycles():
    cpu = _cpu(bytes([0x18, 0xFE]))                     # JR -2: loop forever
    log = _tick_log(cpu)
    cpu.run_until_cycle(10 * FRAME)
    times = [t for t, _ in log]
    assert all(b - a == 8192 for a, b in zip(times, times[1:]))
    assert len(times) == pytest.approx(10 * FRAME / 8192, abs=1)


def test_a_div_reset_with_bit_12_set_is_a_tick():
    cpu = _cpu()
    apu = cpu.memory.apu
    log = _tick_log(cpu)
    cpu._system_counter = 0x1234                        # bit 12 set
    cpu.memory.write_byte(0xFF04, 0)
    assert len(log) == 1
    cpu._system_counter = 0x0234                        # bit 12 clear
    cpu.memory.write_byte(0xFF04, 0)
    assert len(log) == 1
    assert apu.step == (log[0][1] + 1) & 7


# --- rendering against a cycle-by-cycle reference ------------------------------

REGS = [0xFF10, 0xFF11, 0xFF12, 0xFF13, 0xFF14, 0xFF16, 0xFF17, 0xFF18, 0xFF19, 0xFF24, 0xFF25,
        0xFF1A, 0xFF1B, 0xFF1C, 0xFF1D, 0xFF1E, 0xFF20, 0xFF21, 0xFF22, 0xFF23, 0xFF30, 0xFF37]


def _script(rng, length):
    """Random writes at random times; triggers and audible settings common."""
    # Start all four channels audibly, then random writes
    events = [(t, reg, v) for t, (reg, v) in enumerate([
        (0xFF12, 0xF0), (0xFF13, rng.randrange(256)), (0xFF14, 0x86),
        (0xFF17, 0xF1), (0xFF18, rng.randrange(256)), (0xFF19, 0x85),
        (0xFF30, rng.randrange(256)), (0xFF34, rng.randrange(256)),
        (0xFF1A, 0x80), (0xFF1C, 0x20), (0xFF1D, rng.randrange(256)), (0xFF1E, 0x87),
        (0xFF21, 0xF0), (0xFF22, rng.choice([0x00, 0x21, 0x08, 0x4A])), (0xFF23, 0x80)], 10)]
    t = events[-1][0]
    while t < length:
        t += rng.choice([1, 3, 64, 500, 2000, 6000])
        reg = rng.choice(REGS)
        if reg in (0xFF12, 0xFF17):
            v = rng.choice([0xF0, 0xA3, 0x71, 0xF8, 0x08, rng.randrange(256)])
        elif reg in (0xFF14, 0xFF19):
            v = rng.choice([0x80, 0x87, 0xC7, 0x07, rng.randrange(256)])
        elif reg in (0xFF13, 0xFF18):
            v = rng.choice([0x00, 0x80, 0xE0, rng.randrange(256)])
        elif reg == 0xFF25:
            v = rng.choice([0xFF, 0x33, 0x12, 0x21, 0x44, 0x88, rng.randrange(256)])
        elif reg == 0xFF1A:
            v = rng.choice([0x80, 0x80, 0x00])
        elif reg == 0xFF1C:
            v = rng.choice([0x20, 0x40, 0x60, 0x00])
        elif reg in (0xFF1E, 0xFF23):
            v = rng.choice([0x80, 0x87, 0xC0, 0xC7, rng.randrange(256)])
        elif reg == 0xFF21:
            v = rng.choice([0xF0, 0xA3, 0x71, 0x00, rng.randrange(256)])
        elif reg == 0xFF22:
            v = rng.choice([0x00, 0x11, 0x08, 0x35, 0x5B, 0x70, 0xE0, 0xF4, rng.randrange(256)])
        else:
            v = rng.randrange(256)
        events.append((t, reg, v))
    return events


def _lfsr_step(s, width7):
    x = (s ^ (s >> 1)) & 1
    s = (s >> 1) | (x << 14)
    if width7:
        s = (s & ~0x40) | (x << 6)
    return s


def _reference(seed, length=40000, step=4194304 / 48000):
    """Drive one APU one T-cycle at a time. Follow each channel's position
    with the reference's own counters, reloaded with the period current at
    the reload, as on the hardware: the squares' duty step, the wave
    channel's sample (read from wave RAM at each step), the noise register
    (clocked one step at a time). Sample every channel's value at each
    sample time. Returns the reference samples and the APU's own."""
    rng = random.Random(seed)
    mem = Memory()
    apu = mem.apu
    apu.post_boot()
    mem._data[0xFF24], mem._data[0xFF25] = 0x77, 0xFF  # full volume, every channel both sides
    apu.filter = False
    apu.cycles_per_sample = step
    apu.start_rendering()
    script = _script(rng, length)
    ref_pos = [0, 0]
    ref_timer = [apu.ch1.period(), apu.ch2.period()]
    apu.ch1.next_edge, apu.ch2.next_edge = ref_timer[:]
    apu.ch1.pos = apu.ch2.pos = 0
    w, nz = apu.ch3, apu.ch4
    w_pos, w_timer, w_buf = w.pos, w.next_edge, w.buffer
    n_lfsr, n_timer = nz.lfsr, nz.next_edge
    out = []
    next_sample = 0.0
    events = iter(script)
    ev = next(events, None)
    d = mem._data
    for t in range(length):
        apu.t = t
        # Steps due now, with the period current now
        for i, c in enumerate((apu.ch1, apu.ch2)):
            if t == ref_timer[i]:
                ref_pos[i] = (ref_pos[i] + 1) & 7
                ref_timer[i] = t + c.period()
        if w.enabled and t == w_timer:
            w_pos = (w_pos + 1) & 31
            w_buf = d[0xFF30 + (w_pos >> 1)]
            w_timer = t + w.period()
        if nz.period() and t == n_timer:
            n_lfsr = _lfsr_step(n_lfsr, nz.width7)
            n_timer = t + nz.period()
        if t and t % 8192 == 0:
            apu.tick(t)
        while ev is not None and ev[0] == t:
            had_noise_clock = nz.period()
            mem.write_byte(ev[1], ev[2])
            trigger = ev[1] in (0xFF14, 0xFF19, 0xFF1E, 0xFF23) and ev[2] & 0x80 and apu.power
            if trigger and ev[1] in (0xFF14, 0xFF19):
                i = 0 if ev[1] == 0xFF14 else 1
                ref_timer[i] = t + (apu.ch1, apu.ch2)[i].period()    # trigger reloads
            elif trigger and ev[1] == 0xFF1E:
                w_pos, w_timer = 0, t + w.period() + 6                # the buffer is kept
            elif trigger:
                n_lfsr, n_timer = 0x7FFF, t + nz.period()
            elif ev[1] == 0xFF22 and apu.power and not had_noise_clock and nz.period():
                n_timer = t + nz.period()
            ev = next(events, None)
        while next_sample < t + 1:                       # samples in [t, t+1)
            pan, nr50 = d[0xFF25], d[0xFF24]
            left = right = 0
            for i, c in enumerate(apu.channels):
                v = 0
                if c.enabled and c.dac:
                    if i < 2 and c.vol:
                        v = c.vol if DUTY[c.duty][ref_pos[i]] else -c.vol
                    elif i == 2 and c.shift < 4:
                        nib = (w_buf & 15) if w_pos & 1 else (w_buf >> 4)
                        v = 2 * (nib >> c.shift) - (15 >> c.shift)
                    elif i == 3 and c.vol:
                        v = -c.vol if n_lfsr & 1 else c.vol
                if v:
                    HEARD[i] += 1
                if pan & (0x10 << i):
                    left += v
                if pan & (0x01 << i):
                    right += v
            out += [left * (((nr50 >> 4) & 7) + 1) * SCALE, right * ((nr50 & 7) + 1) * SCALE]
            next_sample += step
    apu.t = length
    got = list(apu.take_samples())
    return out, got


@pytest.mark.parametrize("seed", range(12))
def test_lazy_rendering_matches_a_cycle_by_cycle_reference(seed):
    ref, got = _reference(seed)
    assert len(ref) == len(got)
    assert got == ref, next(i for i, (a, b) in enumerate(zip(got, ref)) if a != b)
    SOUNDED.append(any(ref))


@pytest.mark.parametrize("seed", range(6))
def test_reference_with_samples_on_whole_cycles(seed):
    """64 cycles per sample: samples fall exactly on duty edges and on the
    end of each rendered stretch, where off-by-one errors show."""
    ref, got = _reference(100 + seed, step=64)
    assert len(ref) == len(got)
    assert got == ref, next(i for i, (a, b) in enumerate(zip(got, ref)) if a != b)
    SOUNDED.append(any(ref))


SOUNDED = []
HEARD = [0, 0, 0, 0]                    # reference samples with each channel non-zero


def test_most_reference_scripts_made_sound():
    assert all(SOUNDED) and len(SOUNDED) >= 10
    assert all(n > 1000 for n in HEARD), HEARD      # all four channels were exercised


def _integrate(c, start, n, step):
    """The box filter numerically: average the wave over each sample's
    interval, one T-cycle cell at a time, cut at the interval's ends."""
    out = []
    c.catch_up(int(start))
    pos, edge, period = c.pos, c.next_edge, c.period()
    pattern = DUTY[c.duty]

    def value_at(t):                    # value during the cell [t, t+1)
        k = 0 if t < edge else (t - edge) // period + 1
        return c.vol if pattern[(pos + k) & 7] else -c.vol
    for k in range(n):
        a, b = start + k * step, start + (k + 1) * step
        total, t = 0.0, int(a)
        while t < b:
            overlap = min(b, t + 1) - max(a, t)
            total += overlap * value_at(t)
            t += 1
        out.append(total / step)
    return out


@pytest.mark.parametrize("seed", range(30))
def test_filter_is_the_average_over_each_sample(seed):
    rng = random.Random(seed)
    mem = Memory()
    apu = APU(mem)
    c = Square()
    c.enabled = c.dac = True
    c.vol = rng.randint(1, 15)
    c.duty = rng.randrange(4)
    c.freq = rng.choice([0, 1000, 1750, 1900, 2000, 2030, 2040, rng.randrange(2030)])
    c.pos = rng.randrange(8)
    start = rng.uniform(0, 300)
    # The step in progress may end sooner or later than one new period from
    # now: the frequency may have changed since it began
    c.next_edge = int(start) + rng.randint(1, 3 * c.period())
    step = 4194304 / 48000 * rng.uniform(0.995, 1.005)
    ref = _integrate(_copy(c), start, 60, step)
    got = apu._square_values(c, start, 60, step)
    assert got == pytest.approx(ref, abs=1e-6)


def test_point_sample_on_an_edge_takes_the_new_step():
    """A sample that falls exactly on a duty edge already hears the new step."""
    apu = APU(Memory())
    apu.filter = False
    c = Square()
    c.enabled = c.dac = True
    c.vol, c.duty, c.freq = 15, 2, 2032        # duty 50%: 1,0,0,0,0,1,1,1
    c.pos = 4                                   # the last low step
    period = c.period()                         # 64 cycles
    c.next_edge = 1000
    got = apu._square_values(c, 1000 - 32, 3, 32)
    assert got == [-15, 15, 15]                 # at 968: low; at 1000 and 1032: high
    c.pos, c.next_edge = 4, 1000
    got = apu._square_values(c, 1000 - 2 * period, 3, period)
    assert got == [-15, -15, 15]


# --- wave and noise channels -------------------------------------------------

def _wave_apu(freq=0x7FE):
    """Wave channel playing, 4 T-cycles per sample, triggered at t = 1000."""
    mem = Memory()
    apu = mem.apu
    for i in range(16):
        mem.write_byte(0xFF30 + i, i * 0x11)
    apu.t = 1000
    mem.write_byte(0xFF1A, 0x80)
    mem.write_byte(0xFF1D, freq & 0xFF)
    mem.write_byte(0xFF1E, 0x80 | (freq >> 8))
    return mem, apu


def test_wave_ram_while_playing_is_reachable_only_as_a_sample_is_read():
    mem, apu = _wave_apu()
    w = apu.ch3
    first = 1000 + w.period() + 6               # the first read after the trigger
    seen = {}
    for t in range(first - 4, first + 12):
        apu.t = t
        seen[t] = mem.read_byte(0xFF3A)         # any address: the byte being read
    # Reads at first, first+4, first+8 (positions 1, 2, 3: bytes 0, 1, 1),
    # each reachable for 2 T-cycles
    assert [t for t, v in seen.items() if v != 0xFF] == [first, first + 1, first + 4, first + 5,
                                                        first + 8, first + 9]
    assert seen[first] == 0x00 and seen[first + 4] == 0x11 and seen[first + 8] == 0x11
    apu.t = first + 10                          # between reads: the write is lost
    mem.write_byte(0xFF30, 0xAB)
    apu.t = first + 12                          # on a read (position 4, byte 2)
    mem.write_byte(0xFF30, 0xCD)
    mem.write_byte(0xFF1A, 0x00)                # stop: wave RAM is plain memory again
    assert mem.read_byte(0xFF30) == 0x00 and mem.read_byte(0xFF32) == 0xCD


def test_wave_retrigger_just_before_a_read_corrupts_wave_ram():
    mem, apu = _wave_apu()
    w = apu.ch3
    apu.t = w.next_edge + 5 * w.period() - 2    # 2 cycles before position 6 is read
    mem.write_byte(0xFF1E, 0x87)
    # The byte about to be read is byte 3 (positions 6, 7): copied over byte 0
    mem.write_byte(0xFF1A, 0x00)
    assert mem.read_byte(0xFF30) == 0x33 and mem.read_byte(0xFF31) == 0x11


@pytest.mark.parametrize("nr32, levels", [
    (0x20, [-15, -13, 13, 15]),                 # 100%: samples 0, 1, 14, 15
    (0x40, [-7, -7, 7, 7]),                     # 50%: shifted right once
    (0x60, [-3, -3, 3, 3]),                     # 25%: twice
])
def test_wave_output_levels(nr32, levels):
    mem = Memory()
    apu = mem.apu
    apu.filter = False
    mem.write_byte(0xFF30, 0x01)
    mem.write_byte(0xFF31, 0xEF)
    mem.write_byte(0xFF1A, 0x80)
    mem.write_byte(0xFF1C, nr32)
    mem.write_byte(0xFF1E, 0x87)                # period 2 x (2048 - 0x700) = 512 cycles
    w = apu.ch3
    period = w.period()
    got = apu._values(w, w.next_edge, 3, period)    # positions 1, 2, 3
    assert got == [levels[1], levels[2], levels[3]]


def test_noise_cycles():
    assert len(NOISE15) == 32767 and len(set(NOISE15)) == 32767
    assert len(NOISE7) == 127 and len(set(NOISE7)) == 127


def test_noise_advance_matches_clocking_one_step_at_a_time():
    rng = random.Random(3)
    for _ in range(400):
        s, w7, n = rng.randrange(1, 0x8000), rng.random() < 0.5, rng.randrange(300)
        ref = s
        for _ in range(n):
            ref = _lfsr_step(ref, w7)
        assert Noise.advance(s, n, w7) == ref


@pytest.mark.parametrize("nr43, period", [(0x00, 8), (0x01, 16), (0x07, 112), (0x10, 16),
                                          (0x35, 640), (0xD7, 112 << 13), (0xE0, 0), (0xF7, 0)])
def test_noise_period(nr43, period):
    mem = Memory()
    mem.write_byte(0xFF22, nr43)
    assert mem.apu.ch4.period() == period


@pytest.mark.parametrize("seed", range(20))
def test_filter_is_the_average_for_wave_and_noise(seed):
    """The box filter against averaging the point-sampled output one T-cycle
    at a time (the point path matches the cycle-by-cycle reference)."""
    rng = random.Random(seed)
    mem = Memory()
    apu = mem.apu
    for i in range(16):
        mem.write_byte(0xFF30 + i, rng.randrange(256))
    if seed % 2:
        mem.write_byte(0xFF1A, 0x80)
        mem.write_byte(0xFF1C, rng.choice([0x20, 0x40, 0x60]))
        mem.write_byte(0xFF1D, rng.randrange(256))
        mem.write_byte(0xFF1E, 0x80 | rng.choice([0, 5, 7]))
        c = apu.ch3
    else:
        mem.write_byte(0xFF21, 0xF0)
        mem.write_byte(0xFF22, rng.choice([0x00, 0x08, 0x11, 0x23, 0x5B, rng.randrange(0xE0)]))
        mem.write_byte(0xFF23, 0x80)
        c = apu.ch4
    start = rng.uniform(0, 3000)
    step = 4194304 / 48000 * rng.uniform(0.995, 1.005)
    n = 40
    got = apu._values(c, start, n, step)
    apu.filter = False
    a, b = int(start), int(start + n * step) + 1
    fine = apu._values(c, a, b - a, 1)          # the value in each cell [t, t+1)
    ref = []
    for k in range(n):
        lo, hi = start + k * step, start + (k + 1) * step
        total = 0.0
        for t in range(int(lo), int(hi) + 1):
            overlap = min(hi, t + 1) - max(lo, t)
            if overlap > 0:
                total += overlap * fine[t - a]
        ref.append(total / step)
    assert got == pytest.approx(ref, abs=1e-6)


def _copy(c):
    d = Square()
    d.__dict__.update(c.__dict__)
    return d


def test_an_ultrasonic_tone_becomes_its_mean():
    """Frequency 2047: 131 kHz duty steps, far above what 48 kHz can carry."""
    mem = Memory()
    apu = APU(mem)
    c = Square()
    c.enabled = c.dac = True
    c.vol, c.duty, c.freq = 15, 2, 2047
    values = apu._square_values(c, 0.0, 20, 4194304 / 48000)
    # 50% duty: the mean is 0; what is left is at most half a wave (16 cycles)
    # of the 87.4 the sample covers
    assert all(abs(v) <= 15 * 16 / (4194304 / 48000) + 1e-9 for v in values)
    apu.filter = False
    assert set(apu._square_values(c, 0.0, 20, 4194304 / 48000)) <= {15, -15}


def _ticks(apu, n):
    for _ in range(n):
        apu.t += 8192
        apu.tick(apu.t)


@pytest.mark.parametrize("nrx2, expect", [
    (0xF1, [15, 14, 13, 12, 11]),       # down from 15, every envelope clock
    (0x39, [3, 4, 5, 6, 7]),            # up from 3
    (0xA2, [10, 10, 9, 9, 8]),          # down, every second clock
    (0xF0, [15, 15, 15, 15, 15]),       # period 0: no change
])
@pytest.mark.parametrize("channel", [2, 4])
def test_envelope(nrx2, expect, channel):
    mem = Memory()
    apu = mem.apu
    mem.write_byte(0xFF26, 0x00)
    mem.write_byte(0xFF26, 0x80)        # power on: the next step is 0
    nrx2_addr, nrx4_addr, c = (0xFF17, 0xFF19, apu.ch2) if channel == 2 else (0xFF21, 0xFF23, apu.ch4)
    mem.write_byte(nrx2_addr, nrx2)
    mem.write_byte(nrx4_addr, 0x80)     # trigger
    seen = [c.vol]
    for _ in range(4):
        _ticks(apu, 8)                  # one envelope clock (step 7) per 8 ticks
        seen.append(c.vol)
    assert seen == expect


def test_wave_position_stops_where_the_length_runs_out():
    """When the length counter stops the wave channel, its position and
    buffer are those of that moment (they are kept for the next trigger)."""
    mem = Memory()
    apu = mem.apu
    mem.write_byte(0xFF26, 0x00)
    mem.write_byte(0xFF26, 0x80)
    for i in range(16):
        mem.write_byte(0xFF30 + i, i * 0x11)
    mem.write_byte(0xFF1A, 0x80)
    mem.write_byte(0xFF1B, 255)         # length 1
    mem.write_byte(0xFF1D, 0x00)
    mem.write_byte(0xFF1E, 0xC7)        # trigger, length on; 2 x (2048 - 0x700) = 512 cycles per sample
    w = apu.ch3
    while w.enabled:
        _ticks(apu, 1)
    stop = apu.t
    assert w.last_read <= stop < w.next_edge
    assert w.buffer == mem._data[0xFF30 + (w.pos >> 1)]


@pytest.mark.parametrize("nrx1, nrx2, nrx4, ch", [
    (0xFF11, 0xFF12, 0xFF14, 'ch1'), (0xFF16, 0xFF17, 0xFF19, 'ch2'), (0xFF20, 0xFF21, 0xFF23, 'ch4')])
def test_length_counts_64_minus_the_value(nrx1, nrx2, nrx4, ch):
    """Pan Docs "Audio Registers": a length of L plays 64 - L length clocks."""
    mem = Memory()
    apu = mem.apu
    mem.write_byte(0xFF26, 0x00)
    mem.write_byte(0xFF26, 0x80)
    mem.write_byte(nrx1, 10)
    mem.write_byte(nrx2, 0xF0)
    mem.write_byte(nrx4, 0xC0)          # trigger with length enabled
    c = getattr(apu, ch)
    clocks = 0
    while c.enabled:
        if not apu.step & 1:
            clocks += 1
        _ticks(apu, 1)
    assert clocks == 54


def test_sweep_adds_freq_shifted_right():
    """Pan Docs "NR10": each sweep clock, freq += freq >> shift; past 2047 the
    channel stops."""
    mem = Memory()
    apu = mem.apu
    mem.write_byte(0xFF26, 0x00)
    mem.write_byte(0xFF26, 0x80)
    mem.write_byte(0xFF10, 0x11)        # period 1, add, shift 1
    mem.write_byte(0xFF12, 0xF0)
    mem.write_byte(0xFF13, 0x00)
    mem.write_byte(0xFF14, 0x84)        # freq 0x400, trigger
    c = apu.ch1
    seen = [c.freq]
    while c.enabled and len(seen) < 4:
        f = c.freq
        _ticks(apu, 1)
        if c.freq != f:
            seen.append(c.freq)
    assert seen == [0x400, 0x600]
    assert not c.enabled                # the next value, 0x900, is past 2047


@pytest.mark.parametrize("addr, value, ch, length", [
    (0xFF11, 10, 'ch1', 54), (0xFF16, 0x8A, 'ch2', 54), (0xFF1B, 200, 'ch3', 56), (0xFF20, 63, 'ch4', 1)])
def test_length_writes_while_powered_off(addr, value, ch, length):
    """DMG: with the APU off, the length registers can still be written
    (dmg_sound 11); the duty bits of NR11/NR21 are ignored."""
    mem = Memory()
    mem.write_byte(0xFF26, 0x00)
    mem.write_byte(addr, value)
    assert getattr(mem.apu, ch).length == length


def test_length_counters_survive_power_off():
    """DMG: power off clears the registers but not the length counters."""
    mem = Memory()
    apu = mem.apu
    mem.write_byte(0xFF16, 10)          # channel 2 length: 64 - 10 = 54
    mem.write_byte(0xFF26, 0x00)
    mem.write_byte(0xFF26, 0x80)
    assert apu.ch2.length == 54
    mem.write_byte(0xFF17, 0xF0)
    mem.write_byte(0xFF19, 0xC0)        # trigger with length enabled
    clocks = 0
    while apu.ch2.enabled:
        if not apu.step & 1:
            clocks += 1
        _ticks(apu, 1)
    assert clocks == 54


def test_rendering_does_not_change_emulation():
    """The same program with and without rendering: same CPU and APU state."""
    a, b = _div_program(3), _div_program(3)
    b.memory.apu.start_rendering()
    a.run_until_cycle(3 * FRAME)
    b.run_until_cycle(3 * FRAME)
    b.memory.apu.take_samples()
    sa, sb = a.memory.apu, b.memory.apu
    assert bytes(a.memory._data[0xFF00:0xFF40]) == bytes(b.memory._data[0xFF00:0xFF40])
    for x, y in zip(sa.channels, sb.channels):
        assert (x.enabled, x.length, x.freq) == (y.enabled, y.length, y.freq)
    assert a.total_cycles == b.total_cycles


def test_samples_per_frame():
    cpu = _div_program(1)
    apu = cpu.memory.apu
    apu.start_rendering()
    total = 0
    for f in range(30):
        cpu.run_until_cycle((f + 1) * FRAME)
        total += len(apu.take_samples()) // 2
    assert total == pytest.approx(30 * FRAME * 48000 / 4194304, abs=1)


# --- rate control ---------------------------------------------------------------

def test_rate_ratio_is_bounded_and_proportional():
    assert rate_ratio(TARGET) == 1.0
    assert rate_ratio(0) == pytest.approx(1 + MAX_ADJUST)
    assert rate_ratio(100 * TARGET) == pytest.approx(1 - MAX_ADJUST)
    assert rate_ratio(TARGET // 2) > 1.0 > rate_ratio(TARGET * 3 // 2)


def test_output_refills_with_silence_after_running_dry():
    """After an underrun (a pause or a stall), the queue restarts at the target
    instead of creeping back at 0.5% per frame."""
    from src.audio import AudioOutput, TARGET
    out = AudioOutput(Memory().apu)
    out.device = object()               # stands in for an open device
    out.apu.start_rendering()
    buf = bytearray(4 * 512)
    for _ in range(10):                 # drain everything, then some
        out.queue.pull(memoryview(buf))
    assert out.queue.underruns
    out.apu.t += 70224
    out.end_frame()
    assert TARGET <= out.queue.fill() <= TARGET + 900
    filled = out.queue.fill()
    out.apu.t += 70224
    out.end_frame()                     # no new underrun: just this frame's samples
    assert out.queue.fill() - filled < 900


def test_refill_silence_goes_before_the_new_frame():
    """After an underrun the refill silence joins the gap already heard, and
    the frame just rendered plays after it: one gap, not burst-gap-burst."""
    from src.audio import AudioOutput
    out = AudioOutput(Memory().apu)
    out.device = object()
    out.apu.start_rendering()
    buf = bytearray(4 * 512)
    for _ in range(10):
        out.queue.pull(memoryview(buf))
    out.apu.t += 70224
    frame = int(70224 / out.apu.cycles_per_sample)
    out.end_frame()
    chunks = list(out.queue._chunks)
    assert len(chunks) == 2
    assert abs(len(chunks[1]) // 4 - frame) <= 2     # the frame is last
    assert len(chunks[0]) > len(chunks[1])           # the silence before it


class _Device:
    def __init__(self):
        self.paused = []

    def pause(self, value):
        self.paused.append(value)


def test_debugger_pause_stops_the_sound_and_keeps_nothing_from_stepping():
    """Paused in the debugger: the device stops and stepping renders nothing;
    on resume the buffer restarts at its target, with no backlog of samples."""
    from src.audio import AudioOutput, TARGET
    out = AudioOutput(Memory().apu)
    out.device = _Device()
    out.apu.start_rendering()
    out._last_t = out.apu.t
    out.set_paused(True)
    assert out.device.paused == [1] and not out.apu.rendering
    for _ in range(30):                     # single steps and frame steps
        out.apu.t += 70224
        out.apu.render(out.apu.t)
    out.toggle_mute()
    out.toggle_mute()                       # muting and unmuting while paused
    assert not out.apu.rendering
    out.set_paused(False)
    assert out.device.paused == [1, 0] and out.apu.rendering
    assert out.queue.fill() == TARGET
    out.apu.t += 70224
    out.end_frame()
    assert TARGET < out.queue.fill() < TARGET + 900


def test_queue_counts_bytes_of_an_array():
    """The APU hands over an array of 16-bit samples: 2 bytes each."""
    from array import array
    q = SampleQueue()
    q.push(array("h", [1, -1, 2, -2]))
    assert q.queued == 8 and q.fill() == 2
    buf = bytearray(8)
    q.pull(memoryview(buf))
    assert q.queued == 0 and q.underruns == 0
    assert array("h", bytes(buf)).tolist() == [1, -1, 2, -2]


def test_queue_hands_out_samples_in_order_then_silence():
    q = SampleQueue()
    q.push(bytes(range(1, 9)))
    q.push(bytes(range(9, 13)))
    buf = bytearray(10)
    q.pull(memoryview(buf))
    assert bytes(buf) == bytes(range(1, 11))
    buf = bytearray(6)
    q.pull(memoryview(buf))
    assert bytes(buf) == bytes([11, 12, 0, 0, 0, 0])
    assert q.underruns == 1 and q.queued == 0


@pytest.mark.parametrize("drift", [-0.003, -0.001, 0.0, 0.002, 0.004])
def test_rate_control_keeps_the_buffer_near_its_target(drift):
    """A simulated sound card whose crystal runs `drift` fast or slow against
    a perfectly paced emulator: after settling, the buffer stays near its
    target and never runs dry."""
    fill = float(TARGET)
    per_frame = 48000 * FRAME / 4194304
    card_per_frame = per_frame * (1 + drift)
    low = []
    for frame in range(3000):
        fill += per_frame * rate_ratio(fill)
        fill -= card_per_frame
        assert fill > 0
        if frame > 1500:
            low.append(fill)
    assert min(low) > TARGET * 0.1
    assert max(low) < TARGET * 1.9
