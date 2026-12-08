# Changelog

All notable changes to SnekBoy, newest first. Each release is one merged pull
request with a matching git tag. The [Developer's Logbook](docs/developer_logbook.html)
explains every release in depth: what was wrong, how it was diagnosed, and why each
fix is correct.

Test counts: Blargg = 33 non-sound ROMs (the 13 `dmg_sound` ROMs are counted separately), mooneye = 111 ROMs, unit tests = pytest.
Speed is uncapped frames per second on Python 3.10; 59.73 is full speed.

## 1.0.1 — Fixes from an external review

An outside review of 1.0.0 listed about 45 problems. Each was checked against
the code and the test ROMs: those it said broke mooneye tests were wrong (the
tests pass), and the ones below were real. Each fix has a unit test that
fails on 1.0.0.

- Saves survive Ctrl+C and errors: the battery save is written however the
  emulator stops (it used to be written only on ESC or closing the window).
  `.sav` and `.rtc` files are written to a temporary file and then renamed,
  so a crash mid-write leaves the old save intact. A damaged `.rtc` is
  ignored instead of stopping the game from loading.
- Sound: after the sound card runs dry, the refill silence now goes before
  the next frame's samples, not after them (one gap instead of a short burst
  and a second gap). While the debugger is paused, the sound card stops and
  stepping makes no samples; resuming starts clean instead of playing a
  backlog.
- Serial: writing SC without starting a transfer cancels one in progress; it
  used to finish anyway and request the serial interrupt.
- Polling-loop skip: a pass that leaves the loop through a forward branch and
  comes back is no longer counted as a repeat of the loop (code with side
  effects outside the loop could be skipped).
- Mid-line drawing: a video memory or OAM write in HBlank no longer changes
  the rest of a line that is being drawn dot by dot.
- DMG STAT-write quirk: writing STAT requests the STAT interrupt for one
  moment as if every source were selected (Pan Docs), during HBlank, VBlank,
  OAM scan or LY=LYC.
- MBC3: register numbers 0x0D-0x0F select nothing (read 0xFF), instead of
  reaching a RAM bank.
- Window focus lost: held buttons are released.
- Command line: options in any order, `--help`; the trace file is now off
  by default and `--trace` turns it on (`--no-trace` is still accepted).
- Tests: bare `pytest` works (pytest settings in `pyproject.toml`); the timer
  and joypad tests are real tests with asserts (they were print scripts).
- Unchanged: the 11 games and dmg-acid2 identical to 1.0.0 (state,
  screenshots, instruction traces); Blargg 31/33, mooneye 94/111, Mealybug
  19/24 with the same pixel counts.
- Speed (uncapped, alternating against 1.0.0, Python 3.10, sound off and
  on): unchanged within run-to-run noise (-0.7% and -0.5% on average).
- 31 new unit tests (1084).

## 1.0.0 — Complete DMG

- The Developer's Guide (`docs/developer_guide.html`): a course from binary
  numbers to every part of the source, in 14 chapters and a glossary. Each
  chapter explains the hardware, shows the code that models it, and ends
  with questions; small widgets convert numbers, compute ADD's flags, name
  any address and decode a tile row. "Sound, step by step" moved there from
  the logbook. `tests/test_developer_guide.py` checks that each of its 53
  code excerpts still appears line for line in its source file.
- Debugger timeline exact to the dot: a capture steps the PPU one dot at a
  time, so modes, LY=LYC, VBlank and the rest are drawn and listed at their
  exact dot (was 4 dots). Interrupt requests are recorded where they are made,
  including requests for an interrupt already pending in IF, shown as such.
  A capture takes about 0.13 s per frame (was 0.06 s).
- The timer's overflow requests its interrupt through the CPU's request
  function like every other source (no change in behaviour).
- Re-verification of the whole emulator against 0.9.12: the 11 games and
  dmg-acid2 identical (state, screenshots, instruction traces); Blargg
  31/33, mooneye 94/111 and Mealybug 19/24 unchanged. 27 bugs planted across
  every component: 20 caught by the unit tests. Of the other 7, 6 now have
  unit tests that catch them (3 of these were also caught by test ROMs), and
  1, a lazy-sync budget one M-cycle longer, is equivalent: it cannot change
  anything a program sees.
