"""Frame pacing (src/pacing.py) on a simulated clock: the hardware's average
rate whatever the sleep error, no burst after falling behind, and the shown fps."""
import os
import random
import time

import pytest

from src.pacing import FRAME_SECONDS, FramePacer


class FakeTime:
    """A clock whose sleeps overshoot by a random amount, and frames that take
    `work` seconds of emulation."""

    def __init__(self, seed=0, overshoot=0.002):
        self.t = 1000.0
        self.rng = random.Random(seed)
        self.overshoot = overshoot
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, s):
        assert s > 0
        self.sleeps.append(s)
        self.t += s + self.rng.uniform(0, self.overshoot)


def run(pacer, fake, frames, work):
    starts = []
    for i in range(frames):
        fake.t += work(i)
        pacer.wait()
        starts.append(fake.t)
    return starts


def test_the_frame_period_is_the_hardware_one():
    assert FRAME_SECONDS == pytest.approx(1 / 59.7275, rel=1e-5)


@pytest.mark.parametrize("seed", range(5))
def test_sleep_errors_do_not_add_up(seed):
    fake = FakeTime(seed, overshoot=0.003)          # up to 3 ms late on every sleep
    pacer = FramePacer(clock=fake.clock, sleep=fake.sleep)
    starts = run(pacer, fake, 3000, lambda i: 0.005)
    rate = (len(starts) - 1) / (starts[-1] - starts[0])
    assert rate == pytest.approx(59.7275, abs=0.01)
    # No frame starts early, and none drifts more than one sleep error late
    first = starts[0]
    for i, s in enumerate(starts):
        assert -1e-9 <= s - (first + i * FRAME_SECONDS) <= 0.003 + 1e-9


def test_a_slow_game_runs_unpaced_without_sleeping():
    fake = FakeTime()
    pacer = FramePacer(clock=fake.clock, sleep=fake.sleep)
    run(pacer, fake, 300, lambda i: 0.020)          # 50 frames per second of work
    assert not fake.sleeps
    assert pacer.fps() == pytest.approx(50, rel=1e-6)


def test_no_burst_after_a_stall():
    """A host stall (window dragged, debugger busy) longer than max_behind:
    pacing starts again from now instead of running missed frames back to back."""
    fake = FakeTime(overshoot=0)
    pacer = FramePacer(clock=fake.clock, sleep=fake.sleep)
    starts = run(pacer, fake, 200, lambda i: 1.0 if i == 100 else 0.001)
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert all(g >= FRAME_SECONDS - 1e-9 for g in gaps[101:])


def test_a_short_delay_is_made_up():
    """Within max_behind, late frames are made up, so the average stays exact."""
    fake = FakeTime(overshoot=0)
    pacer = FramePacer(clock=fake.clock, sleep=fake.sleep)
    starts = run(pacer, fake, 600, lambda i: 0.05 if i == 100 else 0.001)
    assert starts[-1] - starts[0] == pytest.approx(599 * FRAME_SECONDS, abs=1e-6)


def test_fps_reading():
    fake = FakeTime(overshoot=0)
    pacer = FramePacer(clock=fake.clock, sleep=fake.sleep)
    assert pacer.fps() == 0.0
    run(pacer, fake, 120, lambda i: 0.001)
    assert pacer.fps() == pytest.approx(59.7275, abs=1e-3)


@pytest.mark.skipif(os.environ.get("CI") == "true", reason="real-time check")
def test_real_clock_rate():
    """With the real clock and time.sleep: 90 frames take 90 frame periods."""
    pacer = FramePacer()
    pacer.wait()
    t0 = time.perf_counter()
    for _ in range(90):
        pacer.wait()
    rate = 90 / (time.perf_counter() - t0)
    assert rate == pytest.approx(59.7275, abs=0.6)
