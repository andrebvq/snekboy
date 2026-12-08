# Architecture

How SnekBoy is built, component by component. For the history behind each design choice, see the [Developer's Logbook](developer_logbook.html); for a guided course through the hardware and this code, the [Developer's Guide](developer_guide.html).

## Overview

| Component | File | Role |
|---|---|---|
| Emulator | `src/emulator.py` | Loads the ROM and save, runs one frame per loop iteration, renders, paces frames, writes saves however the loop ends (ESC, window closed, Ctrl+C, an error) |
| Frame pacing | `src/pacing.py` | `FramePacer`: one frame every 70,224 / 4,194,304 s (59.73 per second). Each deadline is the previous one plus one period, so the sleep's overshoot does not accumulate; more than 0.1 s behind, it restarts from now instead of running missed frames back to back |
| CPU | `src/cpu.py` | Fetch, decode and execute; interrupts; HALT/STOP; the timer; per-access timing; the frame loop |
| Decoder and handlers | `src/cpu_decoder.py`, `src/instructions_impl.py`, `src/fast_ops.py` | Decoding (used once, to build tables) and instruction semantics |
| Memory | `src/memory.py` | Address decoding, I/O registers, OAM DMA, serial port, PPU access locks, boot state |
| Cartridge | `src/cartridge.py` | Header parsing and the MBC1 (and MBC1 multicart), MBC2, MBC3 (with clock) and MBC5 mappers |
| PPU | `src/ppu.py` | LCD modes and timing, the STAT interrupt line, line rendering |
| Line drawer | `src/ppu_line.py` | Dot-by-dot drawing of lines whose display registers change mid-line |
| APU | `src/apu.py` | Sound registers, frame sequencer, the four channels' state, wave RAM access rules; samples |
| Audio output | `src/audio.py` | Sample queue, the sound card (SDL audio device), dynamic rate control |
| Joypad | `src/joypad.py` | The P1 register and the joypad interrupt |
| Display | `src/display.py` | pygame window, keyboard, palettes |

All emulated state lives in one 64 KB `bytearray` (`Memory._data`) plus the component objects. Regions without side effects (ROM, work RAM, high RAM) are read straight from that array, and everything else goes through `Memory.read_byte` / `write_byte`.

## Time

Time is counted in T-cycles: 4.194304 MHz, 4 per M-cycle and 70,224 per frame. `cpu.total_cycles` is the master clock.

### Per-access timing

On hardware, each memory access of an instruction happens on its own M-cycle, and the timer, PPU and DMA move on between them. SnekBoy models this with two counters per instruction:

- `_acc`: the T-cycles of the current instruction started so far. Each fetch, read, write and internal delay adds 4.
- `_synced`: how far the timer, PPU and DMA have been advanced within the instruction.

Before an access that could observe them (I/O at 0xFF00-0xFF7F, VRAM, OAM, or anything while OAM DMA runs), `_catch_up()` advances the other components by `_acc - _synced`. The rest is advanced when the instruction ends. A read of DIV, LY or STAT therefore sees the value of the exact cycle on which it happens.

### Lazy synchronisation (frame loop only)

Inside `run_until_cycle()`, advancing the timer and PPU after every instruction is unnecessary when nothing can observe them. The CPU instead owes the cycles (`_lag`) until one of these happens:

- an access that catches up (see above). It pays the owed cycles first, because they are folded into `_synced` at the start of each instruction;
- the owed cycles would reach `_budget`: the distance to the next point where the PPU or timer could raise an interrupt (`PPU.dots_to_next_event()`, TIMA overflow). Landing exactly on such a point syncs, so the interrupt check sees it;
- a halted, stopped or locked stretch, STOP, an illegal opcode, or the end of the run.

A write to 0xFF00-0xFF7F resets the budget, because TAC, LCDC, LYC, STAT, DIV and SC can move the next event. The end of a serial transfer is one of those events (`CPU._serial_horizon`). During OAM DMA, or a TIMA overflow or reload, the budget is 0, which means a sync after every instruction.

### Interrupt horizon

