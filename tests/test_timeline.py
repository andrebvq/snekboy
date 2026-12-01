"""Debugger timeline (src/debugger/timeline.py): a captured frame must not
change emulation, and what it records must match the PPU and the CPU."""
import random

import pytest

from src.cpu import CPU
from src.memory import Memory
from src.ppu import LINE0_DELAY
from src.debugger import BreakpointHit, Recorder
from src.debugger.timeline import capture_frame, cycles_to_frame_start
from test_debugger import _cpu, FRAME
from test_lazy_sync import _regs, _world


def _program(code, setup=b""):
    """A ROM running `code` at 0x0150 after `setup`; vectors 0x40-0x60 RETI."""
    rom = bytearray(0x8000)
    for v in (0x40, 0x48, 0x50, 0x58, 0x60):
        rom[v] = 0xD9
    body = bytes(setup) + bytes(code)
    rom[0x150:0x150 + len(body)] = body
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x0150
    return cpu


def _busy_scene(cpu, seed):
    """Sprites, fine scroll and the window, so drawing lengths vary by line."""
    rng = random.Random(seed)
    d = cpu.memory._data
    for i in range(40):
        a = 0xFE00 + 4 * i
        d[a], d[a + 1] = rng.randrange(0, 170), rng.randrange(0, 176)
    d[0xFF43] = rng.randrange(256)
    d[0xFF4A], d[0xFF4B] = rng.randrange(0, 100), rng.randrange(7, 120)
    d[0xFF40] = 0x80 | 0x20 | 0x02 | 0x01 | (0x04 if seed % 2 else 0)


def _at_frame_start(cpu):
    cpu.run_until_cycle(cpu.total_cycles + cycles_to_frame_start(cpu))
    return cpu.total_cycles


# --- no effect on emulation ---------------------------------------------------------

@pytest.mark.parametrize("seed", range(4))
def test_capture_leaves_the_same_state_as_a_plain_run(seed):
    a, b = _cpu(seed), _cpu(seed)
    for cpu in (a, b):
        _busy_scene(cpu, seed)
    end = 3 * FRAME + 1234 * seed
    a.run_until_cycle(end)
    b.run_until_cycle(end)
    for _ in range(2):
        start = _at_frame_start(a)
        capture_frame(a, start + FRAME)
        b.run_until_cycle(start + FRAME)
        assert (_regs(a), _world(a)) == (_regs(b), _world(b))
    for cpu in (a, b):                          # and carries on the same afterwards
        cpu.run_until_cycle(cpu.total_cycles + 2 * FRAME)
    assert (_regs(a), _world(a)) == (_regs(b), _world(b))
    assert not {"_advance", "_service_interrupt", "_request_interrupt"} & set(a.__dict__)
    assert "step" not in a.ppu.__dict__
    assert a.ppu.interrupt_callback == a._request_interrupt
    assert a.memory.joypad.interrupt_callback == a._request_interrupt
    assert not {"read_byte", "write_byte"} & set(a.memory.__dict__)
    assert "_render_scanline" not in a.ppu.__dict__


def test_existing_wrappers_are_put_back():
    """A write breakpoint's wrapper is underneath during the capture and is
    restored afterwards (and still stops the run)."""
    cpu = _cpu(2)
    rec = Recorder(cpu)
    rec.attach()
    rec.toggle_watch(0xC000)
    watched = cpu.memory.write_byte
    with pytest.raises(BreakpointHit) as hit:
        capture_frame(cpu, cpu.total_cycles + FRAME, rec)
    assert "write $C000" in hit.value.args[0]
    tl = hit.value.timeline
    assert not tl.complete and tl.samples
    assert cpu.memory.write_byte is watched
    rec.detach()
    assert "write_byte" not in cpu.memory.__dict__


def test_cycles_to_frame_start():
    """Running that far lands on line 0, within the instruction that crosses it."""
    for seed in range(4):
        cpu = _cpu(seed)
        for k in range(6):
            cpu.run_until_cycle(cpu.total_cycles + 9001 * (k + 1))
            _at_frame_start(cpu)
            assert cpu.ppu.ly == 0 and cpu.ppu.cycle_counter < 24, (seed, k, cpu.ppu.cycle_counter)
    cpu.memory._data[0xFF40] &= 0x7F
    cpu.run_until_cycle(cpu.total_cycles + 100)
    assert cycles_to_frame_start(cpu) == 0                       # LCD off: start now


# --- what is recorded ---------------------------------------------------------------