- Speed (uncapped, alternating against 0.9.12, Python 3.10 and 3.11):
  unchanged within run-to-run noise.
- 17 new unit tests (1053).

## 0.9.12 — Mid-line raster effects

- Register changes made during pixel transfer (LCDC, SCY, SCX, BGP, OBP0,
  OBP1, WX) take effect from the right pixel. The first such change on a
  line creates a dot-by-dot line drawer (`src/ppu_line.py`) that replays the
  line from the start of pixel transfer with the old values up to the
  write, then continues; other lines are still drawn in one go.
- The drawer models the DMG pipeline: the background fetcher (tile number,
  two row bytes), the pixel FIFO, the thrown-away first tile, SCX's low
  bits as off-screen positions, sprite stalls of 6 + max(0, 5 - k) dots,
  the window's start and its reactivation zero pixel, palettes applied as
  pixels leave, and the DMG's old | new palette for the dot of a write.
  Its timing was fitted to the Mealybug Tearoom tests; with no write it
  matches the whole-line renderer exactly (2,000 random lines).
- Line 0 starts pixel transfer 4 dots earlier relative to its mode 2
  interrupt (Mealybug; mooneye unaffected).
- With the background off (LCDC bit 0) the window still starts and its line
  counter advances (shown blank).
- After the simulated boot, VRAM holds the logo as the DMG boot ROM leaves
  it (tiles from the cartridge header, the registered mark, map entries).
- Mealybug Tearoom DMG tests: 19 of 24 exact (was 1); the other 5 within
  2-148 pixels. mooneye, Blargg and all instruction traces unchanged; two
  games' screens change by a few pixels of one line.
- Speed (uncapped, Python 3.10, alternating against 0.9.11): unchanged
  within noise; Alleyway, which changes the scroll mid-line, 4-6% slower.
- 169 new unit tests (1036).

## 0.9.11 — Sound, part 2

- The wave channel (3) is heard: 32 4-bit samples from wave RAM through a
  one-byte buffer, volume 100/50/25%; after a trigger the buffer is kept
  and the first read (of position 1) comes one period plus 6 cycles later.
- DMG wave RAM rules: while the channel plays, the CPU reaches wave RAM
  only in the 2 cycles after the channel reads it, and only the byte being
  read (reads otherwise 0xFF, writes lost); a retrigger 1-2 cycles before a
  read corrupts the start of wave RAM. The timing constants were fitted to
  Blargg's `dmg_sound` 09, 10 and 12.
- The noise channel (4) is heard: the 15-bit (and 7-bit) shift register,
  with its sequences tabulated at start-up, so its cost doesn't depend on
  its clock rate (up to 524,288 clocks per second).
- One renderer for all channels (a held value, then a repeating list of
  levels), with the exact per-sample average; channels mixed as running
  totals. Sample positions are computed from each sample's time, which
  fixes a rounding error on samples that fall exactly on an edge.
- I/O register reads skip the checks for other memory regions: a read of
  LY takes 478 ns instead of 718.
- `tests/run_all_test_roms.py`: every ROM is run a frame at a time and
  watched on the serial port and at $A000, with cycle limits of about
  twice what each needs. 18 of 19 pass in about two minutes (was 12, with
  4 timeouts of ROMs that pass); `interrupt_time` needs Game Boy Color.
- Blargg `dmg_sound`: 13 of 13 (combined and 12 singles; was 9). All other
  test ROM results, game states, screens and instruction traces unchanged.
- Speed (uncapped, Python 3.10, alternating against 0.9.10): with sound on
  about 4% slower (two more channels); with sound off unchanged (identical
  profile). On Python 3.11 the slowest game with sound on measures 91.
- 40 new unit tests (867): the cycle-by-cycle reference covers all four
  channels; wave RAM access, noise tables, filter for wave and noise.

## 0.9.10 — Sound, part 1

