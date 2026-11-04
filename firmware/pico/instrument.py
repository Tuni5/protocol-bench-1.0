"""PIO waveform instrument.

Plays a waveform on the TX pin and records the RX pin at the same time.

The instrument knows nothing about protocols. A waveform is a list of
segments, each with a constant output level and a length in system clock
cycles. Building those segments (UART frames, faults, ...) is the host's job.

Two state machines of PIO0 run from the same system clock:

    state machine 0  player   reads segment words from DMA, drives TX
    state machine 1  sampler  reads RX once per divided clock, feeds DMA

Both are enabled with a single register write, so they start in the same
clock cycle and sample 0 is taken when the first segment begins.
"""

import gc
import time
from array import array

import machine
import rp2
from machine import Pin

# ---------------------------------------------------------------------------
# PIO0 and DMA constants. RP2040 and RP2350 share this part of the register
# map (RP2040 datasheet chapter 3.7, RP2350 datasheet chapter 11.7).
# ---------------------------------------------------------------------------

_PIO0_BASE = 0x50200000
_PIO0_CTRL = _PIO0_BASE + 0x000         # SM_ENABLE [3:0], CLKDIV_RESTART [11:8]
_PIO0_TXF0 = _PIO0_BASE + 0x010         # TX FIFO of state machine 0
_PIO0_RXF1 = _PIO0_BASE + 0x024         # RX FIFO of state machine 1
_PIO0_SM1_CLKDIV = _PIO0_BASE + 0x0E0   # divider of state machine 1: INT [31:16]

_DREQ_PIO0_TX0 = 0                      # DMA pacing: SM0 TX FIFO has space
_DREQ_PIO0_RX1 = 5                      # DMA pacing: SM1 RX FIFO has data

_PLAYER_SM = 0
_SAMPLER_SM = 1
_BOTH_SM = (1 << _PLAYER_SM) | (1 << _SAMPLER_SM)

_CTRL_ENABLE_SHIFT = 0
_CTRL_CLKDIV_RESTART_SHIFT = 8
_CLKDIV_INT_SHIFT = 16
MAX_DIVIDER = 65535

# ---------------------------------------------------------------------------
# Waveform word format
#
#   bit 31       output level
#   bits 30..0   segment length in clock cycles minus SEGMENT_OVERHEAD
# ---------------------------------------------------------------------------

LEVEL_BIT = 31
COUNT_MASK = (1 << LEVEL_BIT) - 1
SEGMENT_OVERHEAD = 3    # cycles of the two `out` instructions and the last `jmp`

_SAMPLES_PER_WORD = 32
_ALL_HIGH = 0xFFFFFFFF
_TAIL_WORDS = 2         # extra capture after the waveform ends
_TIMEOUT_MARGIN_MS = 200


