# SnekBoy

SnekBoy is an original Game Boy (DMG) emulator written in pure Python, with pygame for the display and input. It models the Sharp LR35902 CPU, the timer, the interrupts, the picture processing unit (PPU), OAM DMA, the serial port, the sound registers and the common cartridge mappers, timed to the individual memory access. It runs the commercial games it has been tested with, and every DMG-specific mooneye acceptance test passes. All four sound channels are played.

<img width="462" height="176" alt="SnekBoy" src="https://github.com/user-attachments/assets/cd4fc784-ecff-4798-a9d1-94cecba4cec5" />

The project is a learning exercise in hardware emulation: it aims to be correct first and readable second, and then as fast as pure Python allows. Its full development history, including what was wrong at each release, how it was diagnosed and why each fix is correct, is written up in the [Developer's Logbook](docs/developer_logbook.html). The [Developer's Guide](docs/developer_guide.html) teaches how a Game Boy works and how SnekBoy models it, from binary numbers to every part of the source, for readers new to emulation.

<img width="320" height="288" alt="SnekBoy running a game intro: a ship in a thunderstorm" src="docs/images/intro.gif" />

## Status at a glance

| Area | State |
|---|---|
| CPU | All 245 defined opcodes and 256 CB opcodes; HALT bug, EI delay and interrupt dispatch as on hardware; the 11 undefined opcodes lock the CPU |
| Timing | Each memory access happens on its own M-cycle; the timer, PPU and DMA catch up before any access that can observe them |
| Graphics | Background, window and sprites; pixel-exact on dmg-acid2; mode-3 length varies with scroll, window and sprites; register changes in the middle of a line (scroll, palettes, LCDC, window) take effect at the right pixel |
| Cartridges | ROM only, MBC1 (including 1 MB multicarts), MBC2, MBC3 (with real-time clock), MBC5; battery saves |
| Other hardware | Timer with all edge cases tested by mooneye; OAM DMA; the DMG OAM corruption bug; serial port timing (no link partner); joypad |
| Sound | All four channels: two square waves, the wave channel and noise. Every register, the frame sequencer, length, sweep, envelope and the DMG's wave RAM access rules, exact to the cycle; 48 kHz stereo, each sample averaged over its interval |
| Not implemented | Game Boy Color |
| Debugger | Optional window (`D` key): live disassembly, registers, stack, decoded I/O registers; memory view; tiles, background map and sprites; a timeline of one frame, exact to the dot; pause, single-step, code and write breakpoints |
| Speed | Uncapped on Python 3.10, 9 of the 11 commercial games tested emulate clearly faster than the hardware in gameplay, with or without sound; the two Pokémon games run at about full speed. On Python 3.11 all 11 have room to spare with sound on. The window is paced to the hardware's 59.73 fps |

## Quick start

Requirements: Python 3.9 or newer (developed on 3.10) and pygame 2.

```bash
git clone https://github.com/andrebvq/snekboy.git
cd snekboy
pip install pygame
python -m src.emulator path/to/game.gb
```

