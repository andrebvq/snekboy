"""Frame timeline: what the PPU, timer and CPU do in one frame, dot by dot.

capture_frame() runs the emulator up to a target cycle in a recording mode:
plain step() calls (no lazy sync), with the timer advanced one M-cycle and
the PPU one dot at a time. After every dot it compares the hardware state with
the one before and records the changes at the PPU's line and dot. Interrupt
requests are recorded as they are made, including requests for an interrupt
that is already pending. CPU accesses to
video memory, OAM and the hardware registers are recorded as they happen;
the core brings the PPU up to date before each of them, so their position is
exact. All recording is done through temporary wrappers on instance methods,
removed when the capture ends. Without a capture nothing here runs.
"""
from src.debugger.disasm import addr_name

MODE_NAMES = ("HBlank", "VBlank", "OAM search", "drawing")
_MISSING = object()
INT_NAMES = ("VBlank", "STAT", "Timer", "Serial", "Joypad")


def _watched(address: int) -> bool:
    """Accesses worth recording: VRAM, OAM and the hardware registers."""
    return 0x8000 <= address < 0xA000 or 0xFE00 <= address < 0xFF80 or address == 0xFFFF


class Timeline:
    """The result of one capture.

    samples: one per dot, (ly, dot, mode, stat_line, halted, dma, lcd_on):
             the dot and the state during it.
    lines:   ly -> mode-3 details for the lines drawn (length and its parts).
    accesses: (t, ly, dot, pc, address, value, is_write, blocked)
    events:  (t, ly, dot, text) in time order: interrupts requested and
             dispatched, LY=LYC, mode changes into VBlank, DMA, HALT.
             (ly, dot) is the PPU's position as the event happens: a change
             made by a dot shows at the position after it.
    t counts T-cycles from the start of the capture.
    """

    def __init__(self, start_cycle):
        self.start_cycle = start_cycle
        self.samples = []
        self.lines = {}
        self.accesses = []
        self.events = []
        self.complete = False

    @property
    def cycles(self):
        return len(self.samples)

    def summary(self):
        blocked = sum(1 for a in self.accesses if a[7])
        req = sum(1 for e in self.events if e[3].startswith("request"))
        disp = sum(1 for e in self.events if e[3].startswith("dispatch"))
        m3 = [v["length"] for v in self.lines.values()]
        text = (f"{len(self.accesses)} accesses ({blocked} blocked), "
                f"{req} interrupt requests, {disp} dispatched")
        if m3:
            text += f", drawing {min(m3)}-{max(m3)} dots per line"
        return text


