# protocol-bench 1.0

Bench for protocol faults. The Pico is a protocol-agnostic waveform instrument:
it plays a waveform on TX with one PIO state machine and records RX with a
second one. All protocol knowledge lives on the host.

First bench: UART with a deviating transmitter clock.

## Layout

```
firmware/pico/      MicroPython on the Pico
  config.py         pins, status LED and capture limit
  status_led.py     on-board LED: on while connected, flickers on traffic
  instrument.py     PIO player and sampler, DMA, edge extraction
  main.py           serial command loop
host/               Python on the PC
  waveform.py       protocol-independent bits, quantization to clock cycles, word format
  protocols/uart.py UART frames with clock deviation
  pico.py           serial link to the Pico
  server.py         HTTP API, serves the GUI
ui/index.html       GUI, draws what the server returns
```

## Wiring

| Signal | GPIO |
|--------|------|
| TX     | GP15 |
| RX     | GP14 |

Connect GP15 and GP14 with a wire.

## Serial protocol

```
IDN                   -> IDN protocol-bench,<board>,<version>,f_sys=<hz>,max_samples=<n>
WAVE <hex> <hex> ...  -> OK WAVE <word count> <total cycles>
RUN <divider>         -> RX div=<k> n=<samples> lvl=<0|1> e=<i1>,<i2>,...
                         OK RUN
PIN                   -> PIN rx=<0|1>
BYE                   -> OK BYE          (status LED off)
errors                -> ERR <code> <message>
```

Waveform word: bit 31 = level, bits 30..0 = segment length in system clock cycles minus 3.
Sample i of a capture is taken i * divider / f_sys after the waveform starts.

## Getting started (Windows, PowerShell)

```powershell
cd C:\dev\protocol-bench-1.0
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

mpremote devs                                  # find the Pico, e.g. COM3
mpremote connect COM3 cp firmware\pico\config.py firmware\pico\instrument.py firmware\pico\main.py firmware\pico\status_led.py : + reset

python host\server.py                          # then open http://localhost:8000
```

In VS Code the same is available as the tasks "Upload firmware to Pico" and "Start server".
