"""
Sound output: hands the APU's samples to the sound card at a steady rate.

Two clocks are involved. The emulator makes 59.73 frames per second by the
computer's clock (src/pacing.py); the sound card plays 48,000 samples per
second by its own crystal. They never agree exactly, so a fixed number of
samples per frame would slowly empty the buffer (gaps, crackles) or fill it
(growing delay).

Dynamic rate control keeps them together: the buffer is aimed at TARGET
samples, and each frame the APU makes slightly more samples when the buffer
is below that and slightly fewer when above, by at most MAX_ADJUST (0.5%).
A pitch change of 0.5% is below what the ear notices.

The sound card pulls samples through a callback that SDL runs on its own
thread; push() and the callback share a queue under a lock.
"""
import threading
from collections import deque

from src.apu import CLOCK, SAMPLE_RATE

TARGET = 2400               # samples per channel in the buffer: 50 ms
MAX_ADJUST = 0.005          # at most 0.5% more or fewer samples
MAX_FILL = 4 * TARGET       # beyond this, old samples are dropped (after a stall)


def rate_ratio(fill, target=TARGET, max_adjust=MAX_ADJUST):
    """Samples to make per frame, relative to the nominal 48,000 per second:
    proportional to how far the buffer is from its target, within the limit."""
    error = (target - fill) / target
    return 1.0 + max(-max_adjust, min(max_adjust, error * max_adjust))


class SampleQueue:
    """Bytes of 16-bit stereo samples, written by push() and read by the
    sound card's callback."""

    def __init__(self):
        self._chunks = deque()
        self._offset = 0                # bytes already taken from the first chunk
        self.queued = 0                 # bytes waiting
        self.underruns = 0              # callbacks that found too few samples
        self._lock = threading.Lock()

    def push(self, data):
        """Queue samples: bytes, or an array of 16-bit values."""
        data = data.tobytes() if hasattr(data, "tobytes") else bytes(data)
        with self._lock:
            self._chunks.append(data)
            self.queued += len(data)
            while self.queued > MAX_FILL * 4 and len(self._chunks) > 1:
                dropped = self._chunks.popleft()
                self.queued -= len(dropped) - self._offset
                self._offset = 0

    def pull(self, buffer):
        """Fill a writable buffer (memoryview); silence where none is queued."""
        size = len(buffer)
        pos = 0
        with self._lock:
            while pos < size and self._chunks:
                chunk = self._chunks[0]
                take = min(size - pos, len(chunk) - self._offset)
                buffer[pos:pos + take] = chunk[self._offset:self._offset + take]
                pos += take
                self._offset += take
                self.queued -= take
                if self._offset == len(chunk):
                    self._chunks.popleft()
                    self._offset = 0
        if pos < size:
            buffer[pos:size] = bytes(size - pos)
            self.underruns += 1

    def fill(self):
        """Samples per channel waiting to be played."""
        return self.queued // 4

    def clear(self):
        with self._lock:
            self._chunks.clear()
            self._offset = 0
            self.queued = 0


class AudioOutput:
    """The sound card, opened through SDL's audio device API in pygame 2."""

    def __init__(self, apu):
        self.apu = apu
        self.queue = SampleQueue()
        self.device = None
        self.muted = False
        self.error = None
        self._last_t = 0                # APU time at the last end_frame
        self._underruns = 0             # queue.underruns at the last end_frame
        self._paused = False            # the debugger has the game paused

    def open(self):
        """Start sound. Returns False (with self.error set) if no device could
        be opened; the emulator then runs silently."""
        try:
            import pygame
            from pygame._sdl2 import audio, sdl2
            pygame.mixer.quit()         # pygame.init() opens the device for its mixer
            sdl2.init_subsystem(sdl2.INIT_AUDIO)
            names = audio.get_audio_device_names(False)
            self.device = audio.AudioDevice(
                devicename=names[0] if names else "", iscapture=False,
                frequency=SAMPLE_RATE, audioformat=audio.AUDIO_S16, numchannels=2,
                chunksize=512, allowed_changes=0, callback=self._callback)
        except Exception as e:      # no pygame 2 audio API, no device, device busy
            self.error = str(e) or type(e).__name__
            self.device = None
            return False
        self.queue.push(bytes(TARGET * 4))      # start at the target: no gap at once
        self.apu.start_rendering()
        self._last_t = self.apu.t
        self.device.pause(0)
        return True

    def _callback(self, device, buffer):
        self.queue.pull(buffer)

    def end_frame(self):
        """After each emulated frame: send its samples and set how many the
        next frame makes."""
        if self.device is None:
            return
        if self.muted:                  # nothing rendered: silence of the same length
            n = int((self.apu.t - self._last_t) / self.apu.cycles_per_sample)
            data = bytes(n * 4)
        else:
            data = self.apu.take_samples().tobytes()
        self._last_t = self.apu.t
        q = self.queue
        if q.underruns != self._underruns:
            # The sound card ran dry (a stall, a game too slow for full
            # speed): start again from the target, as when the device opened.
            # Rate control alone would refill it at 0.5% per frame, about 10 s
            # with a thin buffer that keeps crackling. The silence goes in
            # before this frame's samples, joining the gap already heard, so
            # the sound resumes once, without a second gap after this frame.
            self._underruns = q.underruns
            after = q.fill() + len(data) // 4
            if after < TARGET // 2:
                q.push(bytes((TARGET - after) * 4))
        q.push(data)
        self.apu.cycles_per_sample = CLOCK / (SAMPLE_RATE * rate_ratio(q.fill()))

    def toggle_mute(self):
        """Muted, the APU stops computing samples (registers still run)."""
        self.muted = not self.muted
        if self.device is not None and not self._paused:
            if self.muted:
                self.apu.rendering = False
            else:
                self.apu.start_rendering()
                self._last_t = self.apu.t
        return self.muted

    def set_paused(self, paused):
        """The debugger paused or resumed the game. While paused, the sound
        card is stopped and stepping computes no samples, so nothing piles up;
        on resume, sound starts again from the current moment with the buffer
        at its target, as when the device opened."""
        if self.device is None or paused == self._paused:
            return
        self._paused = paused
        if paused:
            self.device.pause(1)
            self.apu.rendering = False
            return
        self.queue.clear()
        self.queue.push(bytes(TARGET * 4))
        self._underruns = self.queue.underruns
        if not self.muted:
            self.apu.start_rendering()
        self._last_t = self.apu.t
        self.device.pause(0)

    def close(self):
        if self.device is not None:
            self.device.pause(1)
            self.device.close()
            self.device = None
        self.apu.rendering = False
