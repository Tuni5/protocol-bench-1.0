"""HTTP API between the browser GUI and the Pico instrument.

All waveform computation happens here; the GUI only draws what it receives.

    python host/server.py   ->   http://localhost:8000
"""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from serial.tools import list_ports

import waveform
from pico import PicoError, PicoLink, Transcript
from protocols import uart

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
MAX_PAYLOAD_BYTES = 64

link = PicoLink()


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    link.close()   # server stops (Ctrl+C): the status LED goes off


app = FastAPI(title="protocol-bench", lifespan=lifespan)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ConnectRequest(BaseModel):
    port: str


class UartSettings(BaseModel):
    baud: int = Field(115200, ge=1200, le=4_000_000)
    data_bits: int = Field(8, ge=5, le=9)
    parity: Literal["N", "E", "O"] = "N"
    stop_bits: Literal[1.0, 1.5, 2.0] = 1.0
    payload_hex: str = "4F4B"
    clock_deviation_pct: float = Field(0.0, ge=-50.0, le=100.0)
    divider: int = Field(1, ge=1, le=65535)
    oversampling: Literal[1, 8, 16] = 16

    @field_validator("payload_hex")
    @classmethod
    def check_payload(cls, value: str) -> str:
        try:
            payload = bytes.fromhex(value)
        except ValueError as error:
            raise ValueError("payload must be hex bytes") from error
        if not 1 <= len(payload) <= MAX_PAYLOAD_BYTES:
            raise ValueError(f"payload must be 1..{MAX_PAYLOAD_BYTES} bytes")
        return value

    @property
    def payload(self) -> bytes:
        return bytes.fromhex(self.payload_hex)

    @property
    def frame_format(self) -> uart.FrameFormat:
        return uart.FrameFormat(self.data_bits, self.parity, self.stop_bits)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def build_reference_and_sent(s: UartSettings) -> tuple[list[waveform.Bit], list[waveform.Bit]]:
    reference = uart.build_bits(s.payload, s.baud, s.frame_format)
    sent = uart.build_bits(s.payload, s.baud, s.frame_format, s.clock_deviation_pct)
    return reference, sent


def frames_to_json(bits: list[waveform.Bit], values: list[int]) -> list[dict]:
    """One entry per frame of a built waveform: its extent and the value it carries."""
    return [{"start_s": frame[0].start_s, "end_s": frame[-1].end_s, "value": value}
            for frame, value in zip(uart.split_frames(bits), values)]


def bits_to_json(bits: list[waveform.Bit]) -> list[dict]:
    return [{"level": b.level, "start_s": b.start_s, "end_s": b.end_s, "label": b.label}
            for b in bits]


def capture_plan(s: UartSettings, sent: list[waveform.Bit]) -> dict | None:
    """What the chosen divider means on the connected board, or None if offline."""
    identity = link.identity
    if identity is None:
        return None
    sample_rate_hz = identity.f_sys_hz / s.divider
    samples_needed = int(sent[-1].end_s * sample_rate_hz) + 1
    return {
        "sample_rate_hz": sample_rate_hz,
        "sample_period_s": 1.0 / sample_rate_hz,
        "samples_per_bit": sample_rate_hz / s.baud,
        "samples_needed": samples_needed,
        "max_samples": identity.max_samples,
        "fits": samples_needed <= identity.max_samples,
    }


def transcript_to_json(transcript: Transcript) -> list[dict]:
    return [{"dir": direction, "text": text} for direction, text in transcript.lines]


def pico_error(error: PicoError, transcript: Transcript) -> HTTPException:
    return HTTPException(502, {"message": str(error),
                               "transcript": transcript_to_json(transcript)})


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/ports")
def get_ports():
    return [{"port": p.device, "description": p.description} for p in list_ports.comports()]


@app.get("/api/status")
def get_status():
    return {"connected": link.connected,
            "identity": link.identity.__dict__ if link.identity else None}


