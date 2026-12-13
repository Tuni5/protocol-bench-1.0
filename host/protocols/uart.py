"""UART waveforms.

Builds the TX line for a byte sequence as a list of `waveform.Bit`, and reads a
recorded line back the way a UART receiver does.

Faults (see `Faults`) can be combined freely: a deviating transmitter clock,
a different frame format on the transmitter, short stop bits, gaps between
frames, inverted polarity, a low line at power-up, a glitch and edge jitter.
The idle time before and after the frames keeps its nominal length, so all
variants start at the same time as the reference.
"""

import math
import random
from dataclasses import dataclass

from waveform import Bit, Trace

IDLE_BITS_BEFORE = 1.0   # idle line before the first start bit, in nominal bit times
IDLE_BITS_AFTER = 1.0    # idle line after the last stop bit, in nominal bit times

PARITIES = ("N", "E", "O")
STOP_BITS = (1.0, 1.5, 2.0)


@dataclass(frozen=True)
class FrameFormat:
    """Frame layout, e.g. 8N1 = 8 data bits, no parity, 1 stop bit."""

    data_bits: int = 8
    parity: str = "N"
    stop_bits: float = 1.0

    def __post_init__(self):
        if not 5 <= self.data_bits <= 9:
            raise ValueError("data bits must be 5..9")
        if self.parity not in PARITIES:
            raise ValueError("parity must be N, E or O")
        if self.stop_bits not in STOP_BITS:
            raise ValueError("stop bits must be 1, 1.5 or 2")


def parity_bit(value: int, fmt: FrameFormat) -> int:
    """Parity bit that makes the number of ones even (E) or odd (O)."""
    ones = bin(value).count("1")
    return ones % 2 if fmt.parity == "E" else 1 - ones % 2


def build_bits(payload: bytes, baud: int, fmt: FrameFormat,
               clock_deviation_pct: float = 0.0) -> list[Bit]:
    """TX line for `payload` with at most a clock deviation; see build_faulty_bits."""
    return build_faulty_bits(payload, baud, fmt, Faults(clock_deviation_pct=clock_deviation_pct))


MEASURE_TOLERANCE_BITS = 0.25   # how far an interval may be off a whole number of bits
MEASURE_MIN_EXPLAINED = 0.8     # share of the recorded time a bit time must explain
BIT_LABELS = ("S", "0", "1", "2", "3", "4", "5", "6", "7", "8", "P", "Stop")
MAX_JITTER_BITS = 0.3


@dataclass(frozen=True)
class Glitch:
    """The line is inverted for `width_bits`, around the middle of one bit.

    `frame` counts from 0, `bit` is a label from BIT_LABELS, `offset_bits`
    moves the pulse away from the middle of that bit. All lengths are in
    nominal bit times.
    """

    frame: int
    bit: str
    width_bits: float = 0.1
    offset_bits: float = 0.0


@dataclass(frozen=True)
class Faults:
    """Everything the transmitter can do wrong. The defaults are a clean line."""

    clock_deviation_pct: float = 0.0      # +5 = transmitter runs 5 % fast
    tx_format: FrameFormat | None = None  # transmitter frame format, None = as the receiver expects
    stop_length: float = 1.0              # fraction of the stop time actually sent
    gap_bits: float = 0.0                 # extra idle between frames, nominal bit times
    inverted: bool = False                # every level flipped, idle low
    powerup_low_bits: float = 0.0         # line low before the UART starts, nominal bit times
    glitch: Glitch | None = None
    jitter_bits: float = 0.0              # max random shift of every edge, nominal bit times
    jitter_seed: int = 0

    def __post_init__(self):
        if self.clock_deviation_pct <= -100:
            raise ValueError("clock deviation must be above -100 %")
        if not 0.0 <= self.stop_length <= 1.0:
            raise ValueError("stop length must be 0..1")
        if self.gap_bits < 0 or self.powerup_low_bits < 0:
            raise ValueError("gap and power-up time must not be negative")
        if not 0.0 <= self.jitter_bits <= MAX_JITTER_BITS:
            raise ValueError(f"jitter must be 0..{MAX_JITTER_BITS} bit")
        if self.glitch is not None:
            if self.glitch.bit not in BIT_LABELS:
                raise ValueError(f"glitch bit must be one of {', '.join(BIT_LABELS)}")
            if self.glitch.width_bits <= 0:
                raise ValueError("glitch width must be positive")

    def summary(self) -> str:
        """Short text for tables, without the clock deviation (shown on its own)."""
        parts = []
        if self.tx_format is not None:
            f = self.tx_format
            parts.append(f"TX {f.data_bits}{f.parity}{f.stop_bits:g}")
        if self.stop_length < 1.0:
            parts.append(f"stop {self.stop_length * 100:.0f} %")
        if self.gap_bits:
            parts.append(f"gap {self.gap_bits:g} bit")
        if self.inverted:
            parts.append("inverted")
        if self.powerup_low_bits:
            parts.append(f"power-up low {self.powerup_low_bits:g} bit")
        if self.glitch is not None:
            g = self.glitch
            parts.append(f"glitch {g.width_bits:g} @ {g.frame + 1}/{g.bit}")
        if self.jitter_bits:
            parts.append(f"jitter ±{self.jitter_bits * 100:g} % #{self.jitter_seed}")
        return " · ".join(parts)


