"""Timer: DIV and TIMA rates, TIMA overflow and reload (Pan Docs "Timer and
Divider Registers"; the exact cycle edges are checked by mooneye's timer tests)."""
import pytest

from src.cpu import CPU


def _cpu():
    """A CPU running NOPs (one M-cycle each) with the divider just reset."""
    cpu = CPU()
    cpu.memory.load_rom(bytes(0x8000))
    cpu.simulate_boot()
    cpu.memory.write_byte(0xFFFF, 0x00)         # no interrupts dispatched
    cpu.memory.write_byte(0xFF0F, 0x00)
    cpu.memory.write_byte(0xFF04, 0x00)         # DIV write: system counter to 0
    return cpu


def _steps(cpu, n):
    for _ in range(n):
        cpu.step()


def test_div_counts_every_256_cycles():
    cpu = _cpu()
    mem = cpu.memory
    _steps(cpu, 63)
    assert mem.read_byte(0xFF04) == 0
    _steps(cpu, 1)
    assert mem.read_byte(0xFF04) == 1
    _steps(cpu, 64 * 9)
    assert mem.read_byte(0xFF04) == 10


def test_div_write_resets_it():
    cpu = _cpu()
    _steps(cpu, 64 * 5 + 10)
    cpu.memory.write_byte(0xFF04, 0x77)
    assert cpu.memory.read_byte(0xFF04) == 0


@pytest.mark.parametrize("tac, cycles", [(0, 1024), (1, 16), (2, 64), (3, 256)])
def test_tima_counts_at_the_selected_rate(tac, cycles):
    cpu = _cpu()
    mem = cpu.memory
    mem.write_byte(0xFF05, 0x00)
    mem.write_byte(0xFF07, 0x04 | tac)
    _steps(cpu, cycles // 4 * 3)
    assert mem.read_byte(0xFF05) == 3
    _steps(cpu, cycles // 4)
    assert mem.read_byte(0xFF05) == 4


def test_tima_stops_when_disabled():
    cpu = _cpu()
    mem = cpu.memory
    mem.write_byte(0xFF05, 0x10)
    mem.write_byte(0xFF07, 0x01)                # rate 16 cycles, not enabled
    _steps(cpu, 100)
    assert mem.read_byte(0xFF05) == 0x10


def test_overflow_reads_0_for_one_cycle_then_reloads_tma_and_requests():
    cpu = _cpu()
    mem = cpu.memory
    mem.write_byte(0xFF06, 0xF0)                # TMA
    mem.write_byte(0xFF05, 0xFF)
    mem.write_byte(0xFF07, 0x05)                # enabled, every 16 cycles
    _steps(cpu, 4)
    assert mem.read_byte(0xFF05) == 0x00        # overflowed: 0 for one M-cycle
    assert not mem.read_byte(0xFF0F) & 0x04
    _steps(cpu, 1)
    assert mem.read_byte(0xFF05) == 0xF0        # then TMA
    assert mem.read_byte(0xFF0F) & 0x04         # and the timer interrupt
