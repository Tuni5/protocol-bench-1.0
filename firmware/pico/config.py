"""Board wiring and resource limits of the protocol-bench instrument."""

# GPIO driven by the waveform player.
TX_PIN = 15

# GPIO read by the sampler. Connected to TX_PIN by a wire.
RX_PIN = 14

# On-board LED: on while a host is connected, flickers on every command.
STATUS_LED = "LED"
BLINK_MS = 40

# Largest capture in samples. Each sample takes one bit of RAM, so
# 768000 samples need 96 KB. At 125 MHz without divider this covers 6.1 ms.
MAX_SAMPLES = 768000