def build_faulty_bits(payload: bytes, baud: int, fmt: FrameFormat, faults: Faults) -> list[Bit]:
    """TX line for `payload` with all `faults` applied. `fmt` is what the receiver expects."""
    if baud <= 0:
        raise ValueError("baud rate must be positive")
    tx = faults.tx_format or fmt
    nominal_bit_s = 1.0 / baud
    bit_s = nominal_bit_s / (1.0 + faults.clock_deviation_pct / 100.0)

    bits: list[Bit] = []
    time_s = 0.0

    def append(level: int, duration_s: float, label: str) -> None:
        nonlocal time_s
        if duration_s <= 0:
            return  # e.g. a stop bit shortened to nothing
        bits.append(Bit(level, time_s, time_s + duration_s, label))
        time_s += duration_s

    append(0, faults.powerup_low_bits * nominal_bit_s, "")
    append(1, IDLE_BITS_BEFORE * nominal_bit_s, "")
    for index, byte in enumerate(payload):
        value = byte & ((1 << tx.data_bits) - 1)
        append(0, bit_s, "S")
        for bit_index in range(tx.data_bits):
            append((value >> bit_index) & 1, bit_s, str(bit_index))
        if tx.parity != "N":
            append(parity_bit(value, tx), bit_s, "P")
        append(1, tx.stop_bits * faults.stop_length * bit_s, "Stop")
        if index < len(payload) - 1:
            append(1, faults.gap_bits * nominal_bit_s, "")
    append(1, IDLE_BITS_AFTER * nominal_bit_s, "")

    if faults.jitter_bits:
        bits = _jitter(bits, faults.jitter_bits * nominal_bit_s, faults.jitter_seed)
    if faults.glitch is not None:
        bits = _insert_glitch(bits, faults.glitch, nominal_bit_s)
    if faults.inverted:
        bits = [Bit(1 - b.level, b.start_s, b.end_s, b.label) for b in bits]
    return bits


def _jitter(bits: list[Bit], max_shift_s: float, seed: int) -> list[Bit]:
    """Move every boundary between two bits by a random amount, reproducibly."""
    rng = random.Random(seed)
    shifted = [b.start_s + rng.uniform(-max_shift_s, max_shift_s) for b in bits[1:]]
    starts = [bits[0].start_s] + shifted
    ends = shifted + [bits[-1].end_s]
    out = []
    for bit, start, end in zip(bits, starts, ends):
        if end > start:  # a bit shorter than the jitter disappears
            out.append(Bit(bit.level, start, end, bit.label))
    return out


def _insert_glitch(bits: list[Bit], glitch: Glitch, nominal_bit_s: float) -> list[Bit]:
    """Invert the line for the glitch window; bits it touches are split."""
    frames = split_frames(bits)
    if not 0 <= glitch.frame < len(frames):
        raise ValueError(f"glitch byte must be 1..{len(frames)}")
    target = next((b for b in frames[glitch.frame] if b.label == glitch.bit), None)
    if target is None:
        raise ValueError(f"byte {glitch.frame + 1} has no bit {glitch.bit}")
    middle_s = (target.start_s + target.end_s) / 2 + glitch.offset_bits * nominal_bit_s
    g0 = middle_s - glitch.width_bits * nominal_bit_s / 2
    g1 = middle_s + glitch.width_bits * nominal_bit_s / 2

    out = []
    for bit in bits:
        cuts = sorted({bit.start_s, bit.end_s, *(t for t in (g0, g1) if bit.start_s < t < bit.end_s)})
        for i, (a, b) in enumerate(zip(cuts, cuts[1:])):
            inside = g0 <= (a + b) / 2 < g1
            out.append(Bit(1 - bit.level if inside else bit.level, a, b, bit.label if i == 0 else ""))
    return out


OVERSAMPLING_FACTORS = (1, 8, 16)


