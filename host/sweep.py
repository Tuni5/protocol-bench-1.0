"""Sweep: run the same payload over a range of transmitter clock deviations.

Every step builds the faulty waveform once, loads it into the Pico and runs
it `repeats` times. Every capture is read by all receiver models at once, so a
single sweep shows how 1x, 8x, 16x and 16x with STM32 start-bit check differ
on exactly the same recorded signal.

The job runs in a background thread; the server asks it for progress.
"""

import math
import threading
import time
from dataclasses import dataclass, field

import waveform
from pico import PicoError, PicoLink, Transcript
from protocols import uart

RECEIVERS = {
    "1x": uart.Receiver(1),
    "8x": uart.Receiver(8),
    "16x": uart.Receiver(16),
    "16x+S": uart.Receiver(16, start_check=True),
}
MAX_STEPS = 5000
MAX_RUNS = 20000


def deviations(start_pct: float, stop_pct: float, step_pct: float) -> list[float]:
    """Inclusive list of deviations, rounded so 0.1 + 0.2 does not become 0.30000000000000004."""
    count = math.floor((stop_pct - start_pct) / step_pct + 1e-9) + 1
    decimals = max(0, -math.floor(math.log10(step_pct)) + 2)
    return [round(start_pct + i * step_pct, decimals) for i in range(count)]


@dataclass
class ReceiverTally:
    """What one receiver read over all repeats of one step."""

    bytes_correct: int = 0       # summed over the repeats
    bytes_quiet: int = 0         # correct and without noise flag
    framing_errors: int = 0
    parity_errors: int = 0
    clean_runs: int = 0          # runs in which every byte was correct
    noisy_runs: int = 0          # runs with at least one noise flag

    def add(self, frames: list[uart.ReceivedFrame], byte_count: int) -> None:
        correct = sum(f.correct for f in frames)
        self.bytes_correct += correct
        self.bytes_quiet += sum(f.correct and not f.noise for f in frames)
        self.framing_errors += sum(f.framing_error for f in frames)
        self.parity_errors += sum(f.parity_error for f in frames)
        self.clean_runs += correct == byte_count and len(frames) == byte_count
        self.noisy_runs += any(f.noise for f in frames)


@dataclass
class Step:
    deviation_pct: float
    runs: int = 0
    measured_pct: list[float] = field(default_factory=list)
    receivers: dict[str, ReceiverTally] = field(default_factory=lambda: {k: ReceiverTally() for k in RECEIVERS})

    def to_json(self, byte_count: int) -> dict:
        measured = [m for m in self.measured_pct if m is not None]
        return {
            "deviation_pct": self.deviation_pct,
            "runs": self.runs,
            "measured_pct": sum(measured) / len(measured) if measured else None,
            "receivers": {
                name: {
                    "correct": t.bytes_correct / (self.runs * byte_count) if self.runs else 0,
                    "quiet": t.bytes_quiet / (self.runs * byte_count) if self.runs else 0,
                    "clean_runs": t.clean_runs,
                    "noisy_runs": t.noisy_runs,
                    "framing_errors": t.framing_errors,
                    "parity_errors": t.parity_errors,
                }
                for name, t in self.receivers.items()
            },
        }