- New APU (`src/apu.py`). Every sound register, the frame sequencer
  (512 Hz, from falling edges of DIV bit 4, including the extra tick on
  a DIV write), length counters, sweep and envelope for all four channels,
  applied at the exact cycle. NR52 shows which channels are playing.
  DMG quirks: the extra length clock when length is enabled before an
  odd step, trigger with length 0, DAC off, sweep overflow on trigger and
  the negate quirk, power off clearing the registers but not the length
  counters.
- Sound output (`src/audio.py`) for the two square-wave channels: 48 kHz
  stereo through SDL's audio device API (pygame 2), with NR50 master
  volume and NR51 panning. Each sample is the wave's average over its
  interval, so tones above what 48 kHz can carry don't fold back into
  audible whistles. Samples are computed lazily, in stretches between
  register writes and ticks, and only while sound is playing.
- Dynamic rate control: up to 0.5% more or fewer samples per frame keep
  50 ms in the sound card's buffer; after an underrun (pause, stall) the
  buffer restarts at that level.
- M mutes and unmutes; `--no-sound` starts without sound. Without a sound
  device the emulator runs silently and says so.
- Blargg `dmg_sound` singles: 9 of 12 (was 0). 09, 10 and 12 need the
  wave channel's playback (0.9.11). `tests/run_all_test_roms.py` now
  runs them (they report through cartridge RAM at $A000).
- Emulation changes only where a game reads the sound registers. Pokémon
  Gold reads NR52 and now sees its channels playing; its trace and two
  screenshots differ from 0.9.9. Every other game's state, screens and
  trace are unchanged, as are all other test ROM results.
- Speed (uncapped, Python 3.10, two alternating runs against 0.9.9): about
  2% slower with sound off, about 10% slower with sound on. With sound on,
  the two Pokémon games run at 56-60 fps on 3.10, just under full speed;
  on 3.11 the slowest game with sound on measures 91.
- 89 new unit tests (827), including a reference that steps the channels
  one T-cycle at a time.

## 0.9.9 — Speed on Python 3.10

- Loops that wait for LY or STAT to change are skipped up to the moment
  the value they read next changes. LY changes only at dot 452 of a line
  and dot 4 of line 153; STAT only at PPU events. Both are predictable, so
  the polling-loop skip of 0.9.6 now covers them too.
- Serial transfers no longer force the timer and PPU through the
  per-M-cycle path. Each bit shifts on a falling edge of counter bit 8, so
  they are counted in the timer's fast path, and the end of a transfer is
  one more predictable event for lazy sync, HALT and the interrupt horizon.
- Line drawing: the sprite search is done once for each OAM content and
  sprite height instead of on every line; tile rows are gathered with two
  strided slices.