class InstrumentError(Exception):
    """Error with a short machine-readable code for the command protocol."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class Capture:
    """Result of one run: the RX pin as start level plus edge positions.

    Edge positions are sample indices. Sample i was taken
    i * divider system clock cycles after the waveform started.
    """

    def __init__(self, divider, sample_count, start_level, edges):
        self.divider = divider
        self.sample_count = sample_count
        self.start_level = start_level
        self.edges = edges


def segment_cycles(word):
    """Length in clock cycles of the segment encoded in `word`."""
    return (word & COUNT_MASK) + SEGMENT_OVERHEAD


# ---------------------------------------------------------------------------
# PIO programs
# ---------------------------------------------------------------------------

@rp2.asm_pio(
    out_init=rp2.PIO.OUT_HIGH,          # TX is high until the first segment
    out_shiftdir=rp2.PIO.SHIFT_LEFT,    # bit 31 leaves the shift register first
    autopull=True,
    pull_thresh=32,
)
def _player_program():
    # One segment per word. When the FIFO runs dry the next `out` stalls,
    # so TX keeps the level of the last segment.
    wrap_target()
    out(pins, 1)                        # level -> TX                (1 cycle)
    out(x, 31)                          # count -> X                 (1 cycle)
    label("hold")
    jmp(x_dec, "hold")                  # runs count + 1 times       (count + 1 cycles)
    wrap()


@rp2.asm_pio(
    in_shiftdir=rp2.PIO.SHIFT_LEFT,     # the first sample ends up in bit 31
    autopush=True,
    push_thresh=32,
)
def _sampler_program():
    # One sample per divided clock cycle, pushed in words of 32 samples.
    wrap_target()
    in_(pins, 1)
    wrap()


# ---------------------------------------------------------------------------
# Instrument
# ---------------------------------------------------------------------------

class Instrument:
    """Waveform player on TX and sampler on RX, sharing the system clock."""

    def __init__(self, tx_pin, rx_pin, max_samples):
        f_sys = machine.freq()
        self._rx_pin = Pin(rx_pin, Pin.IN)
        self._player = rp2.StateMachine(
            _PLAYER_SM, _player_program, freq=f_sys, out_base=Pin(tx_pin))
        self._sampler = rp2.StateMachine(
            _SAMPLER_SM, _sampler_program, freq=f_sys, in_base=self._rx_pin)
        self._max_samples = max_samples
        self._waveform = array("I")
        self._waveform_cycles = 0

    def rx_level(self):
        """Current level of the RX pin (0 or 1), read directly from the GPIO."""
        return self._rx_pin.value()

    def load(self, words):
        """Store the waveform for the next run. Returns its length in cycles."""
        if not words:
            raise InstrumentError("WAVE", "waveform is empty")
        self._waveform = array("I", words)
        self._waveform_cycles = sum(segment_cycles(w) for w in words)
        return self._waveform_cycles

    def run(self, divider):
        """Play the loaded waveform and sample RX every `divider` cycles."""
        if not self._waveform:
            raise InstrumentError("WAVE", "no waveform loaded")
        if not 1 <= divider <= MAX_DIVIDER:
            raise InstrumentError("DIV", "divider must be 1..%d" % MAX_DIVIDER)

        word_count = self._capture_words(divider)
        self._reset_state_machines(divider)
        gc.collect()
        buffer = array("I", bytes(4 * word_count))
        self._play_and_record(buffer, divider)

        start_level, edges = _find_edges(buffer)
        return Capture(divider, word_count * _SAMPLES_PER_WORD, start_level, edges)

    def _capture_words(self, divider):
        """Number of 32-sample words needed to cover the waveform plus a tail."""
        samples = self._waveform_cycles // divider + 1
        words = (samples + _SAMPLES_PER_WORD - 1) // _SAMPLES_PER_WORD + _TAIL_WORDS
        if words * _SAMPLES_PER_WORD > self._max_samples:
            raise InstrumentError(
                "SIZE", "capture needs %d samples, limit is %d: increase divider"
                % (words * _SAMPLES_PER_WORD, self._max_samples))
        return words

    def _reset_state_machines(self, divider):
        """Stop both machines, clear leftovers, set the sampler divider."""
        self._player.active(0)
        self._sampler.active(0)
        while self._sampler.rx_fifo():
            self._sampler.get()
        self._player.restart()
        self._sampler.restart()
        # Integer divider only: a fractional divider would make the sample
        # spacing alternate between two cycle counts.
        machine.mem32[_PIO0_SM1_CLKDIV] = divider << _CLKDIV_INT_SHIFT

    def _play_and_record(self, buffer, divider):
        """Start both machines in the same cycle and wait for the capture."""
        to_player = rp2.DMA()
        from_sampler = rp2.DMA()
        try:
            from_sampler.config(
                read=_PIO0_RXF1, write=buffer, count=len(buffer), trigger=True,
                ctrl=from_sampler.pack_ctrl(
                    size=2, inc_read=False, inc_write=True, treq_sel=_DREQ_PIO0_RX1))
            to_player.config(
                read=self._waveform, write=_PIO0_TXF0, count=len(self._waveform),
                trigger=True,
                ctrl=to_player.pack_ctrl(
                    size=2, inc_read=True, inc_write=False, treq_sel=_DREQ_PIO0_TX0))

            ctrl = machine.mem32[_PIO0_CTRL] & ~(0xF << _CTRL_ENABLE_SHIFT)
            machine.mem32[_PIO0_CTRL] = (
                ctrl
                | (_BOTH_SM << _CTRL_ENABLE_SHIFT)
                | (_BOTH_SM << _CTRL_CLKDIV_RESTART_SHIFT))

            capture_ms = len(buffer) * _SAMPLES_PER_WORD * divider * 1000 // machine.freq()
            deadline = time.ticks_add(time.ticks_ms(), capture_ms + _TIMEOUT_MARGIN_MS)
            while from_sampler.active():
                if time.ticks_diff(deadline, time.ticks_ms()) < 0:
                    raise InstrumentError("TIMEOUT", "capture did not finish")
        finally:
            self._player.active(0)
            self._sampler.active(0)
            to_player.close()
            from_sampler.close()


def _find_edges(buffer):
    """Return the level of sample 0 and the indices of all level changes."""
    start_level = (buffer[0] >> LEVEL_BIT) & 1
    level = start_level
    edges = []
    for word_index, word in enumerate(buffer):
        # Fast path: 32 samples at the current level contain no edge.
        if word == (_ALL_HIGH if level else 0):
            continue
        first_sample = word_index * _SAMPLES_PER_WORD
        for bit in range(_SAMPLES_PER_WORD):
            sample = (word >> (31 - bit)) & 1
            if sample != level:
                edges.append(first_sample + bit)
                level = sample
    return start_level, edges