@app.post("/api/connect")
def connect(request: ConnectRequest):
    transcript = Transcript()
    try:
        identity = link.open(request.port, transcript)
    except PicoError as error:
        raise pico_error(error, transcript) from error
    return {"identity": identity.__dict__, "transcript": transcript_to_json(transcript)}


@app.post("/api/disconnect")
def disconnect():
    link.close()
    return {"connected": False}


@app.post("/api/preview")
def preview(settings: UartSettings):
    """Reference and sent waveform for the current settings, without hardware."""
    reference, sent = build_reference_and_sent(settings)
    values = [b & ((1 << settings.data_bits) - 1) for b in settings.payload]
    return {"reference": bits_to_json(reference),
            "sent": bits_to_json(sent),
            "reference_frames": frames_to_json(reference, values),
            "sent_frames": frames_to_json(sent, values),
            "sent_baud": settings.baud * (1 + settings.clock_deviation_pct / 100),
            "clock_deviation_pct": settings.clock_deviation_pct,
            # Data values as they fit into the frame (fewer than 8 data bits cut the top).
            "values": [b & ((1 << settings.data_bits) - 1) for b in settings.payload],
            "frame_format": f"{settings.data_bits}{settings.parity}{settings.stop_bits:g}",
            "capture": capture_plan(settings, sent)}


@app.post("/api/run")
def run(settings: UartSettings):
    """Send the waveform with the Pico and return what its RX pin recorded."""
    if link.identity is None:
        raise HTTPException(409, {"message": "Pico is not connected", "transcript": []})

    reference, sent = build_reference_and_sent(settings)
    try:
        segments = waveform.quantize(sent, link.identity.f_sys_hz)
    except waveform.WaveformError as error:
        raise HTTPException(422, {"message": str(error), "transcript": []}) from error

    transcript = Transcript()
    try:
        link.load(waveform.encode(segments), transcript)
        capture = link.run(settings.divider, transcript)
    except PicoError as error:
        raise pico_error(error, transcript) from error

    trace = waveform.Trace(capture.start_level, capture.edge_times_s)
    receiver = uart.Receiver(settings.oversampling)
    readings = uart.sample_like_receiver(trace, reference, settings.baud, receiver)
    frames = uart.assemble_frames(readings, settings.frame_format, settings.baud)
    measured_baud = uart.measure_baud(trace)

    return {
        "baud": settings.baud,
        "sent_baud": settings.baud * (1 + settings.clock_deviation_pct / 100),
        "clock_deviation_pct": settings.clock_deviation_pct,
        "frame_format": f"{settings.data_bits}{settings.parity}{settings.stop_bits:g}",
        "values": [b & ((1 << settings.data_bits) - 1) for b in settings.payload],
        "reference": bits_to_json(reference),
        "sent": bits_to_json(sent),
        "oversampling": settings.oversampling,
        "measured_baud": measured_baud,
        "readings": [{"time_s": r.time_s, "level": r.level, "expected": r.expected,
                      "label": r.label, "correct": r.correct, "noisy": r.noisy,
                      "sample_times_s": r.sample_times_s, "sample_levels": r.sample_levels}
                     for r in readings],
        "bits_read": len(readings),
        "bits_wrong": sum(not r.correct for r in readings),
        "frames": [{"expected": f.expected, "value": f.value, "parity_error": f.parity_error,
                    "framing_error": f.framing_error, "noise": f.noise, "correct": f.correct,
                    "start_s": f.start_s, "end_s": f.end_s}
                   for f in frames],
        "received": {
            "start_level": capture.start_level,
            "edge_times_s": capture.edge_times_s,
            "duration_s": capture.duration_s,
            "sample_period_s": capture.sample_period_s,
            "sample_count": capture.sample_count,
        },
        "transcript": transcript_to_json(transcript),
    }


app.mount("/", StaticFiles(directory=UI_DIR, html=True), name="ui")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
