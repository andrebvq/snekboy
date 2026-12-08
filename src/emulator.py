"""
Main emulator loop with display
"""

from src.cpu import CPU
from src.display import Display
from src.tracer import Tracer
from src.debugger import BreakpointHit, Recorder, step_instruction, cycles_to_next_line
from src.debugger.timeline import capture_frame, cycles_to_frame_start
from src.audio import AudioOutput
import time


class Emulator:
    """Game Boy Emulator with display"""

    # CPU cycles per frame: 154 lines of 456 dots. At 4,194,304 Hz that is
    # 59.73 frames per second, the rate the window is paced to
    CYCLES_PER_FRAME = 70224

    def __init__(self, rom_path=None, enable_tracing=False, trace_file="tracing/tracing.txt", sound=True):
        """
        Initialize emulator

        Args:
            rom_path: Optional path to ROM file to load
            enable_tracing: Enable execution tracing to tracing.txt
            trace_file: Path to trace file (default: tracing.txt in current directory)
        """
        import os
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        trace_path = os.path.join(project_root, trace_file)
        self.tracer = Tracer(trace_path, enabled=enable_tracing)
        self.enable_tracing = enable_tracing
        self.trace_file = trace_path

        # Tracing state
        self.vram_write_count = 0
        self.ly_read_count = 0
        self.last_lcdc = 0x00

        # Now initialize CPU and display
        self.cpu = CPU()
        self.display = Display()
        self.running = False
        self.sound = sound
        self.audio = None               # opened by run(); headless use stays silent

        # Debugger (D key): window, instruction recorder, paused state
        self.debugger = None
        self.recorder = None
        self.paused = False
        self.pause_reason = ""
        self.capture_pending = False        # Capture asked for while running

        if self.enable_tracing:
            self._setup_tracing()

        if rom_path:
            self.load_rom(rom_path)

    def _setup_tracing(self):
        """Setup memory tracing hooks"""
        # Save original methods
        self.original_read = self.cpu.memory.read_byte
        self.original_write = self.cpu.memory.write_byte

        # Create traced versions
        def traced_read(address):
            result = self.original_read(address)

            if address == 0xFF44:
                self.ly_read_count += 1
                if self.ly_read_count % 1000 == 0:
                    self.tracer.log_ly_read(self.cpu.total_cycles, self.cpu.registers._pc, result)

            return result

        def traced_write(address, value):
            if address == 0xFF40:
                if value != self.last_lcdc:
                    self.tracer.log_lcdc_write(self.cpu.total_cycles, self.cpu.registers._pc, value)
                    self.last_lcdc = value

            if 0x8000 <= address <= 0x9FFF and value != 0x00:
                self.vram_write_count += 1
                if self.vram_write_count <= 100 or self.vram_write_count % 100 == 0:
                    self.tracer.log_vram_write(self.cpu.total_cycles, self.cpu.registers._pc, address, value)

            if address == 0xFF46:
                self.tracer.log_dma_trigger(self.cpu.total_cycles, self.cpu.registers._pc, value)

            return self.original_write(address, value)

        # Replace methods
        self.cpu.memory.read_byte = traced_read
        self.cpu.memory.write_byte = traced_write

    def load_rom(self, rom_path):
        """Load a ROM file"""
        print(f"Loading ROM: {rom_path}")
        self.cpu.memory.load_rom_file(rom_path)

        # Battery-backed cartridge RAM is kept next to the ROM as <name>.sav
        import os
        cart = self.cpu.memory.cartridge
        self.save_path = os.path.splitext(rom_path)[0] + ".sav" if cart.battery else None
        if self.save_path:
            cart.load(self.save_path)

        # Simulate boot ROM
        self.cpu.simulate_boot()

        if self.enable_tracing:
            self.tracer.log_section("ROM LOADED AND BOOT ROM SIMULATED")
            self.tracer.log_state(self.cpu.total_cycles,
                                self.cpu.memory.read_byte(0xFF44),
                                self.cpu.memory.read_byte(0xFF40),
                                self.cpu.registers._pc)

        print("ROM loaded successfully")

    def run(self):
        """Main emulator loop"""
        self.running = True
        frame_count = 0
        start_time = time.time()

        print("Starting emulator...")
        if self.enable_tracing:
            print(f"Tracing enabled - logging to: {self.trace_file}")
            # Immediately log startup info to ensure file has content
            self.tracer.log_section("EMULATOR STARTED")
            self.tracer.log(f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}")
            self.tracer.log(f"Trace file: {self.trace_file}")
            self.tracer.log("")

        print("Controls:")
        print("  A/B/Start/Select: A, S, Z, X")
        print("  D-Pad (Up/Down/Left/Right): I, K, J, L")
        print("  Palette: P (green / classic / grey)")
        print("  Debugger: D (F5 run/pause, F6 step, F7 line, F8 frame)")
        print("  Sound: M (mute / unmute)")
        print("  Quit: ESC")
        print()

        if self.sound:
            self.audio = AudioOutput(self.cpu.memory.apu)
            if not self.audio.open():
                print(f"Sound off: no audio device ({self.audio.error})")

        # Track VBlank for logging
        last_if = self.cpu.memory._data[0xFF0F] if hasattr(self.cpu.memory, '_data') else 0

        # Whatever ends the loop (ESC, the window closing, Ctrl+C, an error),
        # the battery save is written and the devices are closed.
        try:
            frame_end = self.cpu.total_cycles
            while self.running:
                # Handle events (keyboard, quit, etc.) and update joypad
                if not self.display.handle_events(self.cpu.memory.joypad):
                    self.running = False
                    break

                commands = self.display.commands + (self.debugger.commands if self.debugger else [])
                self.display.commands.clear()
                if self.debugger:
                    self.debugger.commands.clear()
                for command in commands:
                    frame_end = self._debug_command(command, frame_end)
                if self.audio:
                    self.audio.set_paused(self.paused)

                # Run CPU for one frame worth of cycles. The frame end is a fixed
                # cycle count, so cycles the last instruction ran past it count
                # towards the next frame instead of being dropped. A breakpoint
                # can stop the frame early; it then continues from where it stopped.
                try:
                    if not self.paused:
                        while self.cpu.total_cycles >= frame_end:
                            frame_end += self.CYCLES_PER_FRAME
                        if self.debugger and (self.capture_pending or self.debugger.live_due(frame_count)):
                            self.capture_pending = False
                            self._capture()
                        else:
                            self.cpu.run_until_cycle(frame_end)
                        if self.recorder:
                            self.recorder.end_frame()
                        if self.audio:
                            self.audio.end_frame()
                except BreakpointHit as hit:
                    self.paused, self.pause_reason = True, hit.args[0]
                    if getattr(hit, "timeline", None) is not None and self.debugger:
                        self.debugger.timeline = hit.timeline
                except NotImplementedError as e:
                    print(f"\nError: Unimplemented instruction: {e}")
                    print(f"PC: 0x{self.cpu.registers._pc:04X}")
                    print(f"Total cycles: {self.cpu.total_cycles:,}")
                    self.running = False
                    break
                except Exception as e:
                    print(f"\nError: {e}")
                    import traceback
                    traceback.print_exc()
                    self.running = False
                    break

                # Render frame
                screen_buffer = self.cpu.ppu.get_screen_buffer()
                self.display.render(screen_buffer)

                # Wait for the next frame: 59.73 per second, as on the hardware
                self.display.limit_fps()

                # The debugger redraws every other frame while the game runs (its
                # text can't be read faster anyway) and every frame when paused.
                if self.debugger and (self.paused or frame_count % 2 == 0):
                    self.debugger.update(self.paused, frame_count, self.display.get_fps(), self.pause_reason)

                # Track VBlank for logging
                if self.enable_tracing and hasattr(self.cpu.memory, '_data'):
                    current_if = self.cpu.memory._data[0xFF0F]
                    if (current_if & 0x01) and not (last_if & 0x01):
                        # VBlank just fired, log every 60th (once per second)
                        if frame_count % 60 == 0:
                            self.tracer.log_vblank(self.cpu.total_cycles)
                    last_if = current_if

                # Debug info every second
                frame_count += 1
                if frame_count % 60 == 0:
                    elapsed = time.time() - start_time
                    fps = self.display.get_fps()
                    ly = self.cpu.memory.read_byte(0xFF44)
                    lcdc = self.cpu.memory.read_byte(0xFF40)

                    print(f"FPS: {fps:.1f} | Cycles: {self.cpu.total_cycles:,} | "
                          f"LY: {ly} | LCDC: 0x{lcdc:02X}")

                    # Log state to trace file
                    if self.enable_tracing:
                        self.tracer.log_state(self.cpu.total_cycles, ly, lcdc, self.cpu.registers._pc)
        except KeyboardInterrupt:
            pass
        finally:
            self._shutdown()

    def _shutdown(self):
        """Write the save, then close the tracer, debugger, sound and window. The
        save comes first, so nothing that fails while closing can lose it."""
        try:
            self.save()
        except OSError as e:
            print(f"Could not write the save: {e}")
        print("\nEmulator stopped")

        # Close tracer
        if self.enable_tracing:
            self.tracer.log_section("EMULATOR STOPPED")
            self.tracer.log(f"Total cycles: {self.cpu.total_cycles:,}")
            self.tracer.log(f"Total VRAM writes: {self.vram_write_count}")
            self.tracer.log(f"Total LY reads: {self.ly_read_count}")
            self.tracer.close()
            print(f"Trace file closed: {self.trace_file}")

        if self.debugger:
            self._toggle_debugger()
        if self.audio:
            self.audio.close()
        self.display.close()

    def _toggle_debugger(self):
        """Open or close the debugger window. While it is closed the CPU has
        no instruction hook, so the emulator runs exactly as without it."""
        if self.debugger:
            self.recorder.detach()                  # also removes a write-breakpoint wrapper
            self.display.event_filter = None
            self.debugger.close()
            self.debugger, self.paused, self.pause_reason = None, False, ""
            self.capture_pending = False
            return
        from src.debugger.window import DebuggerWindow
        if self.recorder is None:
            self.recorder = Recorder(self.cpu)      # breakpoints survive closing the window
        self.debugger = DebuggerWindow(self.cpu, self.recorder, self.display)
        self.display.event_filter = self.debugger.handle_event
        self.recorder.attach()

    def _debug_command(self, command, frame_end):
        """Handle D and F5-F8. Returns the (possibly moved) frame end."""
        if command == "debug":
            self._toggle_debugger()
            return frame_end
        if command == "mute":
            if self.audio:
                print("Sound muted" if self.audio.toggle_mute() else "Sound on")
            return frame_end
        if not self.debugger:
            return frame_end
        cpu, rec = self.cpu, self.recorder
        if command == "run":
            if self.paused:
                rec.resume()                        # continue past a breakpoint here
                self.paused, self.pause_reason = False, ""
            else:
                self.paused, self.pause_reason = True, "paused"
            return frame_end
        if command == "capture":
            if not self.paused:
                self.capture_pending = True         # during the next frame's run
                return frame_end
            self.pause_reason = "captured frame"
            rec.resume()
        else:
            self.paused, self.pause_reason = True, command
        try:
            if command == "capture":
                self._capture()
            elif command == "step":
                self.pause_reason = step_instruction(cpu, rec) or "step"
            elif command == "line":
                rec.resume()
                cpu.run_until_cycle(cpu.total_cycles + cycles_to_next_line(cpu))
            elif command == "frame":
                rec.resume()
                while cpu.total_cycles >= frame_end:
                    frame_end += self.CYCLES_PER_FRAME
                cpu.run_until_cycle(frame_end)
                rec.end_frame()
        except BreakpointHit as hit:
            self.pause_reason = hit.args[0]
            if getattr(hit, "timeline", None) is not None:
                self.debugger.timeline = hit.timeline
        return frame_end

    def _capture(self):
        """Run to the start of line 0, then record one whole frame on the
        Timeline tab. The emulator's frame counting carries on from there."""
        cpu = self.cpu
        cpu.run_until_cycle(cpu.total_cycles + cycles_to_frame_start(cpu))
        self.debugger.timeline = capture_frame(cpu, cpu.total_cycles + self.CYCLES_PER_FRAME, self.recorder)

    def save(self):
        """Write battery-backed cartridge RAM to the .sav file."""
        if getattr(self, "save_path", None):
            self.cpu.memory.cartridge.save(self.save_path)
            print(f"Saved: {self.save_path}")

    def run_headless(self, max_cycles=1_000_000):
        """
        Run emulator without display (for testing)

        Args:
            max_cycles: Maximum cycles to run
        """
        print(f"Running headless for {max_cycles:,} cycles...")

        cycles_run = 0
        while cycles_run < max_cycles:
            try:
                cycles = self.cpu.step()
                cycles_run += cycles
            except NotImplementedError as e:
                print(f"\nError: Unimplemented instruction: {e}")
                print(f"PC: 0x{self.cpu.registers._pc:04X}")
                break
            except Exception as e:
                print(f"\nError: {e}")
                import traceback
                traceback.print_exc()
                break

        print(f"Completed {cycles_run:,} cycles")
        print(f"LY: {self.cpu.memory.read_byte(0xFF44)}")
        print(f"LCDC: 0x{self.cpu.memory.read_byte(0xFF40):02X}")

        # Get screen buffer stats
        screen = self.cpu.ppu.get_screen_buffer()
        colors_used = set()
        for row in screen:
            colors_used.update(row)
        print(f"Colors used in screen buffer: {sorted(colors_used)}")


