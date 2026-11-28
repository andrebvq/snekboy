"""Debugger: code, CPU and I/O view in a separate window (Dear PyGui).

The recorder, disassembler and stepping helpers need no GUI. The window is
imported only when opened, so the emulator runs without Dear PyGui installed.
"""
from src.debugger.recorder import BreakpointHit, Recorder, step_instruction, cycles_to_next_line  # noqa: F401


def gui_available() -> bool:
    try:
        import dearpygui.dearpygui  # noqa: F401
        return True
    except ImportError:
        return False