`CPU._poll_horizon()` gives the T-cycles until the first event that could request an interrupt the CPU would act on: for a running CPU, one enabled in IE while IME is set; for a halted one, any enabled in IE. It counts:

- VBlank: the start of line 144, if enabled;
- STAT: every PPU event if the OAM or VBlank source is on; otherwise the earliest point where an enabled source turns on: the start of line LYC for LY=LYC (line 153, dot 4 for LYC 0), the end of drawing on the next visible line for HBlank (dot 252 at the earliest while it is not yet known);
- Timer: one M-cycle before the next TIMA overflow, enabled or not. The interrupt is requested one M-cycle after the overflow, and a batch containing the overflow would be handled exactly but M-cycle by M-cycle, which is slow for a long batch.
- Serial: the end of the transfer in progress, if enabled: the falling edge of counter bit 8 that shifts the last bit.

It is 0 when an enabled interrupt is already requested, and while OAM DMA or a TIMA reload is in progress. Events that request nothing the CPU would act on are not counted: the PPU's `step()` processes any number of events in order, and the timer's batch path falls back to the exact path around an overflow, so advancing through them in one batch gives the same state.

### HALT skip-ahead

A halted CPU advances straight to the earlier of the caller's deadline and the interrupt horizon (`CPU._halt_skip`), one M-cycle at a time while the horizon is 0. The timer and PPU read nothing a halted CPU can change.

### Polling loops

Many games wait for the next frame in a loop that re-reads a flag in RAM until the VBlank handler sets it, instead of halting. After a taken `JR` back to an earlier address, the frame loop calls `CPU._poll_skip`, which applies when:

1. The code between the target and the `JR` uses only register loads and arithmetic, `BIT`, `NOP`, loads from fixed work-RAM or high-RAM addresses, and branches that leave forward or go back to the start (`_poll_loop`, checked against the code bytes each time). None of these writes memory or touches I/O, and only the CPU writes those RAM areas. A taken forward `JR` clears the record of the last arrival (since 1.0.1), so code outside the loop that jumps back into it can never pass as a repeat.
2. The previous arrival at the loop start was exactly one pass earlier, and every register and flag is the same. The loop has then reached a fixed point: each further pass repeats it until an interrupt handler changes the flag.

The passes up to the interrupt horizon, or the end of the frame, are then skipped: `total_cycles` moves on and the timer and PPU catch up in one batch, so the state is exactly what executing them gives. The skip is off while the debugger's instruction hook is set.

Since 0.9.9 a loop may also read LY (0xFF44) or STAT (0xFF41), which only the PPU changes and only at its events. Two additions keep it exact:

- The PPU's view of what the loop reads (`ppu.ly` and LY; also STAT if the loop reads it) is part of the state compared in step 2. Between two arrivals at the loop start only a few hundred dots pass, and in that span LY and STAT never return to an earlier value, so an unchanged view means the last pass read what the registers hold now.
- The skip also stops before the next change: `PPU.dots_to_ly_change()` for LY (dot 452 of each line, where LY shows the next line, and dot 4 of line 153, where it drops to 0), or the next PPU event for STAT. The pass after the skip reads the new value on the same cycle as without the skip.

## CPU

### Dispatch

At start-up, `_build_dispatch()` runs every opcode once through the decoder with probe fetch functions. These record whether an operand byte or word is fetched and where it lands (the target or immediate slot). The result is a 256-entry table of `(handler, target, immediate, operand kind, slot, cycles)` and a 256-entry CB table. Fetch order and cycle counts come from the original decoder by construction.

`src/fast_ops.py` then replaces 439 entries with dedicated handlers generated from templates: LD r,r'/r,n, the 8-bit ALU on registers and immediates, INC/DEC r, JR/JP/CALL/RET with and without conditions, LDH, and all CB operations. Each handler has its register or condition written into its code and computes the flag byte in one expression. A differential test runs every dedicated handler against the generic one on random states.

### Frame loop

`run_until_cycle(target)` runs `_frame_loop`, which hoists the tables, the memory array and the registers into locals and executes the common case inline:

1. The interrupt check (IE & IF, only when IME is set).
2. The opcode, read straight from ROM, WRAM or HRAM.
3. Operand bytes, read straight when they are in those regions too, with the same `_acc` positions as the bus.
4. The handler call, the EI countdown and the lazy-sync accounting.
5. After a taken `JR` backwards, the polling-loop check (see [Polling loops](#polling-loops)).

Anything else uses `step()` for that one instruction: halted, stopped, locked, HALT bug pending, OAM DMA running, PC elsewhere, an interrupt to dispatch, or an illegal opcode. `_on_instruction` is an optional hook called before each instruction, for tracing tools. With the Gameboy Doctor logger active, the loop uses `step()` throughout.

### Interrupts, HALT, STOP

- EI takes effect after the next instruction. DI cancels a pending EI.
- Dispatch takes 5 M-cycles. The interrupt is chosen after the high byte of PC is pushed, so a push that overwrites IE can cancel it (PC becomes 0x0000).
- HALT with IME clear and an interrupt pending triggers the HALT bug: the next byte is read twice. `EI; HALT` with an interrupt pending returns to the HALT.
- STOP resets DIV and freezes the CPU and timer until a selected joypad line goes low.
- The 11 undefined opcodes lock the CPU for good while the timer and PPU keep running.

### Timer

The timer is driven by a 16-bit system counter, of which DIV is the upper byte. TIMA counts falling edges of counter bit 9, 3, 5 or 7 (TAC 0-3) ANDed with the enable bit. That makes writes to DIV or TAC able to tick TIMA. On overflow, TIMA reads 0 for one M-cycle, then reloads from TMA and requests the interrupt. During that reload cycle, TIMA writes are ignored and TMA writes go through to TIMA.

Between events the edges are counted arithmetically, with `(new >> s) - (old >> s)` for s = 10, 4, 6 or 8. The exact per-M-cycle path is used around overflows and reloads. Serial bits are counted the same way, one per multiple of 512 crossed (a falling edge of counter bit 8). A unit test compares the two paths on random states.

## Memory

| Range | Behaviour |
|---|---|
| 0x0000-0x7FFF | ROM. Writes go to the mapper; ROM-only carts ignore them |
| 0x8000-0x9FFF | VRAM, locked to the CPU during mode 3 |
| 0xA000-0xBFFF | Cartridge RAM or MBC3 clock registers, when enabled |
| 0xC000-0xDFFF | Work RAM |
| 0xE000-0xFDFF | Echo of 0xC000-0xDDFF (reads and writes) |
| 0xFE00-0xFE9F | OAM, locked during modes 2 and 3 and during DMA |
| 0xFEA0-0xFEFF | Unusable: reads 0x00 (0xFF while OAM is locked), writes ignored |
| 0xFF00-0xFF7F | I/O. Unused bits read 1; unmapped registers read 0xFF |
| 0xFF80-0xFFFE | High RAM, the only RAM the CPU can use during OAM DMA |
| 0xFFFF | IE |

- **OAM DMA:** one setup M-cycle, then 160 M-cycles copying one byte each. OAM reads 0xFF while it runs, a new write to 0xFF46 restarts it, and sources 0xE0-0xFF read work RAM.
- **Serial:** with the internal clock, a transfer shifts one bit per falling edge of system-counter bit 8 (8192 Hz), then raises the serial interrupt. With no link partner, ones shift in. Writing SC without bits 7 and 0 both set cancels a transfer in progress.
- **Mappers:** a bank switch copies the selected 16 KB ROM bank into the array, so ROM reads stay a plain index. A 1 MB MBC1 ROM with a second Nintendo logo at the start of bank 0x10 is a multicart: the 2-bit register drives ROM bank bits 4-5 and bit 4 of the 5-bit register is ignored. The MBC3 clock reads host time (injectable for tests). Battery RAM is saved as `<rom>.sav`, the clock as `<rom>.rtc`; both are written to a temporary file and renamed over the old one, so an interrupted write leaves the previous save. MBC3 register numbers 0x0D-0x0F select nothing (reads 0xFF).

## PPU

A line is 456 dots: OAM search (80; 76 on line 0), pixel transfer (172 plus penalties), HBlank, and lines 144-153 as VBlank. Line 0 starts drawing 4 dots earlier than the others relative to its mode 2 interrupt (`LINE0_DELAY`, fitted to the Mealybug Tearoom tests, whose line-0 code compensates for it; mooneye is unaffected). The pixel-transfer length adds fine X scroll (SCX & 7), 6 dots when the window starts, and the sprite stalls, so HBlank and the STAT mode change happen on the right dot.

- **Rendering is line-based, with a dot-by-dot path for mid-line changes:** the whole line is drawn when pixel transfer starts, from the register values at that moment. Each 8-pixel tile row is decoded with one table lookup to 8 bytes; the two bytes of that row of every tile are gathered with two strided slices, a line is joined from the decoded rows and coloured through the palette with `bytes.translate`.
- **Mid-line changes:** a write that changes LCDC, SCY, SCX, BGP, OBP0, OBP1 or WX during pixel transfer (or up to `DRAW_TAIL` dots after STAT shows mode 0) calls `PPU.before_register_write` before the value is stored. The first such write of a line creates a `LineDrawer`, which replays the line from the start of pixel transfer one dot at a time with the old values, up to the write's dot; the write then lands, and the drawer continues at the next write or at the end of the line, or before a VRAM or OAM write (or DMA byte) in HBlank, since the hardware fetched the line's tiles and sprites before then (`PPU.video_memory_write`). Lines without such a write never use it, so games pay nothing for it. The drawer models the DMG pipeline: a fetcher (tile number, two row bytes, 2 dots each; SCX, SCY and the LCDC map/tile bits read at each step), a FIFO emptied one pixel per dot, the thrown-away first tile and SCX's low bits as off-screen positions, sprite stalls of 6 + max(0, 5 - k) dots with the size bit read for each of the sprite's two bytes, the window's 6-dot start, its zero pixel when WX matches again while it shows, and the palettes and BG enable applied as pixels leave. For the dot a write takes, the fetcher and the output stage still see the old value, and a palette reads old | new (`write_transition`). With no write it gives exactly the whole-line result (tested on random lines).
- **Window:** it has its own line counter, which advances on each line (and each start) where the window starts. With LCDC bit 0 off it still starts but shows blank. It shifts left for WX < 7.
- **Sprites:** up to 10 per line, chosen in OAM order. The choice for all 144 lines is worked out once and reused while OAM and the sprite height are unchanged (`_sprite_lines`, which compares all 160 OAM bytes before each line, so DMA, CPU writes and the OAM bug all count). Where sprites overlap, lower X and then lower OAM index wins. The behind-background test uses the background colour number, not the shade.
- **STAT:** the four sources are ORed into one line, and the interrupt fires on its rising edge only. A STAT write first updates the line as if every source were selected, then with the written ones (the DMG's spurious STAT interrupt). LY shows the next line 4 dots early, and line 153 reads LY 0 after its first dots.
- **OAM corruption bug:** OAM is 20 rows of 8 bytes, and in mode 2 the PPU reads one row per M-cycle; `oam_scan_row()` gives the row for the M-cycle starting now (rows 1-19 on dots 0-72 of the scan; row 0 is never corrupted). The CPU calls `_oam_bug()` from `_read`/`_write` for any access to 0xFE00-0xFEFF, and `_oam_idu()` where a 16-bit increment or decrement puts such a value on the address bus: INC/DEC rr, the SP update before a push (PUSH, CALL, RST, interrupt dispatch). A read in the same M-cycle as an increment (LD A,(HL±), the first read of POP/RET/RETI) is the "read during increase" case. `corrupt_oam()` applies Pan Docs' formulas.
- **After the boot ROM:** VRAM holds the logo as the DMG boot ROM leaves it: tiles 1-24 decoded from the cartridge header, the registered mark as tile 25, and their map entries.
- **LCD off** stops the PPU (LY 0, mode 0, a blank screen). LCD on restarts at line 0, without an OAM search on the first line.

## APU

The APU's state changes only at register writes and frame-sequencer ticks; both are applied at their exact T-cycle, so NR52's channel bits are exact. `APU.t` is advanced by the CPU's timer code with the system counter.

- **Frame sequencer:** ticks on each falling edge of system-counter bit 12 (DIV bit 4), 512 Hz. The timer's fast path counts them with `(new >> 13) - (old >> 13)` and `APU.ticks` applies each at its own cycle; the exact path checks the bit per M-cycle; a DIV write with bit 12 set is a tick. Steps: length on 0, 2, 4, 6; sweep on 2 and 6; envelope on 7.
- **Registers:** writes to FF10-FF3F go to `APU.write`, which renders up to that moment first. DMG quirks: the extra length clock when length is enabled before an odd step, trigger with length 0 (64/256, or one less), DAC off disables the channel, sweep overflow check on trigger and the negate quirk, power off clears FF10-FF25 but not the length counters, power on restarts at step 0.
- **Wave channel:** 32 4-bit samples from wave RAM, one every (2048 − x) × 2 cycles. At each step it reads the byte of the new sample into a buffer; a trigger resets the position to 0 without reloading the buffer, and the first read comes one period plus 6 cycles later. While it plays, the CPU reaches wave RAM only within 2 cycles after a read, and only the byte being read (`read_wave_ram`, `_wave_ram_address`); a retrigger 1-2 cycles before a read corrupts the first bytes. The three timing constants were fitted to Blargg's `dmg_sound` 09, 10 and 12. NR32 shifts each sample right by 4 (mute), 0, 1 or 2.
- **Noise channel:** a 15-bit LFSR (bit 0 XOR bit 1 into bit 14, and bit 6 in 7-bit mode), clocked every divisor << shift cycles (none for shift 14-15). Its sequences are tables built at import: from 0x7FFF the 32,767 non-zero states in order, with the index of each state (7-bit mode: 127 states of bits 0-6). `Noise.advance` moves n clocks by table lookup; in 7-bit mode it jumps the low bits and runs the last 8 clocks, which rewrite the upper bits.
- **Samples:** between events every channel is a value held until `next_edge`, then a repeating list of levels, one per period: 8 duty levels, 32 wave samples, or the 32,767 (127) noise outputs. `_pattern` renders any of them, by point sampling or (default) as each sample's exact average over its interval (box filter), from running sums of the levels. With the filter, channels are mixed as running totals and differenced once. Output is centred: ±volume for squares and noise, 2 × (sample >> shift) − (15 >> shift) for the wave; mixed by NR51 and scaled by NR50, 16-bit stereo at 48,000 Hz. Samples are computed only while `rendering` is on (a sound device is open and not muted).
- **Output:** `AudioOutput` opens the SDL audio device (pygame 2) with a callback that pulls from a locked queue. The queue aims at 2,400 frames (50 ms); after each video frame the cycles per sample are set so that the next frame makes up to 0.5% more or fewer samples, by how far the queue is from that aim. M mutes (no samples are computed; silence is queued), `--no-sound` opens no device. After an underrun the queue is refilled to its aim with silence placed before the next frame's samples. While the debugger is paused the device is paused and nothing is rendered (`set_paused`); on resume the queue restarts at its aim.

## Debugger

`src/debugger/` adds a window opened with `D` (`Emulator._toggle_debugger`).

| Part | File | Role |
|---|---|---|
| Recorder | `recorder.py` | Attached while the window is open: its hook (`cpu._on_instruction`) keeps recent instructions and per-address counts and checks breakpoints; write breakpoints wrap `memory.write_byte` |
| Stepping | `recorder.py` | `step_instruction` (wakes a halted CPU first), `cycles_to_next_line` |
| Disassembler | `disasm.py` | Text from the opcode table; CB opcodes from their bit pattern; I/O addresses by name. `peek()` reads memory without side effects |
| I/O decoder | `io_decode.py` | Hardware registers explained in words |
| Video decoder | `video.py` | Tiles, background maps and sprites as colour numbers, from VRAM and OAM; tiles are decoded again only when their 16 bytes change |
| Timeline | `timeline.py` | Records one frame: PPU state every dot, CPU accesses to VRAM, OAM and I/O, interrupt requests and dispatches |
| Window | `window.py` | A second pygame window (SDL2 window API) with CPU, Memory, Video and Timeline tabs; only the visible tab is drawn, every other frame while the game runs. It sees each event first and keeps only its own clicks and typing, so game keys and D/F5-F8 work from either window |

**Breakpoints** need no support in the CPU core. The hook runs at the top of the frame loop, where all CPU state is already stored in the CPU object. On a breakpoint it raises `BreakpointHit`, and `run_until_cycle` settles the owed timer and PPU cycles in its `finally`. The caller therefore sees the machine exactly as plain stepping would leave it before that instruction. Resuming passes the breakpoint once.

**The code listing** can't decode backwards reliably, since instructions vary in length. It starts from an address known to be an instruction start, taken from recently executed addresses, that decodes forward onto the current PC.

**Write breakpoints** wrap `memory.write_byte` only while at least one is set and the window is open; every CPU write goes through it (`cpu._write`). A watched write is noted, and the hook raises `BreakpointHit` before the next instruction, so the stop is exact in the same way. Writes the hardware makes directly in the memory array (DIV, TIMA, OAM DMA) are not seen. An existing wrapper, such as the tracer's, stays underneath and is restored.

**The timeline** captures from the start of line 0 for 70,224 T-cycles. During the capture the CPU runs through `step()` (no lazy sync), and temporary instance wrappers do the recording: `cpu._advance` advances the timer one M-cycle at a time, and `ppu.step` advances the PPU one dot at a time, recording each dot's state and any change of mode, LY=LYC, VBlank, LCD, DMA or HALT at the line and dot where it happens; `memory.read_byte`/`write_byte` record CPU accesses to VRAM, OAM and I/O, which the core has already caught up to, so their line and dot are exact; `cpu._service_interrupt` records dispatches; the PPU's line renderer records each line's drawing time and its parts. The diagram has one sample per dot. Interrupt requests are recorded by wrapping the request function (the CPU's, and the PPU's and joypad's callbacks), so a request for an interrupt already pending in IF is recorded too, and marked as such; the CPU's own IF writes are not requests. A capture takes about 0.13 s per frame. Accesses made by the core itself (the interrupt machinery, a STAT write that raises the interrupt) count as hardware, not as CPU accesses. The wrappers are removed when the capture ends, putting back any that were there before (a write breakpoint's).

With the window closed, the hook is `None`, `write_byte` is not wrapped, and the frame loop runs unchanged.

## Verification method

Every release since 0.4 was checked against the previous one with harnesses kept outside the repository:

| Check | Compares |
|---|---|
| State fingerprints | CPU registers, cycle count and screen hash of 12 games every 30 frames |
| Screens with input | 20 screenshots per game over 1200 frames with scripted button presses |
| Instruction trace | A rolling SHA-1 over every executed instruction's cycle count and registers (from 0.9) |
| Test ROMs | Blargg and mooneye results against the previous release |
| dmg-acid2 | Pixel difference against the reference image |

Host inputs are pinned: buttons are scripted, and the MBC3 clock is frozen. Optimisations had to be identical on all of these. Behaviour changes were expected to move only the targeted tests.

## Known limitations

| Limitation | Effect |
|---|---|
| Sound output stage | The output capacitor is replaced by centring each channel; volume writes while a channel plays ("zombie mode") are not emulated |
| Mid-line edge cases | 5 of the 24 DMG Mealybug Tearoom tests differ by 2-148 pixels: WX = 0 with fine scroll, a window toggled with WX = LY, and pixel 0 just after a sprite at X < 8 |
| DMG only | No Game Boy Color mode; dual-mode games run in DMG mode |
| Speed | On Python 3.10, 1 of the 11 tested games emulates at about full speed in gameplay rather than faster; Python 3.11 is 1.4-1.7× faster |