def parse_args(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="python -m src.emulator",
                                     description="SnekBoy, a Game Boy (DMG) emulator.")
    parser.add_argument("rom", nargs="?", help="ROM file (.gb); without one, a test pattern is shown")
    parser.add_argument("--trace", action="store_true",
                        help="write a debug trace to tracing/tracing.txt (slower)")
    parser.add_argument("--no-trace", action="store_true",
                        help="no trace (the default since 1.0.1; kept for old command lines)")
    parser.add_argument("--no-sound", action="store_true", help="run without sound")
    args = parser.parse_args(argv)
    if args.trace and args.no_trace:
        parser.error("--trace and --no-trace together")
    return args


def _test_pattern(enable_tracing):
    """No ROM: a checkerboard background, to see that the window and PPU work."""
    emu = Emulator(enable_tracing=enable_tracing)

    # Write some test tile data to VRAM
    # Tile 0: Checkerboard pattern
    tile_data = [
        0xAA, 0x55,  # Line 0: 10101010, 01010101
        0x55, 0xAA,  # Line 1: 01010101, 10101010
        0xAA, 0x55,  # Line 2
        0x55, 0xAA,  # Line 3
        0xAA, 0x55,  # Line 4
        0x55, 0xAA,  # Line 5
        0xAA, 0x55,  # Line 6
        0x55, 0xAA,  # Line 7
    ]

    # Write tile to VRAM (tile 1 at 0x8000)
    for i, byte in enumerate(tile_data):
        emu.cpu.memory.write_byte(0x8010 + i, byte)

    # Fill tile map with tile 1
    for i in range(32 * 32):
        emu.cpu.memory.write_byte(0x9800 + i, 1)

    # Enable LCD
    emu.cpu.memory.write_byte(0xFF40, 0x91)  # LCD on, BG on

    print("Test pattern created. Starting emulator...")
    emu.run()


def main(argv=None):
    args = parse_args(argv)
    if args.rom:
        Emulator(args.rom, enable_tracing=args.trace, sound=not args.no_sound).run()
    else:
        print("No ROM given: showing a test pattern (python -m src.emulator --help for options)")
        _test_pattern(args.trace)


if __name__ == '__main__':
    main()
