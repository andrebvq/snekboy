# Tests

## Running

```bash
pip install pytest
python -m pytest                       # all 1084 unit tests, about three minutes
python -m pytest tests/test_ppu.py -q  # one file
python tests/run_all_test_roms.py      # 19 Blargg ROMs from test_roms/, about two minutes
```

`test_display.py` uses SDL's dummy video driver, so no window opens.

## Unit tests

| File | Tests | Covers |
|---|---|---|
| `test_cpu.py` | 8 | Instruction behaviour; the dispatch table against the decoder for every opcode and CB opcode |
| `test_fast_ops.py` | 2 | Each dedicated handler against the generic one, 40 random states per opcode (registers, flags, memory, bus timing, cycles) |
| `test_interrupts.py` | 14 | EI/DI delay, dispatch and IE push, priority, HALT bug (EI; HALT and the repeated byte), DIV-write edge, TIMA reload cycle and its interrupt; timer fast path against the exact path |
| `test_timer.py` | 8 | DIV rate and reset, TIMA at each rate and when disabled, overflow: 0 for one M-cycle, then TMA and the interrupt |
| `test_timing.py` | 9 | Per-access timing, OAM DMA window and restart, serial transfer and its cancelling by an SC write, the serial log, joypad interrupt |
| `test_halt_skip.py` | 1 | HALT skip-ahead against one-M-cycle idling, 60 random timer/PPU setups |
| `test_poll_skip.py` | 269 | Polling-loop skip against executing the loop, on 60 random programs (three loop shapes, random interrupts, STAT sources, LYC and timer; handlers record DIV and LY); loops that write, read other I/O (DIV, P1) or change registers are not skipped, nor a pass that leaves through a forward branch and comes back; the interrupt horizon against a conservative one (every PPU event) on programs that poll and halt, and never past the first enabled request when only the hardware is advanced |
| `test_ppu_line.py` | 171 | The dot-by-dot line drawer against the whole-line renderer on 150 random lines (sprites, window, scroll, LCDC bits); line length with fine scroll; the sprite stall for each position in a tile; a palette write and an SCX write mid-line; when a drawer is made and finished; line 0's earlier start; the boot logo in VRAM; sprites switched off mid-line (a fetched sprite hidden, a waiting fetch dropped); VRAM written in HBlank doesn't reach a line still being drawn |
| `test_render_bytes.py` | 30 | Line drawing against 0.9.5's list-based drawing (kept in the test, with 0.9.12's window rule) on random video memory, OAM and registers, over three frames with OAM, tile data and registers changed between lines: screen, background colour numbers, drawing time, window line |
| `test_io_poll_skip.py` | 229 | Loops waiting on LY or STAT (seven shapes) skipped against executed, on 60 random programs with interrupts, LYC and the LCD sometimes off; every shape is actually skipped; `dots_to_ly_change` against stepping, from random points and from every dot of lines 151-153 and 0; serial transfers in the fast path against the exact path, alone and in 40 programs that wait by flag, HALT or SC |
| `test_lazy_sync.py` | 4 | The frame loop against plain `step()` on random I/O programs: registers before every instruction, the timing of every I/O access, final timer/PPU state and screen; timer interrupts with overflows at every point of an instruction |
| `test_ppu.py` | 22 | Tile addressing, window, sprite priority, LCD off/on, STAT line, the DMG STAT-write interrupt, mode-3 length, line 153 |
| `test_memory.py` | 4 | Basic reads and writes |
| `test_memory_map.py` | 6 | Read-only ROM, echo RAM, unusable area, unused I/O bits, FF50, post-boot values |
| `test_cartridge.py` | 17 | MBC1/2/3/5 banking, RAM enable, MBC3 clock and its unused register numbers, saves (written whole or not at all, a damaged clock file); MBC1 multicart detection and banking |
| `test_oam_bug.py` | 73 | OAM corruption bug: the formulas against a word-level reference written from Pan Docs on random OAM; the row read in each M-cycle of mode 2; which corruptions 28 instructions and the interrupt dispatch trigger, and in which M-cycles; nothing outside mode 2 |
| `test_debugger.py` | 33 | Disassembler against the opcode tables; breakpoints and write breakpoints stop in the exact state plain stepping reaches; resuming, single steps and line steps; an open debugger doesn't change emulation; the background map and sprite images against the PPU's own drawing; the memory view against the CPU's reads; the window's tabs, clicks, typing and close (headless) |
| `test_timeline.py` | 17 | A captured frame leaves the machine exactly as a plain run does, and existing wrappers are put back; one sample per dot, and the PPU modes of every line and the drawing lengths against the PPU's own; HBlank STAT requests at the exact dot drawing ends; a VBlank request while one is already pending; I/O reads at the same line and dot as in a plain run; blocked VRAM reads; the STAT interrupt and LY=LYC at the LYC line; the Timeline tab (headless) |
| `test_display.py` | 3 | Palette shades and palette switching; buttons released when the window loses focus |
| `test_emulator.py` | 4 | The save is written when Ctrl+C or an error stops the loop; command-line options in any order; tracing off by default |
| `test_pacing.py` | 11 | Frame pacing on a simulated clock: the hardware's rate however late each sleep wakes, a slow game runs unpaced, no burst of frames after a stall, short delays made up, the fps readout; one check on the real clock |
| `test_apu.py` | 139 | Frame-sequencer ticks from the timer's fast path against the exact path (20 random programs) and every 8,192 cycles, the DIV-write tick; lazy rendering of all four channels against a T-cycle-by-T-cycle reference on random register scripts (two sample spacings; each channel checked to be heard); a sample on a duty edge; the box filter against a numerical average, for squares, wave and noise; wave RAM access while playing and the retrigger corruption; wave volume levels; where the wave position stops; the noise cycles, table jumps against clocking, and periods; envelope (channels 2 and 4); length counters (64 − L for each channel, writes while powered off, kept through power off); the sweep step; rendering doesn't change emulation; samples per frame; rate control, the sample queue, the refill after an underrun (silence before the new samples), the debugger pause, and a simulated drifting sound card |
| `test_developer_guide.py` | 3 | Every code excerpt in the Developer's Guide appears line for line in the file it names, so the guide can't drift from the code; the check itself fails on a changed line |
| `test_joypad.py` | 7 | P1 group selection and button bits, release all; the interrupt on each falling selected line |

