"""Joypad: the P1 register (Pan Docs "Joypad Input") and its interrupt."""

from src.joypad import Joypad


def test_nothing_selected_reads_0xff():
    assert Joypad().read_p1() == 0xFF


def test_buttons_read_low_in_their_group():
    j = Joypad()
    j.write_p1(0xDF)                    # action buttons selected (bit 5 = 0)
    j.press_button('a')
    assert j.read_p1() & 0x0F == 0x0E   # A: bit 0
    j.release_button('a')
    j.press_button('start')
    assert j.read_p1() & 0x0F == 0x07   # Start: bit 3
    j.press_button('b')
    assert j.read_p1() & 0x0F == 0x05   # B: bit 1, together with Start


def test_directions_read_low_in_their_group():
    j = Joypad()
    j.write_p1(0xEF)                    # directions selected (bit 4 = 0)
    j.press_button('right')
    assert j.read_p1() & 0x0F == 0x0E   # Right: bit 0
    j.release_all()
    j.press_button('up')
    assert j.read_p1() & 0x0F == 0x0B   # Up: bit 2


def test_a_group_not_selected_does_not_show():
    j = Joypad()
    j.write_p1(0xEF)                    # directions only
    j.press_button('a')
    assert j.read_p1() & 0x0F == 0x0F


def test_release_all_lets_every_button_go():
    j = Joypad()
    j.write_p1(0xCF)                    # both groups
    for b in ('a', 'b', 'start', 'select', 'up', 'down', 'left', 'right'):
        j.press_button(b)
    assert j.read_p1() & 0x0F == 0x00
    j.release_all()
    assert j.read_p1() & 0x0F == 0x0F


def test_state_string_names_the_pressed_buttons():
    j = Joypad()
    j.press_button('a')
    j.press_button('up')
    state = j.get_state_string()
    assert 'A' in state and 'UP' in state


def test_interrupt_only_when_a_selected_line_falls():
    """The joypad interrupt is a 1 -> 0 edge of a selected P1 line: pressing a
    button of the other group, or one sharing a line already low, requests nothing."""
    requests = []
    j = Joypad()
    j.interrupt_callback = requests.append
    j.write_p1(0xEF)                    # directions selected
    j.press_button('a')                 # other group
    assert requests == []
    j.press_button('right')             # bit 0 falls
    assert requests == [4]
    j.press_button('b')                 # bit 1 of the other group; bit 0 already low
    assert requests == [4]
    j.press_button('left')              # bit 1 falls
    assert requests == [4, 4]
