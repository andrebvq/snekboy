"""APU (0.9.10): the frame sequencer's timing, lazy rendering against a
cycle-by-cycle reference, the anti-aliasing filter against numeric
integration, and the rate control that keeps the sound card fed.

The register behaviour itself (lengths, trigger, sweep, power) is checked by
Blargg's dmg_sound ROMs 01-08 and 11, run by the test-ROM harness."""
import random

import pytest

from src.apu import APU, DUTY, SCALE, Square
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

REGS = [0xFF10, 0xFF11, 0xFF12, 0xFF13, 0xFF14, 0xFF16, 0xFF17, 0xFF18, 0xFF19, 0xFF24, 0xFF25]


def _script(rng, length):
    """Random writes at random times; triggers and audible settings common."""
    events = []
    t = 0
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
            v = rng.choice([0xFF, 0x33, 0x12, 0x21, rng.randrange(256)])
        else:
            v = rng.randrange(256)
        events.append((t, reg, v))
    return events


def _reference(seed, length=40000, step=4194304 / 48000):
    """Drive one APU one T-cycle at a time; follow each square channel's duty
    step with its own counter (reloaded with the period current at the
    reload, as on the hardware) and sample every channel's value at each
    sample time. Returns the reference samples and the APU's own."""
    rng = random.Random(seed)
    mem = Memory()
    apu = mem.apu
    apu.post_boot()
    mem._data[0xFF24], mem._data[0xFF25] = 0x77, 0xFF  # full volume, both channels both sides
    apu.filter = False
    apu.cycles_per_sample = step
    apu.start_rendering()
    script = _script(rng, length)
    ref_pos = [0, 0]
    ref_timer = [apu.ch1.period(), apu.ch2.period()]
    apu.ch1.next_edge, apu.ch2.next_edge = ref_timer[:]
    apu.ch1.pos = apu.ch2.pos = 0
    out = []
    next_sample = 0.0
    events = iter(script)
    ev = next(events, None)
    d = mem._data
    for t in range(length):
        apu.t = t
        if t and t % 8192 == 0:
            apu.tick(t)
        for i, c in enumerate((apu.ch1, apu.ch2)):      # a duty step due now, old period
            if t == ref_timer[i]:
                ref_pos[i] = (ref_pos[i] + 1) & 7
                ref_timer[i] = t + c.period()
        while ev is not None and ev[0] == t:
            mem.write_byte(ev[1], ev[2])
            if ev[1] in (0xFF14, 0xFF19) and ev[2] & 0x80 and apu.power:
                i = 0 if ev[1] == 0xFF14 else 1
                ref_timer[i] = t + (apu.ch1, apu.ch2)[i].period()    # trigger reloads
            ev = next(events, None)
        while next_sample < t + 1:                       # samples in [t, t+1)
            pan, nr50 = d[0xFF25], d[0xFF24]
            left = right = 0
            for i, c in enumerate((apu.ch1, apu.ch2)):
                v = 0
                if c.enabled and c.dac and c.vol:
                    v = c.vol if DUTY[c.duty][ref_pos[i]] else -c.vol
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


def test_most_reference_scripts_made_sound():
    assert sum(SOUNDED) >= len(SOUNDED) - 2 and len(SOUNDED) >= 10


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
    assert values == [0.0] * 20                         # 50% duty: mean 0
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
def test_envelope(nrx2, expect):
    mem = Memory()
    apu = mem.apu
    mem.write_byte(0xFF26, 0x00)
    mem.write_byte(0xFF26, 0x80)        # power on: the next step is 0
    mem.write_byte(0xFF17, nrx2)
    mem.write_byte(0xFF19, 0x80)        # trigger channel 2
    seen = [apu.ch2.vol]
    for _ in range(4):
        _ticks(apu, 8)                  # one envelope clock (step 7) per 8 ticks
        seen.append(apu.ch2.vol)
    assert seen == expect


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