@dataclass(frozen=True)
class Receiver:
    """How the simulated UART receiver reads the line.

    oversampling = 1   one reading exactly in the bit middle
    oversampling = 8   majority of three samples, 1/8 bit apart, centered on the bit middle
    oversampling = 16  majority of three samples, 1/16 bit apart, centered on the bit middle
                       (STM32 USART with ONEBIT = 0: samples 8, 9, 10 of 16)

    The bit middle is measured from the exact falling edge of the start bit.
    """

    oversampling: int = 16
    start_check: bool = False   # STM32 start-bit validation, 16x only (see _check_start)

    def __post_init__(self):
        if self.oversampling not in OVERSAMPLING_FACTORS:
            raise ValueError("oversampling must be 1, 8 or 16")
        if self.start_check and self.oversampling != 16:
            raise ValueError("the start-bit check is defined for 16x oversampling")


# STM32 reference manual, 16x oversampling: the start bit is confirmed on samples
# 3, 5, 7 and 8, 9, 10 (numbered from 1 at the detected edge). Each group needs at
# least two zeros; anything less than all zeros sets the noise flag.
START_CHECK_SAMPLES = (3, 5, 7, 8, 9, 10)


def _check_start(trace: Trace, start_s: float, nominal_bit_s: float) -> tuple[bool, tuple, tuple]:
    step_s = nominal_bit_s / 16
    times = tuple(start_s + (n - 1) * step_s for n in START_CHECK_SAMPLES)
    levels = tuple(trace.level_at(t) for t in times)
    zeros_early = 3 - sum(levels[:3])
    zeros_middle = 3 - sum(levels[3:])
    return zeros_early >= 2 and zeros_middle >= 2, times, levels


@dataclass(frozen=True)
class BitSample:
    """One bit as the receiver decided it, next to the bit the reference sends there."""

    time_s: float                    # decision point: the middle sample
    sample_times_s: tuple[float, ...]
    sample_levels: tuple[int, ...]
    level: int                       # decision: majority of sample_levels
    expected: int
    label: str
    frame: int

    @property
    def correct(self) -> bool:
        return self.level == self.expected

    @property
    def noisy(self) -> bool:
        """The samples disagreed, as flagged by the noise bit of real UARTs."""
        return len(set(self.sample_levels)) > 1


def split_frames(bits: list[Bit]) -> list[list[Bit]]:
    """Group the bits of a waveform into frames, from start bit to stop bit."""
    frames: list[list[Bit]] = []
    for bit in bits:
        if bit.label == "S":
            frames.append([])
        if frames and bit.label:
            frames[-1].append(bit)
    return frames


def _read_bit(trace: Trace, start_s: float, position: int, nominal_bit_s: float,
              receiver: Receiver) -> tuple[float, tuple[float, ...], tuple[int, ...], int]:
    """Sample bit `position` of a frame whose start edge is at `start_s`.

    Returns decision time, sample times, sample levels and the decided level.
    The middle sample sits exactly in the bit middle, the outer two one
    sample step before and after it.
    """
    middle_s = start_s + (position + 0.5) * nominal_bit_s
    if receiver.oversampling == 1:
        times = (middle_s,)
    else:
        step_s = nominal_bit_s / receiver.oversampling
        times = (middle_s - step_s, middle_s, middle_s + step_s)
    levels = tuple(trace.level_at(t) for t in times)
    decided = 1 if sum(levels) * 2 > len(levels) else 0
    return middle_s, times, levels, decided


def sample_like_receiver(trace: Trace, reference: list[Bit], baud: int,
                         receiver: Receiver = Receiver()) -> list[BitSample]:
    """Read `trace` the way a UART receiver at the nominal baud rate does.

    For every frame the receiver waits for a falling edge and checks the start
    bit in its middle: if that reads high, the edge was a glitch and it keeps
    waiting. Otherwise it decides every bit at its middle, by majority of
    three samples when oversampling. After deciding the stop bit it waits for
    the next falling edge; a line that is still low after a framing error is
    not taken as a new start bit.

    Each decision is paired with the bit the reference frame has at that
    position, so a wrong decision shows exactly where the receiver failed.
    """
    nominal_bit_s = 1.0 / baud
    readings: list[BitSample] = []
    search_from_s = 0.0
    frames = split_frames(reference)
    frame_index = 0

    while frame_index < len(frames):
        start_s = trace.next_falling_edge(search_from_s)
        if start_s is None:
            break  # no further start bit in the recording

        if receiver.start_check:
            accepted, check_times, check_levels = _check_start(trace, start_s, nominal_bit_s)
        else:
            _, _, _, start_level = _read_bit(trace, start_s, 0, nominal_bit_s, receiver)
            accepted = start_level == 0
        if not accepted:
            search_from_s = start_s   # false start: keep waiting for the next edge
            continue

        for position, reference_bit in enumerate(frames[frame_index]):
            time_s, times, levels, level = _read_bit(trace, start_s, position, nominal_bit_s, receiver)
            if position == 0 and receiver.start_check:
                times, levels, level = check_times, check_levels, 0   # show the six check samples
            readings.append(BitSample(time_s, times, levels, level,
                                      reference_bit.level, reference_bit.label, frame_index))
        search_from_s = readings[-1].time_s   # stop bit decided, look for the next start
        frame_index += 1
    return readings


