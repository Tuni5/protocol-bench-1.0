"""UART waveforms.

Builds the TX line for a byte sequence as a list of `waveform.Bit`.

The only fault supported so far is a deviating transmitter clock. Every bit
of a frame is stretched or compressed by the same factor, as with a wrong
baud rate divider or an inaccurate oscillator. The idle time before and after
the frames keeps its nominal length, so all variants start at the same time.
"""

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
    """TX line for `payload`, sent back to back.

    `clock_deviation_pct` is the error of the transmitter clock: +5 means the
    transmitter runs 5 % fast, so each of its bits is 1/1.05 of a nominal bit.
    Data bits beyond `fmt.data_bits` are not sent; 9-bit frames send a 0 as
    the ninth bit.
    """
    if baud <= 0:
        raise ValueError("baud rate must be positive")
    if clock_deviation_pct <= -100:
        raise ValueError("clock deviation must be above -100 %")

    nominal_bit_s = 1.0 / baud
    bit_s = nominal_bit_s / (1.0 + clock_deviation_pct / 100.0)

    bits: list[Bit] = []
    time_s = 0.0

    def append(level: int, duration_s: float, label: str) -> None:
        nonlocal time_s
        bits.append(Bit(level, time_s, time_s + duration_s, label))
        time_s += duration_s

    append(1, IDLE_BITS_BEFORE * nominal_bit_s, "")
    for byte in payload:
        value = byte & ((1 << fmt.data_bits) - 1)
        append(0, bit_s, "S")
        for index in range(fmt.data_bits):
            append((value >> index) & 1, bit_s, str(index))
        if fmt.parity != "N":
            append(parity_bit(value, fmt), bit_s, "P")
        append(1, fmt.stop_bits * bit_s, "Stop")
    append(1, IDLE_BITS_AFTER * nominal_bit_s, "")
    return bits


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

    def __post_init__(self):
        if self.oversampling not in OVERSAMPLING_FACTORS:
            raise ValueError("oversampling must be 1, 8 or 16")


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

        _, _, _, start_level = _read_bit(trace, start_s, 0, nominal_bit_s, receiver)
        if start_level == 1:
            search_from_s = start_s   # false start: keep waiting for the next edge
            continue

        for position, reference_bit in enumerate(frames[frame_index]):
            time_s, times, levels, level = _read_bit(trace, start_s, position, nominal_bit_s, receiver)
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



def measure_baud(trace: Trace) -> float | None:
    """Baud rate of the transmitter, estimated from the recorded edges alone.

    Every interval between two neighbouring edges spans a whole number of bit
    times (or half bit times, with 1.5 stop bits). The shortest interval is a
    first guess for one bit time. Each interval is then assigned its number of
    half bits, and the bit time is refined as total time / total bits.

    Works without knowing what was sent, but needs at least one level that
    lasts a single bit, which almost every payload has (a start bit followed
    by a 1, a stop bit followed by the next start bit, ...). Returns None if
    there are fewer than two edges.
    """
    edges = trace.edge_times_s
    intervals = [later - earlier for earlier, later in zip(edges, edges[1:])]
    if not intervals:
        return None
    bit_s = min(intervals)
    for _ in range(3):
        half_bits = [max(1, round(2 * interval / bit_s)) for interval in intervals]
        bit_s = 2 * sum(intervals) / sum(half_bits)
    return 1.0 / bit_s
