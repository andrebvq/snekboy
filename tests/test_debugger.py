"""Debugger core (no window): the disassembler, breakpoints, single-stepping,
and that an open debugger does not change emulation."""
import random

import pytest

from src.cpu import CPU
from src.memory import Memory
from src.opcodes import OPCODES, CB_OPCODES
from src.debugger import BreakpointHit, Recorder, step_instruction, cycles_to_next_line
from src.debugger.disasm import disassemble, CB_NAMES, peek
from src.debugger import video
from src.ppu import PPU
from test_lazy_sync import _regs, _world

FRAME = 70224


def _cpu(seed):
    """A program that keeps running: reads LY and DIV, stores to WRAM, spins
    in a delay loop and sometimes halts, with timer and VBlank interrupts on.
    The timer rate and loop length depend on the seed."""
    rng = random.Random(seed)
    rom = bytearray(0x8000)
    rom[0x40] = rom[0x50] = 0xD9                                # RETI
    rom[0x150:0x16E] = bytes([
        0x3E, rng.choice([4, 5, 6, 7]), 0xE0, 0x07,             # LD A,tac; LDH (TAC),A
        0x3E, 0x05, 0xE0, 0xFF,                                 # LD A,5; LDH (IE),A
        0xFB,                                                   # EI
        0xF0, 0x44, 0x47, 0xF0, 0x04, 0xA8,                     # 0159: LDH A,(LY); LD B,A; LDH A,(DIV); XOR B
        0xEA, 0x00, 0xC0,                                       # LD ($C000),A
        0x0E, rng.randrange(1, 60), 0x0D, 0x20, 0xFD,           # LD C,n; DEC C; JR NZ,-3
        0xCB, 0x7F, 0x28, 0x01, 0x76,                           # BIT 7,A; JR Z,+1; HALT
        0x18, 0xEB,                                             # JR $0159
    ])
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.registers._pc = 0x0150
    return cpu


# --- disassembler ---------------------------------------------------------------

def _dis(*code, at=0x0200):
    mem = dict(enumerate(code, at))
    return disassemble(lambda a: mem.get(a, 0), at)


def test_lengths_match_the_opcode_table():
    for op, (name, length, *_) in OPCODES.items():
        if op != 0xCB:
            assert _dis(op, 0x12, 0x34)[0] == length, name
    assert _dis(0xCB, 0x7C)[0] == 2
    assert _dis(0xD3)[0] == 1                                   # illegal: one byte


def test_cb_names_follow_the_cpu_decoder():
    types = CPU()._op_types
    for cb in range(256):
        assert CB_NAMES[cb].split()[0] == types[('CB', cb)].name
    for cb, (name, *_) in CB_OPCODES.items():                   # the few spelled out in the table
        assert CB_NAMES[cb] == name


@pytest.mark.parametrize("code,text", [
    ((0x20, 0xFA), "JR NZ,$01FC"),                             # 0x0202 - 6
    ((0x18, 0x00), "JR $0202"),
    ((0xF0, 0x41), "LDH A,(STAT)"),
    ((0xE0, 0x46), "LDH (DMA),A"),
    ((0xFA, 0xA0, 0xC0), "LD A,($C0A0)"),
    ((0xEA, 0x0F, 0xFF), "LD (IF),A"),
    ((0xCD, 0x81, 0xFF), "CALL $FF81"),
    ((0xE8, 0xFE), "ADD SP,-2"),
    ((0xF8, 0x05), "LD HL,SP+5"),
    ((0x3E, 0x2F), "LD A,$2F"),
    ((0xFF,), "RST $38"),
    ((0xCB, 0x7C), "BIT 7,H"),
    ((0xCB, 0x36), "SWAP (HL)"),
    ((0x10, 0x00), "STOP"),
])
def test_operands_are_filled_in(code, text):
    assert _dis(*code)[1] == text


# --- breakpoints and stepping ------------------------------------------------------

def _to(cpu, target):
    """Plain stepping to target, as run_until_cycle does it."""
    while cpu.total_cycles < target:
        cpu.step(target)