- Speed (uncapped, Python 3.10, every game, two alternating runs against
  0.9.8): 22% faster on average, from +5% (Kirby's Dream Land, Zelda) to
  +61% (Wario Land II, a loop waiting on LY) and +44% (Alleyway, a serial
  transfer every frame). The window still runs at 59.73.
- No test result, game state, screen or instruction trace changes.
  230 new unit tests (738).

## 0.9.8 — Remaining DMG hardware

- The DMG OAM corruption bug: during the PPU's OAM scan (mode 2), an
  access to FE00-FEFF, or a 16-bit increment/decrement of a register
  holding such an address (INC/DEC rr, LD A,(HL±), PUSH, POP, CALL, RET,
  RST, interrupt dispatch), corrupts the OAM row the PPU is reading, with
  Pan Docs' write, read and read-during-increase patterns. Blargg
  `oam_bug` 3/9 -> 8/9. The ninth, `7-timing_effect`, is checked as part
  of the combined `oam_bug.gb`, which passes; alone it prints a long dump
  with the LCD off and had not finished after 40 billion cycles.
- MBC1 multicart: 1 MB MBC1 ROMs with a second header in bank 0x10 use
  the multicart wiring (bank bits 4-5 from the 2-bit register).
  mooneye 93 -> 94.
- No other test result, game state, screen or instruction trace changes.
  76 new unit tests (508).
- Speed (uncapped, Python 3.10, 11 games, two alternating runs against
  0.9.7): unchanged on average (-0.4%, within the run-to-run spread of
  about 5%). The window still runs at 59.73.

## 0.9.7 — Frame pacing

- The window runs at the hardware's 59.73 frames per second. pygame's
  `Clock.tick(60)` waits whole milliseconds (16 ms), so until 0.9.6 the
  window ran at about 62, 4% fast.
- New `src/pacing.py`: each frame's deadline is the previous one plus
  70,224 / 4,194,304 s, so late wake-ups don't add up. After a stall of
  more than 0.1 s, pacing restarts instead of running missed frames back
  to back.
- The fps readout in the console and debugger is measured over the last
  60 frames.
- Emulation unchanged. 11 new unit tests (432).

## 0.9.6 — Speed in gameplay

Uncapped gameplay speed (frames 700-1200, no frame pacing, no window) on Python 3.10, 0.9.5 → 0.9.6.
In the window (0.9.6: about 62 fps; 0.9.7: 59.73), faster games play at the paced rate:

| Game | 0.9.5 | 0.9.6 |
|---|---|---|
| Tetris | 54-55 | 132-133 |
| Kirby's Dream Land | 49-51 | 88-91 |
| Dr. Mario | 111-112 | 174-176 |
| Final Fantasy Legend | 121-122 | 185-190 |
| Super Mario Land | 89-91 | 122-126 |
| Super Mario Land 2 | 83-87 | 108-113 |
| Wario Land II | 57-58 | 70 |
| Alleyway | 55 | 66-68 |
| Zelda: Link's Awakening DX | 63-64 | 75 |
| Pokémon Red | 52 | 60 |
| Pokémon Gold | 52-55 | 58-63 |

On Python 3.11 every game runs at 98 fps or more.

- Polling loops: many games wait for the next frame in a loop that re-reads
  a flag in RAM until the VBlank handler sets it (77% of the instructions
  Tetris executes in play). Once such a loop repeats with identical
  registers, its passes are skipped up to the next point where an interrupt
  the CPU would dispatch could be requested; the timer and PPU catch up in
  one batch.
- HALT skip-ahead stops only at events that could wake the CPU, instead of
  at every PPU event.
- Lines are built as bytes and coloured with `bytes.translate`.

No change in behaviour: every executed instruction of 12 games, their states
and screens, and all test ROM results match v0.9.5.

## 0.9.5 — Timeline in the debugger

A fourth debugger tab, Timeline (F4): one captured frame drawn line by line
and dot by dot.

- The PPU mode at every point (OAM search, drawing, HBlank, VBlank), the
  STAT interrupt line, and stretches where the CPU is halted.
- The CPU's reads and writes of VRAM, OAM and the hardware registers, placed
  at the line and dot they happen; reads and writes blocked by the PPU are
  marked in red.
- Interrupt requests and dispatches, LY=LYC, OAM DMA start and end.
- Pointing at a line shows its drawing time split into its parts (172 dots,
  fine scroll, window, sprites) and the accesses near that point; events and
  accesses are also listed in time order.
- `C` or Capture records the next frame from line 0, running or paused; Live
  captures about 3 frames a second while the tab is shown.

Positions are exact to 4 dots (one M-cycle). An interrupt whose IF bit is
already set shows no new request. Recording runs only during a capture.

No change in behaviour or speed with the window closed: every executed
instruction of 12 games matches v0.9.4; test results unchanged.

## 0.9.4 — Memory and video in the debugger

The debugger window gets tabs: CPU (F1, as in 0.9.3), Memory (F2) and Video (F3).

- Memory: hex and text view of any address, with bytes that changed
  highlighted; buttons for each region and a Go to box; the cartridge's
  current ROM and RAM bank.
- Write breakpoints: click a byte; the game stops right after the instruction
  that writes it, and the status line names the address, old and new value
  and the writing instruction.
- Video: all 384 tiles, the background map with the visible screen outlined,
  the palettes, and the 40 sprites, marking those off screen or dropped by
  the 10-per-line limit. Pointing at a tile or the map shows its address.

Fix: with the debugger open, the emulator could crash with a segmentation
fault (also in 0.9.3). pygame keeps a pointer to the game window's Python
object inside SDL; the debugger let that object be freed, so later events
from the game window read freed memory. The object is now kept.

No change in behaviour or speed with the window closed: every executed
instruction of 12 games matches v0.9.3; test results unchanged.

## 0.9.3 — Debugger

A window that shows what the CPU is doing, opened and closed with D.

- Live disassembly around the current instruction, with how often each
  line ran in the last frame; registers, flags, stack; the I/O registers
  decoded into words; recent instructions with their cycle.
- Pause and resume (F5), step one instruction (F6), one scanline (F7) or
  one frame (F8); breakpoints by clicking a code line or by address.
- A breakpoint stops just before its instruction, with the timer and PPU
  brought up to that exact cycle.
- Drawn as a second pygame window: no extra dependency, and the game
  keys and debugger keys work whichever window has focus.

No change in behaviour or speed with the window closed: every executed
instruction of 12 games matches v0.9.2; test results unchanged.

## 0.9.2 — Frame loop

Removes most of the per-instruction call overhead.

- Each frame runs in one inline loop for the common case (CPU running,
  code in ROM/RAM, no DMA or pending interrupt); anything else goes
  through step() as before.

No change in behaviour: every executed instruction of 12 games matches
v0.9.1; test results unchanged. Gameplay speed of the slower games up
6-33% (Kirby 39 -> 51 fps, Tetris 41 -> 51, Zelda DX 53 -> 66).

## 0.9.1 — Lazy timer/PPU sync

Stops updating the timer and PPU after instructions nothing could observe.

- In the frame loop the timer and PPU are brought up to date only when
  something could observe them (I/O or video memory access, a possible
  interrupt, end of frame) instead of after every instruction.

No change in behaviour: every executed instruction of 12 games matches
v0.9; test results unchanged. Busy-waiting games 12-22% faster (Tetris
36 -> 44 fps, Kirby 33 -> 40, Zelda DX 34 -> 41).

## 0.9.0 — Speed, part 2

Faster instructions and an idle CPU that skips ahead.

- Dedicated handlers for the frequent instructions (loads, arithmetic,
  jumps, calls, LDH, all CB ops), generated from templates.
- A halted CPU skips ahead to the next PPU or timer event instead of
  idling one cycle at a time.
- The frame loop keeps fixed frame ends (emulated time ran ~0.02% slow).
- Window title shows the version; P switches between an
  evenly spaced green palette (new default), the classic one and grey.

No change in behaviour: every executed instruction of 12 games matches
v0.8 cycle for cycle; test results unchanged. 6 of 11 tested games now
reach full speed (e.g. Super Mario Land 36 -> 116 fps uncapped; the window
is capped at 60); Tetris 29 -> 36 fps.

## 0.8.0 — CPU speed

A three-fold speed-up of the CPU with identical behaviour.

- Opcodes are decoded once at start-up into a dispatch table, replacing
  two long comparison chains per instruction.
- The timer counts TIMA ticks arithmetically between events instead of
  looping over every M-cycle.
- Flags are a plain byte; plain memory reads and register access skip
  helper layers.
- Removed the unused second decoder and executor.

No change in behaviour: CPU state and screens of 12 games match v0.7
frame for frame, test results unchanged. Tetris 8.8 -> 28 fps, Super
Mario Land 15 -> 36 fps (full speed is 60).

## 0.7.0 — Timing

Timing to the individual memory access.

- Each CPU memory access happens on its own cycle; the timer, PPU and
  OAM DMA catch up before any access that can see them.
- OAM DMA takes 160 cycles, blocks OAM, can be restarted, and reads
  sources 0xE0-0xFF from work RAM.
- Pixel transfer gets longer with fine scroll, the window and sprites;
  LY and the OAM/VRAM access locks change on their hardware dots.
- Serial transfers take 8 bits at 8192 Hz and raise the serial interrupt.
- Joypad interrupt only for buttons in the selected group.

Blargg 17 -> 26 passing (all of mem_timing), mooneye 66 -> 93. The tests
still failing are for other models (DMG0, MGB, SGB, CGB), MBC1 multicart
and the DMG OAM corruption bug. About 5% slower.

## 0.6.0 — Graphics (PPU)

Correct window, sprite priority, LCD on/off and STAT interrupts.

- Window keeps its own line counter, is hidden when the background is off,
  and shifts left for WX < 7.
- Sprite-behind-background checks the background colour number, not the
  shade; overlapping sprites resolve by X then OAM index.
- LCD off stops the PPU (LY 0, no interrupts, blank screen); LCD on
  restarts at line 0.
- STAT interrupt fires once per rising edge of the combined STAT line;
  STAT writes keep read-only bits; LYC writes re-check the match.
- Line 153 reads LY 0 after its first dots.

dmg-acid2 now matches the reference (818 wrong pixels -> 0).
mooneye 62 -> 66 passing; Blargg unchanged. Wario Land II no longer stops
at a white screen after its intro.

## 0.5.0 — Interrupts and timer

Interrupt and timer edge cases as tested by mooneye.

- `DI` right after `EI` no longer lets an interrupt through.
- A second `EI` no longer restarts the one-instruction delay.
- Interrupt dispatch is decided after pushing PC's high byte; a push that
  overwrites IE can cancel it, as on hardware.
- `EI; HALT` with an interrupt waiting returns to the `HALT` instead of
  corrupting the handler's first instruction.
- Writing DIV can tick TIMA (falling edge of the selected counter bit).
- During the cycle TIMA reloads from TMA, TIMA writes are ignored and TMA
  writes also reach TIMA.
- Removed unused `src/timer.py`.

mooneye 53 -> 62 passing. Blargg and game output unchanged.

## 0.4.0 — Speed

First performance pass.

- Graphics decode each 8-pixel tile row with one table lookup and read video memory directly.
- Fast path for ROM and RAM reads; Gameboy Doctor mode checked once at start.
- The frame is drawn to the window in one call instead of pixel by pixel.
- Fixed: Gameboy Doctor mode no longer freezes the graphics.

About 2-3x faster (Tetris 4.5 -> 9.6 fps, Super Mario Land 5.2 -> 15.9 fps).
Output and test results are unchanged.

## 0.3.0 — Cartridge mappers

Games larger than 32 KB.

- MBC1, MBC2, MBC3 (with real-time clock) and MBC5, chosen from the ROM header.
- Battery saves: `<rom>.sav` (and `<rom>.rtc` for the clock), written on quit.
- STOP waits for a button press instead of acting on a Game Boy Color register.
- Fixed: signed tile numbers used the wrong base address (0x8800 instead of 0x9000),
  scrambling many games' graphics. Pulled forward from the graphics release.

Tests: Blargg 17/33 (combined cpu_instrs now passes), mooneye 53/111 (was 28),
MBC tests 27/28. All 12 test games reach their title or intro screen.

## 0.2.0 — Memory map

Memory and I/O behave as on DMG hardware; fixes the Tetris crash.

- Writes to ROM (0x0000-0x7FFF) are ignored. Fixes the Tetris crash when a game starts.
- Echo RAM writes now mirror to work RAM; 0xFEA0-0xFEFF is unusable.
- Unused I/O register bits read as 1; unmapped registers read 0xFF.
- Boot ROM switch (FF50) works.
- Illegal opcodes lock the CPU instead of crashing the emulator.
- After boot, P1 reads 0xCF and DIV counts on from 0xAB.

Tests: Blargg 16/33 non-sound ROMs pass (was 15), mooneye 28/111 (was 24).

## 0.1.0 — First working version

The first milestone: the emulator boots and runs games. A full code review at
this point set the work for 0.2 onwards.

- All 245 defined opcodes and 256 CB opcodes, with flags and instruction
  timing; background, window and sprite rendering; timer, interrupts,
  joypad, simulated boot state; pygame display; trace file and Gameboy
  Doctor log.
- ROM-only cartridges up to 32 KB; no mappers.

Tests: Blargg 15/33 (the 11 `cpu_instrs` singles and `instr_timing` pass),
mooneye 24/111, unit tests 12/13. Tetris crashes when a game starts.
About a tenth of full speed.