`--no-sound` starts without sound, and `--trace` writes a debug trace to `tracing/tracing.txt` (see [Debugging tools](#debugging-tools)); options can go before or after the ROM, and `--help` lists them. Run without a ROM, it shows a test pattern. Battery-backed games save to `<rom>.sav`, with the MBC3 clock in `<rom>.rtc`, however the emulator stops: ESC, closing the window, Ctrl+C or an error. The file is replaced only once the new one is completely written.

### Controls

| Game Boy | Key | | Game Boy | Key |
|---|---|---|---|---|
| A | A | | Up | I |
| B | S | | Down | K |
| Start | Z | | Left | J |
| Select | X | | Right | L |
| Switch palette (green, classic, grey) | P | | Quit | ESC |
| Open or close the debugger | D | | Mute or unmute sound | M |

## Project structure

```
snekboy/
├── src/
│   ├── emulator.py           # entry point: window, frame loop, saves, tracing hooks
│   ├── cpu.py                # CPU core: dispatch, interrupts, timer, per-access timing, frame loop
│   ├── cpu_decoder.py        # opcode decoder (used once at start-up to build the dispatch table)
│   ├── instructions_impl.py  # generic instruction handlers
│   ├── fast_ops.py           # dedicated handlers for frequent opcodes, generated from templates
│   ├── opcodes.py            # opcode table: mnemonics, lengths, T-cycles, flags
│   ├── registers.py          # registers and the flag byte
│   ├── memory.py             # memory map, I/O registers, OAM DMA, serial, access locks
│   ├── cartridge.py          # ROM header, MBC1/2/3/5 mappers, real-time clock, battery saves
│   ├── ppu.py                # PPU: modes, STAT line, background, window, sprites
│   ├── apu.py                # sound: registers, frame sequencer, channels, samples
│   ├── audio.py              # sound output: sample queue, sound card, rate control
│   ├── joypad.py             # P1 register and joypad interrupt
│   ├── display.py            # pygame window, palettes, keyboard
│   ├── pacing.py             # frame pacing at 59.73 frames per second
│   ├── debugger/             # debugger: recorder, breakpoints, disassembler, I/O decoder, window
│   ├── tracer.py             # trace file writer
│   ├── gameboy_doctor.py     # Gameboy Doctor log output
│   ├── version.py            # single source of the version number
│   └── utils.py
├── tests/                    # pytest unit tests and a Blargg ROM runner (see tests/README.md)
├── test_roms/                # Blargg's test ROMs with their sources
├── tools/disassemble_rom.py  # prints the first instructions at a ROM's entry point
├── docs/                     # documentation (see below)
├── CHANGELOG.md
└── pyproject.toml
```

### How a frame runs

The window loop asks the CPU to run 70,224 T-cycles, one frame, with `cpu.run_until_cycle()`. That loop runs instructions through a dispatch table built at start-up. The timer and PPU are brought up to date only when something could observe them: an I/O or video-memory access, a point where an interrupt could be raised, or the end of the frame. A halted CPU, or one polling RAM in a loop for the next frame, skips ahead to the next point where an interrupt it would act on could be requested. The PPU draws each line into a buffer, and the frame is shown and paced to the hardware's 59.73 frames per second (`src/pacing.py`). [docs/architecture.md](docs/architecture.md) describes each part.

## Accuracy

| Test suite | Passing | What still fails, and why |
|---|---|---|
| Blargg `cpu_instrs` (combined and 11 singles) | 12 / 12 | — |
| Blargg `instr_timing`, `mem_timing`, `mem_timing-2`, `halt_bug` | 9 / 9 | — |
| Blargg `interrupt_time` | 0 / 1 | Needs Game Boy Color double speed |
| Blargg `dmg_sound` (combined and 12 singles) | 13 / 13 | — |
| Blargg `oam_bug` | 8 / 9 | `7-timing_effect` alone is too slow to finish (over 40 billion cycles); the combined ROM, which includes it, passes |
| mooneye-test-suite (DMG-relevant set) | 94 / 111 | Every failure targets another model (DMG0, MGB, SGB, CGB, AGB) |
| dmg-acid2 | exact | 0 wrong pixels against the reference image |
| Mealybug Tearoom (DMG set) | 19 / 24 | The other 5 differ by 2-148 pixels of 23,040: WX = 0 with fine scroll, a window toggled with WX = LY, pixel 0 after a sprite at X < 8 |
| Unit tests (pytest) | 1084 / 1084 | — |

The mooneye and Mealybug Tearoom ROMs are not included in this repository.

### Speed

Measured by a harness on a set of 11 commercial games covering every supported mapper: frames 700-1200 after scripted Start and A presses, with no frame pacing and no window shown. The numbers say how fast emulation could run. In the window, every game that measures above 59.73 plays at exactly the hardware's rate, and the rest is spare time.

| Python | Uncapped gameplay fps | Faster than full speed |
|---|---|---|
| 3.10, sound off | 61 to 235 | 9 of 11 clearly; the two Pokémon games at about full speed (57-65 across days) |
| 3.10, sound on | 58 to 180 | 9 of 11; the two Pokémon games at 58-62 |
| 3.11, sound on | the slowest three 87 to 110 | 11 of 11 |

Sound costs about 9% on average while it plays (the samples are computed only then) and nothing measurable when off. Python 3.11 runs SnekBoy 1.4-1.7× faster than 3.10 and is recommended. Games that wait for the next frame with `HALT`, or in a loop that polls a flag in RAM, LY or STAT, run fastest: those waits are skipped. The games that cost the most per emulated frame are the ones that do the most work in their own code.

## Testing

```bash
pip install pytest
python -m pytest tests            # 1084 unit tests, about three minutes
python tests/run_all_test_roms.py # 19 Blargg ROMs from test_roms/, about two minutes
```

The unit tests cover each component. Several are differential: the optimised paths are run against the generic code on random states, and each such test was checked by planting a bug and confirming that it fails. [tests/README.md](tests/README.md) lists what each file covers.

## Debugging tools

### Debugger window

Press `D` while a game runs to open a second window showing what the game is doing; press `D` again to close it. While it is closed, the emulator runs exactly as without it. The window has four tabs.

| Tab | Shows |
|---|---|
| CPU (F1) | Disassembly around the current instruction (`>`), with how many times each line ran in the last frame (`x412`); click a line to set or clear a breakpoint (`*`). Registers, flags, IME, cycle count, LY; the stack; recent instructions with the T-cycle each started on; the I/O registers decoded into words |
| Memory (F2) | Any address range in hex and text, with bytes that changed highlighted. Buttons for each region, a Go to box, the cartridge's current ROM and RAM bank. Click a byte to set or clear a write breakpoint |
| Video (F3) | All 384 tiles; the background map with the visible screen outlined; the palettes; the 40 sprites with position, tile and flags, marking those off screen or dropped by the 10-per-line limit. Point at a tile or the map to see its address |
| Timeline (F4) | One captured frame, line by line and dot by dot: the PPU mode at every point, the STAT interrupt line, HALT, the CPU's reads and writes of video memory, OAM and the hardware registers (blocked ones in red), interrupt requests (including requests for one already pending) and dispatches, LY=LYC and OAM DMA, each at its exact line and dot. Point at it for the line's drawing time and what happened there; the events and accesses are also listed in order. `C` or Capture records the next frame, running or paused; Live captures about 3 frames a second while the tab is shown. A capture steps the PPU one dot at a time, so it takes about a tenth of a second |

| Key | Action |
|---|---|
| F5 | Pause or resume |
| F6 | Run one instruction |
| F7 | Run to the next scanline |
| F8 | Run to the end of the frame |

The keys, including the game buttons, work in either window. ESC or the window's close button closes the debugger.

A code breakpoint stops the game just before that instruction runs; a write breakpoint stops it just after the instruction that wrote, and the status line names the address, the old and new value and the writing instruction. Either way, the timer and PPU are brought up to that exact cycle. Writes made by the hardware itself (the timer counting, OAM DMA) don't trigger write breakpoints. Paused mid-frame, the game window shows the frame as far as it has been drawn. With the window open, the emulator runs slower, and slower again in Live mode.

### Other tools

| Tool | How to use | What it gives |
|---|---|---|
| Trace file | `--trace` (off by default) | `tracing/tracing.txt` with LCD on/off writes, sampled VRAM writes and LY reads, DMA starts and a state line each second ([docs/tracing.md](docs/tracing.md)) |
| Gameboy Doctor | `GAMEBOY_DOCTOR=1` | a CPU state log in the format of [Gameboy Doctor](https://github.com/robert/gameboy-doctor), for comparing against reference logs |
| Disassembler | `python tools/disassemble_rom.py rom.gb` | the first 50 instructions from 0x0100 |

## Documentation

| Document | Contents |
|---|---|
| [Developer's Guide](docs/developer_guide.html) | A course from zero to reading the whole source: numbers and bits, then the CPU, interrupts and timer, memory, cartridges, graphics, PPU timing, sound, the frame loop, speed techniques, the debugger, testing and a map of the repository. Each chapter explains the hardware, shows the code that models it (checked against the source by a test) and ends with questions. Open it in a browser. |
| [Developer's Logbook](docs/developer_logbook.html) | Every release from 0.1 to 1.0.1: the state of the emulator, the problems and their diagnosis, each fix with the hardware behaviour behind it, and how it was verified. Open it in a browser. |
| [docs/architecture.md](docs/architecture.md) | How the emulator is built: components, timing model, frame loop, optimisations |
| [docs/gameboy_reference.md](docs/gameboy_reference.md) | Compact Game Boy hardware reference: memory map, registers, timings |
| [docs/opcode_reference.md](docs/opcode_reference.md) | Instruction groups with cycles and flag effects |
| [docs/tracing.md](docs/tracing.md) | The trace file format |
| [tests/README.md](tests/README.md) | The test suite |
| [CHANGELOG.md](CHANGELOG.md) | All changes, release by release |

## Versioning

**Current version: 1.0.1 (fixes from an external review).** The emulator covers the original Game Boy as planned: CPU, timer, interrupts, PPU with mid-line effects, OAM DMA, serial timing, all four sound channels and the common mappers, timed to the memory access. 1.0.0 added the [Developer's Guide](docs/developer_guide.html), made the debugger's timeline exact to the dot, and re-verified the whole emulator. 1.0.1 fixes the real problems an outside review found: saves now survive Ctrl+C and crashes, sound recovers cleanly from underruns and debugger pauses, and a few rare hardware details (cancelled serial transfers, the DMG STAT-write interrupt, HBlank writes during mid-line drawing) are corrected; the trace file is now opt-in (`--trace`). The 11 games and every test ROM give the same results as 1.0.0.

Releases were numbered 0.x while features and accuracy were being built, and 0.9.1 to 0.9.12 for performance and polish on the way to 1.0. Later releases (save states, more cartridge types, the link cable) will be 1.x. Each release is a tagged merge of one pull request. [CHANGELOG.md](CHANGELOG.md) lists every release, and the [Developer's Logbook](docs/developer_logbook.html) explains each one in depth.

## References

| Resource | Used for |
|---|---|
| [Pan Docs](https://gbdev.io/pandocs/) | The main hardware reference |
| [GBEDG](https://github.com/Hacktix/GBEDG) | Timer, PPU and edge-case details |
| [Opcode table](https://www.pastraiser.com/cpu/gameboy/gameboy_opcodes.html) | Instruction lengths, cycles and flags |
| [Blargg's test ROMs](https://gbdev.gg8.se/files/roms/blargg-gb-tests/) (Shay Green) | CPU, timing, HALT and sound tests |
| [Gameboy sound hardware](https://gbdev.gg8.se/wiki/articles/Gameboy_sound_hardware) (gbdev wiki) | Sound: frame sequencer, quirks, power behaviour, wave RAM, noise register |
| [mooneye-test-suite](https://github.com/Gekkio/mooneye-test-suite) (Joonas Javanainen) | Hardware edge cases per model |
| [dmg-acid2](https://github.com/mattcurrie/dmg-acid2) (Matt Currie) | PPU rendering test |
| [Mealybug Tearoom tests](https://github.com/mattcurrie/mealybug-tearoom-tests) (Matt Currie) | Mid-line register changes, with DMG reference screenshots and PPU notes |
| [Gameboy Doctor](https://github.com/robert/gameboy-doctor) (Robert Heaton) | CPU log comparison |
| [SameBoy](https://sameboy.github.io/), [Gambatte](https://github.com/sinamas/gambatte), [BGB](https://bgb.bircd.org/) | Reference emulators for behaviour questions |
| [r/EmuDev](https://www.reddit.com/r/EmuDev/), [gbdev.io](https://gbdev.io/) | Community |

Thanks to the authors of these test ROMs and documents. This kind of project is not possible without them.

## License

MIT. See [LICENSE](LICENSE).
