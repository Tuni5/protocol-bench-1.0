"""Protocol-independent waveforms for the PIO instrument.

A protocol module describes the TX line as a list of `Bit`s with ideal start
and end times in seconds. This module turns that list into the word format
the firmware plays (see firmware/pico/instrument.py):

    bit 31       output level
    bits 30..0   segment length in clock cycles minus SEGMENT_OVERHEAD_CYCLES
"""

import math
from bisect import bisect_right
from dataclasses import dataclass

LEVEL_BIT = 31
COUNT_MASK = (1 << LEVEL_BIT) - 1
SEGMENT_OVERHEAD_CYCLES = 3
MAX_SEGMENT_CYCLES = COUNT_MASK + SEGMENT_OVERHEAD_CYCLES


class WaveformError(ValueError):
    """The waveform cannot be played by the instrument."""


@dataclass(frozen=True)
class Bit:
    """One protocol element at constant level, e.g. a UART start bit.

    Times are in seconds from the start of the waveform. `label` is what the
    GUI prints under the element; an empty label means "nothing to show".
    """

    level: int
    start_s: float
    end_s: float
    label: str = ""


@dataclass(frozen=True)
class Segment:
    """A stretch of constant level, measured in whole system clock cycles."""

    level: int
    cycles: int


def quantize(bits: list[Bit], f_sys_hz: int) -> list[Segment]:
    """Merge neighbours of equal level and round every edge to a clock cycle.

    Edges are rounded on the absolute time axis rather than per segment, so
    rounding errors never add up over a long waveform: no edge is more than
    half a clock cycle away from its ideal position.
    """
    if not bits:
        raise WaveformError("waveform is empty")

    segments = []
    start_cycle = 0
    for index, bit in enumerate(bits):
        is_last = index == len(bits) - 1
        if not is_last and bits[index + 1].level == bit.level:
            continue  # the segment continues into the next bit
        end_cycle = math.floor(bit.end_s * f_sys_hz + 0.5)
        segments.append(Segment(bit.level, end_cycle - start_cycle))
        start_cycle = end_cycle

    for segment in segments:
        if not SEGMENT_OVERHEAD_CYCLES <= segment.cycles <= MAX_SEGMENT_CYCLES:
            raise WaveformError(
                f"segment of {segment.cycles} cycles cannot be played "
                f"(allowed {SEGMENT_OVERHEAD_CYCLES}..{MAX_SEGMENT_CYCLES})")
    return segments


def encode(segments: list[Segment]) -> list[int]:
    """Encode segments into the 32-bit words of the firmware."""
    return [(s.level << LEVEL_BIT) | (s.cycles - SEGMENT_OVERHEAD_CYCLES) for s in segments]


def total_cycles(segments: list[Segment]) -> int:
    return sum(s.cycles for s in segments)


class Trace:
    """A recorded digital signal: its level at time 0 plus the times of all edges."""

    def __init__(self, start_level: int, edge_times_s: list[float]):
        self.start_level = start_level
        self.edge_times_s = edge_times_s

    def level_at(self, time_s: float) -> int:
        """Level at `time_s`. An edge exactly at `time_s` already counts."""
        edges_passed = bisect_right(self.edge_times_s, time_s)
        return self.start_level ^ (edges_passed & 1)

    def next_falling_edge(self, time_s: float) -> float | None:
        """Time of the first high-to-low edge after `time_s`, or None.

        A line that is already low at `time_s` does not count: only an actual
        change from high to low does.
        """
        for edge_time in self.edge_times_s[bisect_right(self.edge_times_s, time_s):]:
            if self.level_at(edge_time) == 0:
                return edge_time
        return None
