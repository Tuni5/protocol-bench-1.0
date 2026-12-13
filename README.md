# protocol-bench

**Reproducible protocol faults on a $5 microcontroller.**
A Raspberry Pi Pico plays a deliberately faulty signal with one PIO state machine and records
what arrives with a second one, in the same clock cycle. A Python host builds the faults,
models the receiver, and shows every bit decision in the browser.

![protocol-bench GUI](docs/images/app.png)

First bench: **UART**. Faults can be combined freely: deviating transmitter clock, glitch,
different frame format on the transmitter, short stop bits, gaps between frames, inverted
polarity, a low line at power-up and reproducible edge jitter. The receiver model optionally
validates the start bit like an STM32 (samples 3, 5, 7 and 8, 9, 10).

| | RP2040 | RP2350 |
|---|---|---|
| Edge placement, TX and RX | 8 ns | 6.67 ns |
| Samples per bit at 115 200 baud | 1085 | 1302 |
| Protocol code in the firmware | none | none |

The automotive industry takes this kind of test seriously: the LIN conformance test
specification ISO 17987-6 has dedicated test cases for *bit rate tolerance* and the
*sample point* of a node. LIN frames are UART bytes, so protocol-bench measures the same
effects for plain UART, with a breadboard and a $5 board instead of a conformance test system.
It is not a certified test system.

---

## How it works

![Architecture](docs/images/architecture.svg)

- **The Pico knows no protocol.** It receives a list of 32-bit words, *level for N clock cycles*,
  plays them on GP15 and samples GP14 once per clock. A UART fault is just a different list.
  I²C or SPI will be another host module; the firmware stays as it is.
- **TX and RX start in the same clock cycle**, with a single register write. Sample 0 is the
  start of the waveform, no trigger, no calibration.
- **Edges are rounded on the absolute time axis.** No edge is more than half a clock cycle from
  its ideal position, however long the message.
- **The host computes, the GUI displays.** Every number on screen comes from the same Python code.

## Reading the waveforms

![Waveforms at +5.26 %](docs/images/waveforms.png)

| Trace | Meaning |
|---|---|
| **reference** (gray) | what should be sent, at the nominal clock, with bit numbers |
| **sent** (blue) | what the Pico plays on TX, here with a +5.26 % fast clock |
| **received** (purple) | the RX pin as actually recorded, with the receiver's decisions on top |

Every byte is a hexagon from the falling edge of its start bit. Received bytes are green when
correct, amber when the value is right but the receiver flagged **NE** (noise), red when wrong,
with **FE** (framing) or **PE** (parity). In the example the stop-bit reading of `E` already hits
the next start bit; the receiver misses that start bit and resynchronizes on a wrong edge.

## Receiver model

![8x and 16x oversampling](docs/images/oversampling.svg)

The host reads the recorded edges like a real UART: it waits for the falling edge of the start
bit, checks the start bit, and decides every bit in its middle.

| Setting | Decision | Matches |
|---|---|---|
| Single sample | one reading in the bit middle | a logic analyzer decoder |
| 8× | majority of three samples, 1/8 bit apart | STM32 USART, `OVER8 = 1`, `ONEBIT = 0` |
| 16× | majority of three samples, 1/16 bit apart | STM32 USART, `OVER8 = 0`, `ONEBIT = 0` |

The **measured baud rate** of the transmitter is estimated from the edges alone, without knowing
the payload, and shown next to the configured deviation.

## Validated against a Saleae Logic Pro

![Tolerance](docs/images/tolerance.svg)

A UART receiver reads the stop bit 9.5 bit times after the start edge, so it fails at
**1 − 9 / 9.5 = ±5.263 %**. The bench hits that limit on both sides, and the payload `TEST`
decodes identically in the app and in the Saleae's Async Serial analyzer on the same wire:

![App and Saleae, same runs](docs/images/validation-saleae.png)

Findings from the hardware runs:

- **Identical bytes** in 18 of 19 runs around the limit with the Saleae at 100 MS/s. The one
  difference sits in a 2 ns window, below the resolution of both instruments.
- **The failure is a staircase, not a step.** Each bit has its own limit, `k / (k + 0.5) − 1`:
  stop bit at −5.26 %, bit 7 at −5.88 % (`T E S T` turns into `Ô Å Ó Ô`), bit 6 at −6.67 %.
- **The model predicts single 8 ns edges.** On the RP2040 the first frame fails at exactly
  +5.256516 %: one falling edge moves by one clock cycle, `S` gets a framing error, and both the
  app and the Saleae see it.
- **16× majority warns before it fails.** From about 4.6 % the receiver sets NE while the values
  are still right. A logic analyzer shows green up to 5.26 %; a microcontroller already complains.
- **With the RP2350 the Saleae sees a constant offset** of roughly 0.003 to 0.004 %, consistent
  with the crystal tolerance between the two devices (30 to 40 ppm). The bench cannot see its own
  crystal error, because TX and RX share one clock.

## Sweep

The *Sweep* view runs the payload over a range of clock deviations, with the settings and
faults of the bench, `N` times per step. Every capture is read by all receiver models at once
(1×, 8×, 16×, 16× with start-bit check), so their differences show on exactly the same signal.
The result: the limits as numbers, a chart of correct and noise-free bytes, a table of the
steps where something changes, and an export as JSONL (one line per capture) or as a
self-contained HTML report.

## Resolution and limits

- The RX sampler takes one sample per system clock (divider 1). Integer dividers only, a
  fractional divider would add jitter.
- The capture buffer holds 768 000 samples (96 KB): 6.1 ms at 125 MHz. Slow baud rates need a
  divider; the GUI shows before each run whether the capture fits.
- The average transmitter baud rate moves in steps of one clock cycle over the whole message
  (about 0.0025 % for `TEST`), which is why *Measured* moves in steps.

## Hardware

| Signal | GPIO | Pin on Pico / Pico 2 |
|---|---|---|
| TX | GP15 | 20 |
| RX | GP14 | 19 |

One wire from GP15 to GP14. The on-board LED is on while the host is connected and flickers
on every command.

## Getting started (Windows, PowerShell)

1. Flash MicroPython: hold BOOTSEL, plug in, drag the UF2 from micropython.org onto the drive
   (`RPI_PICO` for the RP2040, `RPI_PICO2` for the RP2350).
2. Set up the host and upload the firmware:

```powershell
cd C:\dev\protocol-bench-1.0
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

mpremote devs                                  # find the Pico, e.g. COM4
mpremote connect COM4 cp firmware\pico\config.py firmware\pico\instrument.py firmware\pico\main.py firmware\pico\status_led.py : + reset

python host\server.py                          # then open http://localhost:8000
```

In VS Code the same is available as the tasks "Upload firmware to Pico" and "Start server".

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
Sample i of a capture is taken i × divider / f_sys after the waveform starts.

## Layout

```
firmware/pico/      MicroPython on the Pico
  config.py         pins, status LED, capture limit
  instrument.py     PIO player and sampler, DMA, edge extraction
  status_led.py     on-board LED: on while connected, flickers on traffic
  main.py           serial command loop
host/               Python on the PC
  waveform.py       protocol-independent bits, quantization to clock cycles, word format
  protocols/uart.py UART frames, fault builder, receiver model, baud measurement
  pico.py           serial link to the Pico
  sweep.py          sweep over the clock deviation, background job
  report.py         HTML report of a sweep
  server.py         HTTP API, serves the GUI
ui/index.html       GUI, draws what the server returns
docs/images/        pictures in this README
```

## Roadmap

- LIN as a host module (break, sync, protected ID, checksum) with bit rate tolerance and
  sample point tests in the style of ISO 17987-6
- I²C and SPI as host modules, on the same firmware