class _Recorder:
    """Installs the wrappers for one capture and fills a Timeline."""

    def __init__(self, cpu, timeline):
        self.cpu, self.tl = cpu, timeline
        self.now = 0                    # dots of PPU time since the start
        self.pc = cpu.registers._pc     # instruction being executed
        self.hardware = 0               # >0 while the CPU core itself touches registers
        self._prev = self._state()

    # -- state comparison after each M-cycle --------------------------------------
    def _state(self):
        cpu, ppu, d = self.cpu, self.cpu.ppu, self.cpu.memory._data
        return (ppu._phase if ppu._lcd_on else -1, ppu._stat_line,
                bool(d[0xFF41] & 0x04), cpu.halted, cpu.memory._dma_active)

    def observe(self, ly, dot):
        """One dot has run, the dot `dot` of line `ly`."""
        self.now += 1
        cpu, ppu = self.cpu, self.cpu.ppu
        state = self._state()
        mode, stat, coincide, halted, dma = state
        p_mode, p_stat, p_coincide, p_halted, p_dma = self._prev
        self.tl.samples.append((ly, dot, p_mode, p_stat, p_halted, p_dma, p_mode != -1))
        if state != self._prev:
            ly, dot = ppu.ly, ppu.cycle_counter
            ev = self.tl.events
            if coincide and not p_coincide:
                ev.append((self.now, ly, dot, f"LY = LYC ({cpu.memory._data[0xFF45]})"))
            if mode == 1 and p_mode != 1:
                ev.append((self.now, ly, dot, "VBlank starts"))
            if mode == -1 and p_mode != -1:
                ev.append((self.now, ly, dot, "LCD off"))
            if dma != p_dma:
                ev.append((self.now, ly, dot, "OAM DMA " + ("starts" if dma else "ends")))
            if halted != p_halted:
                ev.append((self.now, ly, dot, "CPU halts" if halted else "CPU wakes"))
        self._prev = state

    # -- wrappers -------------------------------------------------------------------
    WRAPPED = (("cpu", ("_advance", "_service_interrupt", "_request_interrupt")),
               ("memory", ("read_byte", "write_byte")),
               ("ppu", ("step", "interrupt_callback", "_render_scanline",
                        "_render_window_scanline", "_render_sprites_scanline")),
               ("joypad", ("interrupt_callback",)))

    def _objects(self):
        return {"cpu": self.cpu, "memory": self.cpu.memory, "ppu": self.cpu.ppu,
                "joypad": self.cpu.memory.joypad}

    def install(self):
        cpu, mem, ppu = self.cpu, self.cpu.memory, self.cpu.ppu
        rec = self
        # What each attribute was before (an instance wrapper, e.g. a write
        # breakpoint, or nothing), to put back exactly when the capture ends
        objs = self._objects()
        self._saved = [(objs[o], n, objs[o].__dict__.get(n, _MISSING)) for o, names in self.WRAPPED for n in names]
        orig_advance = cpu._advance

        def advance(t):
            rec.hardware += 1
            try:
                for _ in range(t >> 2):
                    orig_advance(4)
            finally:
                rec.hardware -= 1
        cpu._advance = advance

        orig_step = ppu.step

        def step(cycles):
            for _ in range(cycles):
                ly, dot = ppu.ly, ppu.cycle_counter
                orig_step(1)
                rec.observe(ly, dot)
        ppu.step = step

        orig_request = cpu._request_interrupt

        def request(bit):
            pending = mem._data[0xFF0F] & (1 << bit)
            rec.tl.events.append((rec.now, ppu.ly, ppu.cycle_counter,
                                  f"request {INT_NAMES[bit]}" + (" (already pending)" if pending else "")))
            orig_request(bit)
        cpu._request_interrupt = ppu.interrupt_callback = mem.joypad.interrupt_callback = request

        orig_read, orig_write = mem.read_byte, mem.write_byte

        # Anything a CPU access sets off (a STAT write raising the interrupt,
        # say) counts as hardware: it shows as an event, not as an access.
        def read_byte(address):
            if rec.hardware or not _watched(address):
                return orig_read(address)
            blocked = rec._read_blocked(address)
            rec.hardware += 1
            try:
                value = orig_read(address)
            finally:
                rec.hardware -= 1
            rec._access(address, value, False, blocked)
            return value

        def write_byte(address, value):
            if rec.hardware or not _watched(address):
                return orig_write(address, value)
            blocked = rec._write_blocked(address)
            rec.hardware += 1
            try:
                orig_write(address, value)
            finally:
                rec.hardware -= 1
            rec._access(address, value & 0xFF, True, blocked)
        mem.read_byte, mem.write_byte = read_byte, write_byte

        orig_service = cpu._service_interrupt

        def service():
            ly, dot = ppu.ly, ppu.cycle_counter
            t = rec.now
            rec.hardware += 1
            try:
                orig_service()
            finally:
                rec.hardware -= 1
            vector = cpu.registers._pc
            name = INT_NAMES[(vector - 0x40) // 8] if vector in (0x40, 0x48, 0x50, 0x58, 0x60) else "cancelled"
            rec.tl.events.append((t, ly, dot, f"dispatch {name} -> {vector:04X}"))
            rec._prev = rec._state()
        cpu._service_interrupt = service

        orig_render = ppu._render_scanline
        orig_window = ppu._render_window_scanline
        orig_sprites = ppu._render_sprites_scanline
        parts = {}

        def window(ly, lcdc):
            drawn = orig_window(ly, lcdc)
            parts["window"] = 6 if drawn else 0
            return drawn

        def sprites(ly, lcdc, scx=0):
            penalty = orig_sprites(ly, lcdc, scx)
            parts["sprites"] = penalty
            return penalty

        def render(ly):
            parts.clear()
            penalty = orig_render(ly)
            d = mem._data
            height = 16 if d[0xFF40] & 0x04 else 8
            on_line = sum(1 for a in range(0xFE00, 0xFEA0, 4) if d[a] - 16 <= ly < d[a] - 16 + height)
            rec.tl.lines[ly] = {"length": 172 + penalty, "fine": d[0xFF43] & 7,
                                "window": parts.get("window", 0), "sprites": parts.get("sprites", 0),
                                "sprite_count": min(on_line, 10), "sprites_on_line": on_line}
            return penalty
        ppu._render_scanline, ppu._render_window_scanline = render, window
        ppu._render_sprites_scanline = sprites

    def uninstall(self):
        for obj, name, before in self._saved:
            if before is _MISSING:
                obj.__dict__.pop(name, None)
            else:
                setattr(obj, name, before)

    # -- accesses -------------------------------------------------------------------
    def _access(self, address, value, is_write, blocked):
        ppu = self.cpu.ppu
        self.tl.accesses.append((self.now, ppu.ly, ppu.cycle_counter, self.pc, address, value, is_write, blocked))

    def _lcd_on(self):
        mem = self.cpu.memory
        return bool(mem._data[0xFF40] & 0x80) and not mem._bypass_ppu_restrictions

    def _read_blocked(self, a):
        mem, ppu = self.cpu.memory, self.cpu.ppu
        if mem._dma_active and 0xFE00 <= a <= 0xFEFF:
            return True
        if not self._lcd_on():
            return False
        return (0xFE00 <= a <= 0xFEFF and ppu.oam_locked) or (0x8000 <= a <= 0x9FFF and ppu.vram_locked)

    def _write_blocked(self, a):
        mem, ppu = self.cpu.memory, self.cpu.ppu
        if mem._dma_active and 0xFE00 <= a <= 0xFEFF:
            return True
        if not self._lcd_on():
            return False
        return (0xFE00 <= a <= 0xFE9F and ppu.oam_write_locked) or \
            (0x8000 <= a <= 0x9FFF and ppu.vram_write_locked)


def capture_frame(cpu, target, recorder=None):
    """Run to `target` (a total_cycles value) while recording a Timeline.
    Breakpoints of `recorder` (the debugger's Recorder) still stop the run: the
    BreakpointHit propagates with the partial timeline in its .timeline."""
    tl = Timeline(cpu.total_cycles)
    rec = _Recorder(cpu, tl)
    hook = recorder.hook if recorder is not None else None
    if cpu._lag:
        cpu._settle_lag()
    start = cpu.total_cycles
    rec.install()
    try:
        while cpu.total_cycles < target:
            if hook is not None and not cpu.halted:
                hook()
            rec.pc = cpu.registers._pc
            if cpu.halted or cpu.stopped or cpu.locked:     # no CPU accesses, only hardware
                rec.hardware += 1
                try:
                    cpu.step()
                finally:
                    rec.hardware -= 1
            else:
                cpu.step()
            while rec.now < cpu.total_cycles - start:   # time the PPU did not see (LCD off)
                rec.observe(cpu.ppu.ly, cpu.ppu.cycle_counter)
        tl.complete = True
    except Exception as e:
        e.timeline = tl
        raise
    finally:
        rec.uninstall()
    return tl


def cycles_to_frame_start(cpu):
    """T-cycles until the PPU starts line 0 again (0 if the LCD is off)."""
    ppu = cpu.ppu
    if not ppu._lcd_on:
        return 0
    return ((153 - ppu.ly) * 456 + 456 - ppu.cycle_counter) % 70224


def describe_access(a):
    t, ly, dot, pc, address, value, is_write, blocked = a
    what = f"{'write' if is_write else 'read '} {addr_name(address)} {'=' if is_write else '->'} ${value:02X}"
    return f"{what}{'  BLOCKED' if blocked else ''}  by {pc:04X}"
