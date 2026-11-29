"""Frame pacing at the Game Boy's own rate.

The DMG shows one frame every 70,224 T-cycles of its 4,194,304 Hz clock:
59.7275 frames per second, 16.7427 ms per frame. pygame's Clock.tick(60)
waits a whole number of milliseconds (16), which gave about 62 frames per
second, so games ran about 4% fast.

FramePacer keeps a deadline that advances by exactly one frame period per
frame. Each wait sleeps until the deadline. Sleeping always overshoots a
little, but the next deadline is counted from the previous deadline, not
from when the sleep ended, so the error does not add up: over any stretch
the average rate is the hardware's."""
import time
from collections import deque

FRAME_SECONDS = 70224 / 4194304


class FramePacer:
    def __init__(self, period=FRAME_SECONDS, clock=time.perf_counter, sleep=time.sleep,
                 max_behind=0.1):
        """max_behind: if a frame ends this many seconds after its deadline
        (a slow game, a pause in the host), the pacer starts again from now
        instead of running the missed frames back to back."""
        self.period = period
        self._clock = clock
        self._sleep = sleep
        self._max_behind = max_behind
        self._deadline = None
        self._starts = deque(maxlen=61)

    def wait(self):
        """Call once per frame, after it is shown: returns when the next one is due."""
        now = self._clock()
        deadline = self._deadline
        if deadline is None or now - deadline > self._max_behind:
            deadline = now
        elif deadline > now:
            self._sleep(deadline - now)
            now = self._clock()
        self._starts.append(now)
        self._deadline = deadline + self.period

    def fps(self):
        """Frames per second over the last 60 frames (0 until there are two)."""
        s = self._starts
        if len(s) < 2 or s[-1] == s[0]:
            return 0.0
        return (len(s) - 1) / (s[-1] - s[0])
