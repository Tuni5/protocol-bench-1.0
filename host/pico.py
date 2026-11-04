"""Serial link to the Pico instrument.

Speaks the line protocol documented in firmware/pico/main.py. Every exchange
is recorded in a transcript so the GUI can show what went over the wire.
"""

import threading
from dataclasses import dataclass, field

import serial

DEFAULT_TIMEOUT_S = 5.0


class PicoError(Exception):
    """The Pico answered with ERR, did not answer, or is not connected."""


@dataclass(frozen=True)
class Identity:
    name: str
    board: str
    version: str
    f_sys_hz: int
    max_samples: int


@dataclass(frozen=True)
class Capture:
    """RX pin recording: start level plus the sample indices of all edges.

    Sample i was taken i * divider / f_sys_hz seconds after the waveform
    started.
    """

    divider: int
    sample_count: int
    start_level: int
    edges: list[int]
    f_sys_hz: int

    @property
    def sample_period_s(self) -> float:
        return self.divider / self.f_sys_hz

    @property
    def edge_times_s(self) -> list[float]:
        return [index * self.sample_period_s for index in self.edges]

    @property
    def duration_s(self) -> float:
        return self.sample_count * self.sample_period_s


@dataclass
class Transcript:
    """Lines sent to (`->`) and received from (`<-`) the Pico."""

    lines: list[tuple[str, str]] = field(default_factory=list)

    def sent(self, text: str) -> None:
        self.lines.append(("->", text))

    def received(self, text: str) -> None:
        self.lines.append(("<-", text))


class PicoLink:
    def __init__(self, timeout_s: float = DEFAULT_TIMEOUT_S):
        self._timeout_s = timeout_s
        self._port: serial.Serial | None = None
        self._lock = threading.Lock()
        self.identity: Identity | None = None

    @property
    def connected(self) -> bool:
        return self._port is not None

    def open(self, port_name: str, transcript: Transcript) -> Identity:
        self.close()
        try:
            port = serial.Serial(port_name, timeout=self._timeout_s)
        except serial.SerialException as error:
            raise PicoError(f"cannot open {port_name}: {error}") from error
        port.reset_input_buffer()
        self._port = port
        try:
            reply = self._exchange("IDN", "IDN ", transcript)[-1]
            self.identity = _parse_identity(reply)
        except PicoError:
            self.close()
            raise
        return self.identity

    def close(self) -> None:
        """Say BYE (turns the status LED off), then release the port."""
        if self._port is not None and self.identity is not None:
            try:
                self._exchange("BYE", "OK BYE", Transcript())
            except PicoError:
                pass  # older firmware or Pico already gone: closing anyway
        with self._lock:
            if self._port is not None:
                self._port.close()
            self._port = None
            self.identity = None

    def load(self, words: list[int], transcript: Transcript) -> int:
        """Send a waveform. Returns its length in cycles as counted by the Pico."""
        line = "WAVE " + " ".join(f"{word:08X}" for word in words)
        reply = self._exchange(line, "OK WAVE", transcript)[-1]
        return int(reply.split()[3])

    def run(self, divider: int, transcript: Transcript) -> Capture:
        """Play the loaded waveform and return the RX recording."""
        replies = self._exchange(f"RUN {divider}", "OK RUN", transcript)
        rx_line = next((r for r in replies if r.startswith("RX ")), None)
        if rx_line is None:
            raise PicoError("RUN answered without RX line")
        return _parse_capture(rx_line, self.identity.f_sys_hz)

    def _exchange(self, line: str, final_prefix: str, transcript: Transcript) -> list[str]:
        """Send one command, collect replies up to the one starting with `final_prefix`."""
        with self._lock:
            if self._port is None:
                raise PicoError("Pico is not connected")
            transcript.sent(line)
            self._port.write((line + "\n").encode("ascii"))
            replies = []
            while True:
                raw = self._port.readline()
                if not raw:
                    raise PicoError(f"no answer to {line.split()[0]} within {self._timeout_s} s")
                reply = raw.decode("ascii", errors="replace").strip()
                transcript.received(reply)
                if reply.startswith("ERR"):
                    raise PicoError(reply)
                replies.append(reply)
                if reply.startswith(final_prefix):
                    return replies


def _parse_identity(line: str) -> Identity:
    # IDN protocol-bench,RP2040,1.0,f_sys=125000000,max_samples=768000
    fields = line.removeprefix("IDN ").split(",")
    values = dict(f.split("=", 1) for f in fields if "=" in f)
    try:
        return Identity(
            name=fields[0],
            board=fields[1],
            version=fields[2],
            f_sys_hz=int(values["f_sys"]),
            max_samples=int(values["max_samples"]),
        )
    except (IndexError, KeyError, ValueError) as error:
        raise PicoError(f"unexpected IDN answer: {line}") from error


def _parse_capture(line: str, f_sys_hz: int) -> Capture:
    # RX div=1 n=4096 lvl=1 e=136,1221,...
    values = dict(part.split("=", 1) for part in line.split()[1:])
    edges = values.get("e", "")
    try:
        return Capture(
            divider=int(values["div"]),
            sample_count=int(values["n"]),
            start_level=int(values["lvl"]),
            edges=[int(e) for e in edges.split(",")] if edges else [],
            f_sys_hz=f_sys_hz,
        )
    except (KeyError, ValueError) as error:
        raise PicoError(f"unexpected RX answer: {line[:80]}") from error