@pytest.mark.parametrize("seed", range(4))
def test_modes_match_the_ppu(seed):
    cpu = _cpu(seed)
    _busy_scene(cpu, seed)
    cpu.run_until_cycle(FRAME)
    start = _at_frame_start(cpu)
    tl = capture_frame(cpu, start + FRAME)
    # The run starts and ends on instruction boundaries, so a few M-cycles past one frame
    assert tl.complete and FRAME <= len(tl.samples) < FRAME + 32
    rows = {}
    for ly, dot, mode, *_ in tl.samples[:FRAME]:               # each dot of a frame once
        rows.setdefault(ly, []).append((dot, mode))
    rows = {ly: [m for _, m in sorted(v)] for ly, v in rows.items()}
    assert sorted(rows) == list(range(154)) and all(len(m) == 456 for m in rows.values())
    assert len(tl.lines) == 144
    lengths = set()
    for ly in range(144):
        modes = rows[ly]
        oam = 80 + LINE0_DELAY if ly == 0 else 80                     # OAM search: 80 dots (76 on line 0)
        assert modes[:oam] == [2] * oam
        drawing = modes.count(3)
        exact = tl.lines[ly]["length"]
        assert drawing == exact, (ly, drawing, exact)                 # exact to the dot
        assert modes == [2] * oam + [3] * drawing + [0] * (456 - oam - drawing)
        lengths.add(exact)
        info = tl.lines[ly]
        assert exact == 172 + info["fine"] + info["window"] + info["sprites"]
    assert len(lengths) > 1                                       # the scene does vary them
    assert all(m == [1] * 456 for ly, m in rows.items() if ly >= 144)


@pytest.mark.parametrize("seed", range(3))
def test_access_positions_match_a_plain_run(seed):
    """Each I/O access is recorded at the line and dot the PPU is on when the
    access happens in a normal run, with the same value."""
    a, b = _cpu(seed), _cpu(seed)
    for cpu in (a, b):
        _busy_scene(cpu, seed)
        cpu.run_until_cycle(FRAME)
    start = _at_frame_start(a)
    _at_frame_start(b)
    tl = capture_frame(a, start + FRAME)
    seen = []
    orig = b.memory.read_byte

    def logged(address):
        value = orig(address)
        if address in (0xFF44, 0xFF04):                # what the program itself reads
            seen.append((b.ppu.ly, b.ppu.cycle_counter, address, value))
        return value
    b.memory.read_byte = logged
    b.run_until_cycle(start + FRAME)
    del b.memory.read_byte
    recorded = [(ly, dot, addr, value) for t, ly, dot, pc, addr, value, w, bl in tl.accesses
                if addr in (0xFF44, 0xFF04)]
    assert len(recorded) > 10 and recorded == seen
    for t, ly, dot, pc, addr, value, w, bl in tl.accesses:
        if addr in (0xFF44, 0xFF04):
            assert pc == (0x0159 if addr == 0xFF44 else 0x015C)


def test_blocked_vram_reads_are_marked():
    """LD A,(8000) in a loop: reads during drawing return $FF and are marked
    blocked; reads elsewhere are not."""
    cpu = _program([0xFA, 0x00, 0x80, 0x18, 0xFB])       # LD A,($8000); JR -5
    cpu.memory._data[0x8000] = 0x5A
    cpu.run_until_cycle(FRAME)
    start = _at_frame_start(cpu)
    tl = capture_frame(cpu, start + FRAME)
    mode_at = {t: s[2] for t, s in enumerate(tl.samples)}       # mode during each dot
    blocked = [a for a in tl.accesses if a[7]]
    free = [a for a in tl.accesses if not a[7]]
    assert blocked and free
    assert all(a[5] == 0xFF for a in blocked) and all(a[5] == 0x5A for a in free)
    assert all(a[4] == 0x8000 and a[3] == 0x0150 for a in tl.accesses)
    # A blocked read happens while drawing (or in the 4 dots VRAM locks before it)
    assert all(mode_at.get(a[0]) == 3 or mode_at.get(a[0] + 4) == 3 for a in blocked)
    assert all(mode_at.get(a[0]) in (0, 1) or 76 > a[2] for a in free)