@dataclass(frozen=True)
class ReceivedFrame:
    """A frame as the receiver assembled it from its decisions."""

    expected: int           # data bits the reference sends in this frame
    value: int              # data bits the receiver decided
    parity_error: bool      # parity bit read does not match the data read
    framing_error: bool     # stop bit read as 0
    noise: bool             # samples of at least one bit disagreed
    start_s: float          # falling edge of the start bit
    end_s: float            # middle of the stop bit, where the receiver decides it and the frame ends

    @property
    def correct(self) -> bool:
        """Value and frame are right. Noise alone is a warning, not an error."""
        return self.value == self.expected and not self.parity_error and not self.framing_error


def assemble_frames(readings: list[BitSample], fmt: FrameFormat, baud: int) -> list[ReceivedFrame]:
    """Turn bit decisions into frames: data value, parity check, stop bit check.

    Each frame also gets its extent as the receiver sees it: from the falling
    edge of the start bit to the decision on the stop bit. Right after that
    decision the receiver looks for the next start bit, so frames never overlap.
    """
    nominal_bit_s = 1.0 / baud
    by_frame: dict[int, list[BitSample]] = {}
    for reading in readings:
        by_frame.setdefault(reading.frame, []).append(reading)

    frames = []
    for frame_readings in by_frame.values():
        value = expected = 0
        parity_read = stop_read = None
        for reading in frame_readings:
            if reading.label.isdigit():
                value |= reading.level << int(reading.label)
                expected |= reading.expected << int(reading.label)
            elif reading.label == "P":
                parity_read = reading.level
            elif reading.label == "Stop":
                stop_read = reading.level
        parity_error = parity_read is not None and parity_read != parity_bit(value, fmt)
        noise = any(reading.noisy for reading in frame_readings)
        start_s = frame_readings[0].time_s - 0.5 * nominal_bit_s   # start bit is read in its middle
        end_s = frame_readings[-1].time_s                           # stop bit decision
        frames.append(ReceivedFrame(expected, value, parity_error, stop_read == 0, noise,
                                    start_s, end_s))
    return frames



def measure_baud(trace: Trace, nominal_baud: int | None = None) -> float | None:
    """Baud rate of the transmitter, estimated from the recorded edges alone.

    Every interval between two neighbouring edges of a clean UART line spans a
    whole number of bit times. A candidate bit time "explains" an interval if
    the interval is close to a whole multiple of it. The estimate is the
    LONGEST candidate that explains most of the recorded time
    (MEASURE_MIN_EXPLAINED); half of the true bit time explains just as much,
    twice the true bit time leaves every odd multiple out. Glitches, split
    bits and odd stop lengths produce intervals that fit no candidate and are
    left out. The winner is refined a few times as total time / total bits of
    the intervals it explains. With fewer than three intervals the multiples
    cannot be told apart, so the candidate closest to nominal wins.

    `nominal_baud`, if given, limits the search to 0.3 to 3 times the nominal
    bit time. Returns None without an estimate.
    """
    intervals = [later - earlier for earlier, later in zip(trace.edge_times_s, trace.edge_times_s[1:])]
    if not intervals:
        return None
    total = sum(intervals)
    if nominal_baud:
        low, high = 0.3 / nominal_baud, 3.0 / nominal_baud
    else:
        low, high = 0.0, float("inf")

    def fits(bit_s: float) -> list[tuple[float, int]]:
        """Intervals explained by `bit_s`, each with its number of bits."""
        out = []
        for interval in intervals:
            bits = round(interval / bit_s)
            if bits >= 1 and abs(interval / bit_s - bits) < MEASURE_TOLERANCE_BITS:
                out.append((interval, bits))
        return out

    candidates = sorted((c for c in {i / k for i in intervals for k in range(1, 13)} if low <= c <= high),
                        reverse=True)
    good = [c for c in candidates if sum(i for i, _ in fits(c)) >= MEASURE_MIN_EXPLAINED * total]
    if not good:
        return None
    if len(intervals) < 3 and nominal_baud:
        # too few intervals to tell multiples apart: take the one closest to nominal
        bit_s = min(good, key=lambda c: abs(math.log(c * nominal_baud)))
    else:
        bit_s = good[0]
    # refine: re-assign the bit counts with the better estimate, a few times
    for _ in range(3):
        explained = fits(bit_s)
        if not explained:
            return None
        bit_s = sum(i for i, _ in explained) / sum(n for _, n in explained)
    return 1.0 / bit_s