class SweepJob:
    """One sweep. `settings` is the server's UartSettings; its clock deviation is overridden."""

    def __init__(self, link: PicoLink, settings, build, start_pct: float, stop_pct: float,
                 step_pct: float, repeats: int):
        self.link = link
        self.settings = settings
        self.build = build                    # settings -> (reference bits, sent bits)
        self.deviations = deviations(start_pct, stop_pct, step_pct)
        self.repeats = repeats
        self.byte_count = len(settings.payload)
        self.steps: list[Step] = []
        self.runs: list[dict] = []            # one record per capture, for the JSONL export
        self.state = "running"                # running, done, stopped, error
        self.error: str | None = None
        self.started = time.monotonic()
        self.finished: float | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def total_runs(self) -> int:
        return len(self.deviations) * self.repeats

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        try:
            for deviation in self.deviations:
                if self._stop.is_set():
                    self.state = "stopped"
                    break
                self._run_step(deviation)
            else:
                self.state = "done"
        except (PicoError, ValueError) as error:
            self.state, self.error = "error", str(error)
        except Exception as error:  # report anything else instead of dying silently
            self.state, self.error = "error", f"{type(error).__name__}: {error}"
        finally:
            self.finished = time.monotonic()

    def _run_step(self, deviation: float) -> None:
        settings = self.settings.model_copy(update={"clock_deviation_pct": deviation})
        reference, sent = self.build(settings)
        f_sys = self.link.identity.f_sys_hz
        words = waveform.encode(waveform.quantize(sent, f_sys))
        self.link.load(words, Transcript())

        step = Step(deviation)
        fmt = settings.frame_format
        for repeat in range(self.repeats):
            if self._stop.is_set():
                break
            capture = self.link.run(settings.divider, Transcript())
            trace = waveform.Trace(capture.start_level, capture.edge_times_s)
            measured = uart.measure_baud(trace, settings.baud)
            measured_pct = (measured / settings.baud - 1) * 100 if measured else None
            record = {"deviation_pct": deviation, "repeat": repeat, "measured_pct": measured_pct,
                      "edges": len(capture.edges), "receivers": {}}
            for name, receiver in RECEIVERS.items():
                frames = uart.assemble_frames(
                    uart.sample_like_receiver(trace, reference, settings.baud, receiver), fmt, settings.baud)
                step.receivers[name].add(frames, self.byte_count)
                record["receivers"][name] = {
                    "values": [f.value for f in frames],
                    "framing": [f.framing_error for f in frames],
                    "parity": [f.parity_error for f in frames],
                    "noise": [f.noise for f in frames],
                }
            step.runs += 1
            step.measured_pct.append(measured_pct)
            with self._lock:
                self.runs.append(record)
        with self._lock:
            self.steps.append(step)

    # --- results ------------------------------------------------------------------

    def status(self, since: int = 0) -> dict:
        with self._lock:
            steps = [s.to_json(self.byte_count) for s in self.steps[since:]]
            done_runs = len(self.runs)
        elapsed = (self.finished or time.monotonic()) - self.started
        remaining = (self.total_runs - done_runs) * elapsed / done_runs if done_runs else None
        return {
            "state": self.state,
            "error": self.error,
            "done_runs": done_runs,
            "total_runs": self.total_runs,
            "elapsed_s": elapsed,
            "eta_s": remaining if self.state == "running" else 0,
            "byte_count": self.byte_count,
            "range_pct": [self.deviations[0], self.deviations[-1]],
            "since": since,
            "steps": steps,
            "limits": self.limits(),
        }

    def limits(self) -> dict:
        """Per receiver: the first deviation on each side of 0 where something changes."""
        with self._lock:
            steps = [s.to_json(self.byte_count) for s in self.steps]

        def first(side: int, key: str, name: str):
            ordered = sorted((s for s in steps if s["deviation_pct"] * side >= 0),
                             key=lambda s: abs(s["deviation_pct"]))
            for s in ordered:
                if s["receivers"][name][key] < 1:
                    return s["deviation_pct"]
            return None

        return {name: {"wrong_below": first(-1, "correct", name), "wrong_above": first(1, "correct", name),
                       "noise_below": first(-1, "quiet", name), "noise_above": first(1, "quiet", name)}
                for name in RECEIVERS}

    def jsonl(self) -> str:
        """One header line with the settings, then one line per capture."""
        import json
        identity = self.link.identity
        board = {"board": identity.board, "firmware": identity.version, "f_sys_hz": identity.f_sys_hz} if identity else None
        header = {"type": "sweep", "instrument": board, "settings": self.settings.model_dump(), "repeats": self.repeats,
                  "deviations": [self.deviations[0], self.deviations[-1]], "state": self.state}
        with self._lock:
            lines = [json.dumps(header)] + [json.dumps({"type": "run", **r}) for r in self.runs]
        return "\n".join(lines) + "\n"