def test_breakpoint_stops_exactly_before_its_instruction():
    """Frame runner + breakpoint must stop in the state that plain stepping
    reaches just before the same instruction; resuming must then finish
    exactly as an uninterrupted run."""
    hits = 0
    for seed in range(12):
        rng = random.Random(seed)
        start, end = rng.randrange(FRAME // 2, 2 * FRAME), 4 * FRAME
        ref = _cpu(seed)
        _to(ref, start)
        trail = []                                  # (pc, regs, world) before each instruction
        while ref.total_cycles < end and len(trail) < 400:
            if not ref.halted:
                trail.append((ref.registers._pc, _regs(ref), _world(ref)))
            ref.step(end)
        if len(trail) < 50:
            continue
        bp = trail[rng.randrange(20, len(trail))][0]
        expect = next(t for t in trail if t[0] == bp)

        cpu = _cpu(seed)
        cpu.run_until_cycle(start)
        rec = Recorder(cpu)
        rec.breakpoints.add(bp)
        cpu._on_instruction = rec.hook
        with pytest.raises(BreakpointHit):
            cpu.run_until_cycle(end)
        assert (_regs(cpu), _world(cpu)) == expect[1:], seed
        hits += 1

        rec.breakpoints.clear()
        rec.resume()
        cpu.run_until_cycle(end)
        _to(ref, end)
        assert (_regs(cpu), _world(cpu)) == (_regs(ref), _world(ref)), seed
    assert hits >= 8


def test_resume_passes_the_breakpoint_once():
    cpu = _cpu(3)
    rec = Recorder(cpu)
    cpu._on_instruction = rec.hook
    cpu.run_until_cycle(FRAME)
    rec.breakpoints.add(rec.recent[-1][1])          # an instruction in the running loop
    with pytest.raises(BreakpointHit):
        cpu.run_until_cycle(3 * FRAME)
    pc, cycles = cpu.registers._pc, cpu.total_cycles
    rec.resume()
    try:
        cpu.run_until_cycle(3 * FRAME)
    except BreakpointHit:
        assert cpu.total_cycles > cycles and cpu.registers._pc == pc   # stopped on a later visit


def test_open_debugger_does_not_change_emulation():
    for seed in range(6):
        plain, watched = _cpu(seed), _cpu(seed)
        rec = Recorder(watched)
        watched._on_instruction = rec.hook
        for f in range(1, 4):
            plain.run_until_cycle(f * FRAME)
            watched.run_until_cycle(f * FRAME)
            rec.end_frame()
            assert (_regs(plain), _world(plain)) == (_regs(watched), _world(watched))
        assert rec.recent and rec.last_counts


def test_single_steps_follow_the_executed_instructions():
    """Stepping one instruction at a time visits the same (cycle, pc) sequence
    the frame runner records."""
    for seed in range(8):
        run, stepped = _cpu(seed), _cpu(seed)
        rec = Recorder(run, size=None)              # keep every instruction
        run._on_instruction = rec.hook
        run.run_until_cycle(FRAME)
        seen = list(rec.recent)
        mine = Recorder(stepped, size=None)
        while len(mine.recent) < len(seen) and not stepped.locked:
            step_instruction(stepped, mine)
        assert list(mine.recent)[:len(seen)] == seen[:len(mine.recent)], seed


def test_line_step_moves_to_the_next_line():
    mem = Memory()
    rom = bytearray(0x8000)
    rom[0x100:0x102] = bytes([0x18, 0xFE])          # JR -2: spin
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    cpu.run_until_cycle(cpu.total_cycles + 12345)
    for _ in range(160):
        line = cpu.ppu.ly
        cpu.run_until_cycle(cpu.total_cycles + cycles_to_next_line(cpu))
        assert cpu.ppu.ly == (line + 1) % 154
        assert cpu.ppu.cycle_counter < 12               # overshoot: at most one JR


# --- window (headless, SDL dummy video driver) ----------------------------------------

def test_window_input_and_close(monkeypatch):
    """Clicks on code lines toggle breakpoints, typed hex adds one, ESC and the
    close button ask to close, and closing leaves no window behind."""
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    pygame = pytest.importorskip("pygame")
    pygame.init()
    pygame.display.set_mode((160, 144))
    from src.debugger.window import DebuggerWindow
    cpu = _cpu(1)
    rec = Recorder(cpu)
    cpu._on_instruction = rec.hook
    cpu.run_until_cycle(FRAME)
    rec.end_frame()
    try:
        win = DebuggerWindow(cpu, rec)
    except pygame.error as e:
        pytest.skip(f"no second window on this video driver: {e}")
    Ev = lambda t, **kw: pygame.event.Event(t, window=win.window, **kw)
    click = lambda pos: win.handle_event(Ev(pygame.MOUSEBUTTONDOWN, pos=pos, button=1))
    win.update(True, 1, 0.0, "paused")
    rows = [r for r, _ in win._clicks if r.w > 300]             # the code lines
    for _ in range(2):
        before = set(rec.breakpoints)
        assert click(rows[3].center)
        (addr,) = rec.breakpoints - before
        win.update(True, 1, 0.0, "paused")
        click(rows[3].center)
        assert addr not in rec.breakpoints
        win.update(True, 1, 0.0, "paused")

    click(win._input_rects["bp"].center)
    for key in (pygame.K_0, pygame.K_2, pygame.K_e, pygame.K_d, pygame.K_RETURN):
        assert win.handle_event(Ev(pygame.KEYDOWN, key=key))     # typing doesn't reach the game
    assert 0x02ED in rec.breakpoints

    assert not win.handle_event(Ev(pygame.KEYDOWN, key=pygame.K_z))   # game keys pass through
    win.handle_event(Ev(pygame.KEYDOWN, key=pygame.K_ESCAPE))
    win.handle_event(Ev(pygame.WINDOWCLOSE))
    assert win.commands == ["debug", "debug"]
    win.close()
    pygame.quit()


# --- 0.9.4: video decoding against the PPU ----------------------------------------------

def _random_vram(rng, mem):
    d = mem._data
    for a in range(0x8000, 0xA000):
        d[a] = rng.randrange(256)
    for a in range(0xFE00, 0xFEA0):
        d[a] = rng.randrange(256)


def test_background_map_matches_the_ppu():
    """The map cut at SCX/SCY, through BGP, equals what the PPU draws when the
    window and sprites are off. Both map bases, both tile addressing modes."""
    rng = random.Random(7)
    for lcdc in (0x81, 0x89, 0x91, 0x99):
        mem = Memory()
        _random_vram(rng, mem)
        d = mem._data
        d[0xFF40], d[0xFF47] = lcdc, rng.randrange(256)
        d[0xFF42], d[0xFF43] = rng.randrange(256), rng.randrange(256)
        ppu = PPU(mem)
        pix = video.map_pixels(d, video.TileCache(), 0x9C00 if lcdc & 8 else 0x9800, not lcdc & 0x10)
        pal = [(d[0xFF47] >> (2 * c)) & 3 for c in range(4)]
        for ly in range(144):
            ppu._render_background_scanline(ly, lcdc)
            y = (ly + d[0xFF42]) & 0xFF
            mine = [pal[pix[y * 256 + ((d[0xFF43] + x) & 0xFF)]] for x in range(160)]
            assert mine == list(ppu.screen_buffer[ly]), (hex(lcdc), ly)


@pytest.mark.parametrize("tall", [False, True])
def test_sprite_images_match_the_ppu(tall):
    """Each sprite image, with flips, equals the PPU's drawing of that sprite
    alone on a blank background."""
    rng = random.Random(11 + tall)
    mem = Memory()
    _random_vram(rng, mem)
    d = mem._data
    lcdc = 0x82 | (0x04 if tall else 0)                         # BG off, sprites on
    d[0xFF40], d[0xFF48], d[0xFF49] = lcdc, rng.randrange(256), rng.randrange(256)
    h = 16 if tall else 8
    cache = video.TileCache()
    for flags in (0x00, 0x20, 0x40, 0x60, 0x10, 0x70):
        d[0xFE00:0xFEA0] = bytes(0xA0)
        d[0xFE00:0xFE04] = bytes([16 + 40, 8 + 50, rng.randrange(256), flags])
        ppu = PPU(mem)
        for ly in range(40, 40 + h):
            ppu._render_background_scanline(ly, lcdc)
            ppu._render_sprites_scanline(ly, lcdc)
        img = video.sprite_pixels(d, cache, d[0xFE02], flags, tall)
        pal = d[0xFF49] if flags & 0x10 else d[0xFF48]
        for r in range(h):
            for c in range(8):
                n = img[r * 8 + c]
                want = (pal >> (2 * n)) & 3 if n else 0
                assert ppu.screen_buffer[40 + r][50 + c] == want, (flags, r, c)


def test_sprites_dropped_by_the_line_limit():
    mem = Memory()
    d = mem._data
    d[0xFF40] = 0x82
    for i in range(12):                                         # 12 on lines 60-67
        d[0xFE00 + 4 * i:0xFE04 + 4 * i] = bytes([16 + 60, 8 + 10 * i, 0, 0])
    d[0xFE00 + 4 * 12:0xFE04 + 4 * 12] = bytes([16 + 90, 8 + 5, 0, 0])
    s = video.sprites(d)
    assert [x["dropped"] for x in s[:13]] == [False] * 10 + [True, True, False]
    assert s[12]["visible"] and not s[20]["visible"]            # 20 is at 0,0 raw: off screen


def test_tile_cache_follows_vram_changes():
    mem = Memory()
    d = mem._data
    cache = video.TileCache()
    assert cache.rows(d, 5)[0] == bytes(8)
    d[0x8050], d[0x8051] = 0xFF, 0x00                           # tile 5, row 0: colour 1
    assert cache.rows(d, 5)[0] == bytes([1] * 8)
    assert video.tile_index(0x80, True) == 128 and video.tile_index(0x7F, True) == 383


# --- 0.9.4: memory view --------------------------------------------------------------

def test_peek_matches_the_cpu_view():
    """peek() returns what read_byte does, with banks switched, cartridge RAM on,
    echo RAM and I/O read masks; the LCD is off so no access is locked."""
    rom = bytearray(0x10000)                                    # 4 banks of 16 KB
    rom[0x147], rom[0x148], rom[0x149] = 0x03, 0x01, 0x03       # MBC1+RAM+battery, 64 KB, 32 KB RAM
    for bank in range(4):
        rom[bank * 0x4000 + 0x100: bank * 0x4000 + 0x4000] = bytes([bank * 16 + 1]) * 0x3F00
    mem = Memory()
    mem.load_rom(bytes(rom))
    cpu = CPU(mem)
    cpu.simulate_boot()
    rng = random.Random(3)
    mem.write_byte(0xFF40, 0x00)                                # LCD off
    mem.write_byte(0x0000, 0x0A)                                # RAM on
    mem.write_byte(0x2000, 0x03)                                # ROM bank 3
    for a in list(range(0xA000, 0xA100)) + list(range(0xC000, 0xE000, 7)) + list(range(0xFF80, 0xFFFF)):
        mem.write_byte(a, rng.randrange(256))
    for a in range(0x10000):
        assert peek(mem, a) == mem.read_byte(a), hex(a)


# --- 0.9.4: write breakpoints ------------------------------------------------------------

WRITER = 0x015F                     # LD ($C000),A in _cpu's program


def test_write_breakpoint_stops_after_the_writing_instruction():
    """The stop is in the state plain stepping reaches right after the
    instruction that wrote, and the reason names address, value and writer."""
    for seed in range(8):
        ref = _cpu(seed)
        while not (ref.registers._pc == WRITER and not ref.halted):
            ref.step()
        ref.step()
        cpu = _cpu(seed)
        rec = Recorder(cpu)
        rec.toggle_watch(0xC000)
        rec.attach()
        with pytest.raises(BreakpointHit) as hit:
            cpu.run_until_cycle(4 * FRAME)
        assert (_regs(cpu), _world(cpu)) == (_regs(ref), _world(ref)), seed
        assert hit.value.args[0].startswith("write $C000 = $") and "by 015F" in hit.value.args[0]
        # the next stop is the next write
        cycles = cpu.total_cycles
        with pytest.raises(BreakpointHit):
            cpu.run_until_cycle(8 * FRAME)
        assert cpu.total_cycles > cycles


def test_reads_and_other_addresses_do_not_stop():
    cpu = _cpu(2)
    rec = Recorder(cpu)
    for a in (0xFF44, 0xC001, 0xE001):              # LY is only read; C001 never touched
        rec.toggle_watch(a)
    assert rec.watches == {0xFF44}                  # E001 is the echo of C001: toggled off again
    rec.toggle_watch(0xC001)
    rec.toggle_watch(0xC002)
    rec.attach()
    cpu.run_until_cycle(3 * FRAME)                  # no BreakpointHit


def test_write_wrapper_only_while_needed():
    """No wrapper without watches or while detached; an existing wrapper (the
    tracer's) is kept underneath and restored."""
    cpu = _cpu(0)
    mem = cpu.memory
    rec = Recorder(cpu)
    rec.attach()
    assert "write_byte" not in mem.__dict__
    rec.toggle_watch(0xC000)
    assert "write_byte" in mem.__dict__
    rec.detach()
    assert "write_byte" not in mem.__dict__ and cpu._on_instruction is None
    seen = []
    tracer = lambda a, v: (seen.append(a), Memory.write_byte(mem, a, v))
    mem.write_byte = tracer
    rec.attach()
    with pytest.raises(BreakpointHit):
        cpu.run_until_cycle(2 * FRAME)
    assert 0xC000 in seen                           # the tracer still sees writes
    rec.toggle_watch(0xC000)
    assert mem.write_byte is tracer
    rec.clear()
    rec.detach()


def test_single_step_reports_a_watched_write():
    cpu = _cpu(1)
    rec = Recorder(cpu)
    rec.toggle_watch(0xC000)
    rec.attach()
    while cpu.registers._pc != WRITER or cpu.halted:
        assert step_instruction(cpu, rec) is None
    assert step_instruction(cpu, rec).startswith("write $C000")
    assert rec.take_hit() is None                   # reported once, not again at the next run


# --- 0.9.4: memory and video tabs (headless) -------------------------------------------

def test_memory_and_video_tabs(monkeypatch):
    monkeypatch.setenv("SDL_VIDEODRIVER", "dummy")
    pygame = pytest.importorskip("pygame")
    pygame.init()
    pygame.display.set_mode((160, 144))
    from src.debugger.window import DebuggerWindow
    cpu = _cpu(4)
    rec = Recorder(cpu)
    rec.attach()
    cpu.run_until_cycle(FRAME)
    try:
        win = DebuggerWindow(cpu, rec)
    except pygame.error as e:
        pytest.skip(f"no second window on this video driver: {e}")
    Ev = lambda t, **kw: pygame.event.Event(t, window=win.window, **kw)
    key = lambda k: win.handle_event(Ev(pygame.KEYDOWN, key=k))

    assert key(pygame.K_F2) and win.tab == "memory"
    win.update(True, 1, 0.0)
    win.handle_event(Ev(pygame.MOUSEBUTTONDOWN, pos=win._input_rects["goto"].center, button=1))
    for k in (pygame.K_d, pygame.K_0, pygame.K_1, pygame.K_7, pygame.K_RETURN):
        key(k)
    assert win.mem_addr == 0xD010
    win.handle_event(Ev(pygame.MOUSEWHEEL, x=0, y=-1))                           # wheel down
    assert win.mem_addr == 0xD040
    key(pygame.K_PAGEUP)
    assert win.mem_addr == 0xD040 - 0x10 * 43
    win.go_to(0xFFFF)
    assert win.mem_addr + 43 * 16 == 0x10000                                     # stays in range
    win.go_to(0xC000)
    win.update(True, 1, 0.0)
    cw, lh = win.char_w, win.line_h
    hex_area = max((r for r, _ in win._clicks), key=lambda r: r.w * r.h)
    x0, y0 = hex_area.x + 2, hex_area.y
    at = lambda col, row: (x0 + col * cw + cw // 2, y0 + row * lh + lh // 2)
    for (col, row), addr in (((6, 0), 0xC002), ((3 * 8 + 1, 1), 0xC018), ((3 * 15 + 2, 2), 0xC02F)):
        win.handle_event(Ev(pygame.MOUSEBUTTONDOWN, pos=at(col, row), button=1))
        assert addr in rec.watches, hex(addr)
    win.handle_event(Ev(pygame.MOUSEBUTTONDOWN, pos=at(2, 0), button=1))    # the space between bytes
    assert rec.watches == {0xC002, 0xC018, 0xC02F}

    assert key(pygame.K_F3) and win.tab == "video"
    for _ in range(4):
        win.update(False, 1, 60.0)
    win.update(True, 1, 0.0)
    assert win._video["base"] == 0x9800 and len(win._video["sprites"]) == 40
    assert key(pygame.K_F1) and win.tab == "cpu"
    win.update(True, 1, 0.0)
    rec.detach()
    win.close()
    # The game window's pygame object must stay alive after the debugger closes:
    # SDL keeps a pointer to it, and a freed one crashed the emulator (0.9.3).
    import gc
    from src.debugger import window as window_module
    kept = window_module._game_window
    gc.collect()
    assert kept is not None and window_module.game_window() is kept
    pygame.quit()
