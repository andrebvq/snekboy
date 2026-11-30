"""
Run All Blargg Test ROMs

This script systematically runs all available Blargg test ROMs and reports results.
They report through the serial port, or through cartridge RAM at $A000
(the newer ones, including the sound tests); both are checked.

Usage:
    python tests/run_all_test_roms.py
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.cpu import CPU

def _a000_result(cpu):
    """Blargg's newer ROMs also report through cartridge RAM: once A001-A003
    hold DE B0 61, A000 is 0x80 while the test runs, then 0 for passed or an
    error code, with the text from A004. None while unfinished."""
    cart = getattr(cpu.memory, 'cartridge', None)
    ram = cart.ram if cart is not None else None
    if not ram or bytes(ram[1:4]) != b'\xde\xb0\x61' or ram[0] == 0x80:
        return None
    text = bytes(ram[4:0x400]).split(b'\0')[0].decode('latin-1')
    return ('PASS' if ram[0] == 0 else 'FAIL'), text


def run_test_rom(rom_path, max_cycles=20_000_000):
    """
    Run a test ROM one frame at a time until it reports, through the serial
    port ("Passed"/"Failed") or through cartridge RAM at $A000.

    Returns:
        (status, output, cycles)
        status: 'PASS', 'FAIL', 'TIMEOUT', 'ERROR'
    """
    if not os.path.exists(rom_path):
        return 'ERROR', f'ROM not found: {rom_path}', 0

    try:
        cpu = CPU()
        cpu.memory.load_rom_file(rom_path)

        while cpu.total_cycles < max_cycles:
            cpu.run_until_cycle(cpu.total_cycles + 70224)
            out = cpu.memory.get_serial_output()
            if 'Passed' in out:
                return 'PASS', out, cpu.total_cycles
            if 'Failed' in out:
                return 'FAIL', out, cpu.total_cycles
            result = _a000_result(cpu)
            if result:
                return result[0], result[1], cpu.total_cycles
        return 'TIMEOUT', cpu.memory.get_serial_output(), cpu.total_cycles

    except Exception as e:
        return 'ERROR', str(e), 0


def main():
    print('=' * 80)
    print('BLARGG TEST ROM SUITE')
    print('=' * 80)
    print()

    # Define test ROMs with their expected behavior
    test_roms = [
        # CPU instruction tests
        # (file, description, cycle limit: about twice what the ROM needs)
        ('cpu_instrs.gb', 'CPU Instructions (all)', 450_000_000),
        ('03-op_sp_hl.gb', 'Test 03: OP SP,HL', 20_000_000),

        # Timing tests
        ('instr_timing/instr_timing.gb', 'Instruction Timing', 10_000_000),
        ('interrupt_time/interrupt_time.gb', 'Interrupt Timing (needs CGB double speed)', 10_000_000),

        # Memory timing
        ('mem_timing/mem_timing.gb', 'Memory Timing', 15_000_000),
        ('mem_timing-2/mem_timing.gb', 'Memory Timing 2', 25_000_000),

        # Special cases
        ('halt_bug.gb', 'HALT Bug', 15_000_000),
    ]
    # Sound (APU)
    sound_dir = os.path.join('test_roms', 'dmg_sound', 'rom_singles')
    sound_roms = sorted(os.listdir(sound_dir)) if os.path.isdir(sound_dir) else []

    results = []

    for rom_file, description, max_cycles in test_roms:
        rom_path = os.path.join('test_roms', rom_file)

        print(f'Testing: {description}')
        print(f'  ROM: {rom_file}')

        status, output, cycles = run_test_rom(rom_path, max_cycles)

        # Format result
        if status == 'PASS':
            result_str = '\033[92m[PASS]\033[0m' if sys.stdout.isatty() else '[PASS]'
        elif status == 'FAIL':
            result_str = '\033[91m[FAIL]\033[0m' if sys.stdout.isatty() else '[FAIL]'
        elif status == 'TIMEOUT':
            result_str = '\033[93m[TIMEOUT]\033[0m' if sys.stdout.isatty() else '[TIMEOUT]'
        else:
            result_str = '\033[91m[ERROR]\033[0m' if sys.stdout.isatty() else '[ERROR]'

        print(f'  Result: {result_str}')
        print(f'  Cycles: {cycles:,}')

        # Show relevant output
        if output.strip():
            lines = output.strip().split('\n')
            last_line = lines[-1] if lines else ''
            if last_line:
                # Truncate if too long
                if len(last_line) > 60:
                    last_line = last_line[:60] + '...'
                print(f'  Output: {last_line}')

        print()

        results.append((description, status, cycles))

    for rom_file in sound_roms:
        print(f'Testing: Sound {rom_file[:-3]}')
        status, output, cycles = run_test_rom(os.path.join(sound_dir, rom_file), 100_000_000)
        print(f'  Result: [{status}]')
        print(f'  Cycles: {cycles:,}')
        if output.strip():
            print(f'  Output: {output.strip().splitlines()[-1][:60]}')
        print()
        results.append((f'Sound {rom_file}', status, cycles))

    # Summary
    print('=' * 80)
    print('SUMMARY')
    print('=' * 80)

    passed = sum(1 for _, status, _ in results if status == 'PASS')
    failed = sum(1 for _, status, _ in results if status == 'FAIL')
    timeout = sum(1 for _, status, _ in results if status == 'TIMEOUT')
    other = sum(1 for _, status, _ in results if status not in ['PASS', 'FAIL', 'TIMEOUT'])
    total = len(results)

    print(f'Total tests: {total}')
    print(f'  Passed:  {passed}')
    print(f'  Failed:  {failed}')
    print(f'  Timeout: {timeout}')
    print(f'  Other:   {other}')
    print()

    if passed == total:
        print('All tests PASSED!')
        return 0
    else:
        print(f'{total - passed} test(s) did not pass.')
        return 1

if __name__ == '__main__':
    sys.exit(main())