def test_stat_interrupt_on_the_lyc_line():
    """LYC = 40 with the LY=LYC STAT source: the STAT request is at line 40 and
    the dispatch to 0048 follows it."""
    setup = [0x3E, 40, 0xE0, 0x45,        # LYC = 40
             0x3E, 0x40, 0xE0, 0x41,      # STAT: LY=LYC source
             0x3E, 0x02, 0xE0, 0xFF,      # IE = STAT
             0xAF, 0xE0, 0x0F,            # IF = 0
             0xFB]                        # EI
    cpu = _program([0x00, 0x18, 0xFD], setup)       # 0160: NOP; JR -3
    cpu.run_until_cycle(FRAME)
    start = _at_frame_start(cpu)
    tl = capture_frame(cpu, start + FRAME)
    req = [e for e in tl.events if e[3] == "request STAT"]
    disp = [e for e in tl.events if e[3].startswith("dispatch STAT")]
    lyc = [e for e in tl.events if e[3].startswith("LY = LYC")]
    assert [(e[1], e[2]) for e in req] == [(40, 0)]               # as line 40 starts
    assert [(e[1], e[2]) for e in lyc] == [(40, 0)]
    assert len(disp) == 1 and disp[0][0] >= req[0][0] and disp[0][0] - req[0][0] <= 16
    assert disp[0][3] == "dispatch STAT -> 0048"
    vb = [e for e in tl.events if e[3] == "VBlank starts"]
    assert [(e[1], e[2]) for e in vb] == [(144, 0)]
    # IE has only STAT, so the VBlank bit set a frame earlier is still pending:
    # the new request is shown as such
    assert [(e[1], e[2]) for e in tl.events if e[3] == "request VBlank (already pending)"] == [(144, 0)]
    # The CPU's own IF write (in setup) is never reported as a request
    cpu2 = _program([0x3E, 0x04, 0xE0, 0x0F, 0x18, 0xFA])      # LD A,4; LDH (IF),A; JR
    tl2 = capture_frame(cpu2, cpu2.total_cycles + FRAME)
    assert not [e for e in tl2.events if e[3] == "request Timer"]


# --- window (headless) --------------------------------------------------------------

def test_timeline_tab(monkeypatch):
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    pygame = pytest.importorskip("pygame")
    pygame.init()
    pygame.display.set_mode((160, 144))
    from src.debugger.window import DebuggerWindow, LIVE_EVERY
    cpu = _cpu(3)
    rec = Recorder(cpu)
    rec.attach()
    cpu.run_until_cycle(FRAME)
    try:
        win = DebuggerWindow(cpu, rec)
    except pygame.error as e:
        pytest.skip(f"no second window on this video driver: {e}")
    Ev = lambda t, **kw: pygame.event.Event(t, window=win.window, **kw)
    key = lambda k: win.handle_event(Ev(pygame.KEYDOWN, key=k))
    assert key(pygame.K_F4) and win.tab == "timeline"
    win.update(True, 1, 0.0)                                      # nothing captured yet
    assert key(pygame.K_c) and win.commands == ["capture"]
    win.commands.clear()
    # C typed in the game window is a game key, not a capture
    assert not win.handle_event(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_c, window=None))
    win.timeline = capture_frame(cpu, _at_frame_start(cpu) + FRAME, rec)
    win.mouse = (60 + 2 * 120, 200)
    win.update(True, 1, 0.0)
    live = next(a for r, a in win._clicks if r.collidepoint(r.center) and getattr(a, "__name__", "") == "_toggle_live")
    live()
    assert win.live and win.live_due(LIVE_EVERY) and not win.live_due(LIVE_EVERY + 1)
    win.tab = "cpu"
    assert not win.live_due(LIVE_EVERY)                           # only while the tab is shown
    win.tab = "timeline"
    win._set_list("accesses")()
    win.update(True, 1, 0.0)
    win.handle_event(Ev(pygame.MOUSEWHEEL, x=0, y=-1))
    assert win.list_top == 3
    rec.detach()
    win.close()


def test_events_are_exact_to_the_dot():
    """Mode changes and STAT requests at the PPU's own dots: with the HBlank
    STAT source, each request is at the dot drawing ends on that line."""
    cpu = _program([0x00, 0x18, 0xFD], [0x3E, 0x08, 0xE0, 0x41])     # STAT: HBlank source
    _busy_scene(cpu, 1)
    cpu.run_until_cycle(FRAME)
    start = _at_frame_start(cpu)
    tl = capture_frame(cpu, start + FRAME)
    req = {e[1]: e[2] for e in tl.events if e[3].startswith("request STAT")}
    assert len(req) >= 140
    for ly, dot in req.items():
        if ly < 144 and ly in tl.lines:
            assert dot == (80 + LINE0_DELAY if ly == 0 else 80) + tl.lines[ly]["length"], ly
    assert any(d % 4 for d in req.values())          # not only at multiples of 4