### Differential tests and planted bugs

Each optimisation (timer fast path, dispatch table, dedicated handlers, HALT skip, lazy sync, frame loop, polling-loop skip, serial batching, sprite table, lazy sound rendering) has a test that runs it against the straightforward code on random input and requires identical results. Each of these tests was checked by planting a small bug in the optimised path, such as an off-by-one in a cycle count or a missing interrupt check, and confirming that the test fails. When a planted bug went undetected, the test was strengthened. For example, the lazy-sync test now also compares when each I/O access happens inside its instruction.

## Test ROMs

`test_roms/` holds Blargg's test ROMs with their sources. `run_all_test_roms.py` runs 19 of them, one frame at a time, in about two minutes: `cpu_instrs`, `03-op sp,hl`, `instr_timing`, `interrupt_time`, both `mem_timing`, `halt_bug`, and the 12 `dmg_sound` singles. A ROM reports either by printing "Passed" or "Failed" through the serial port, or (the newer ones) through cartridge RAM at $A000; the runner watches both. Each has a cycle limit of about twice what it needs. `interrupt_time` is expected to fail, because it needs Game Boy Color double speed; the other 18 pass. (Until 0.9.11 the runner stepped one instruction at a time, watched only the serial port and had limits set for an older, slower emulator, so four ROMs that pass timed out.)

The release results in the main README (all 33 non-sound Blargg ROMs, 111 mooneye ROMs, dmg-acid2) come from a separate harness that is not part of the repository. The mooneye ROMs and dmg-acid2 are not distributed here.

`test_with_blargg.py` is an early runner, kept for reference. It contains no pytest tests.
