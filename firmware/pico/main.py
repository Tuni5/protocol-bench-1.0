"""Command interface of the protocol-bench instrument over USB serial.

One command per line. Every command is answered by one or more lines:

    IDN                   -> IDN protocol-bench,<board>,<version>,f_sys=<hz>,max_samples=<n>
    WAVE <hex> <hex> ...  -> OK WAVE <word count> <total cycles>
    RUN <divider>         -> RX div=<k> n=<samples> lvl=<0|1> e=<i1>,<i2>,...
                             OK RUN
    PIN                   -> PIN rx=<0|1>
    BYE                   -> OK BYE          (host disconnects, status LED off)

Failures are answered with a single line:  ERR <code> <message>

The word format of WAVE is documented in instrument.py.
"""

import os
import sys

import machine

import config
from instrument import Instrument, InstrumentError
from status_led import StatusLed

NAME = "protocol-bench"
VERSION = "1.0"
WORD_MAX = 0xFFFFFFFF


def board_name():
    """Chip name as reported by MicroPython, e.g. RP2040 or RP2350."""
    machine_id = os.uname().machine
    for chip in ("RP2350", "RP2040"):
        if chip in machine_id:
            return chip
    return machine_id


def parse_word(token):
    """Parse one hexadecimal waveform word."""
    try:
        word = int(token, 16)
    except ValueError:
        raise InstrumentError("ARG", "not a hex word: " + token)
    if not 0 <= word <= WORD_MAX:
        raise InstrumentError("ARG", "word out of range: " + token)
    return word


def command_idn(instrument, args):
    led.set_connected(True)
    print("IDN %s,%s,%s,f_sys=%d,max_samples=%d"
          % (NAME, board_name(), VERSION, machine.freq(), config.MAX_SAMPLES))


def command_wave(instrument, args):
    words = [parse_word(token) for token in args]
    total_cycles = instrument.load(words)
    print("OK WAVE %d %d" % (len(words), total_cycles))


def command_run(instrument, args):
    if len(args) != 1:
        raise InstrumentError("ARG", "usage: RUN <divider>")
    try:
        divider = int(args[0])
    except ValueError:
        raise InstrumentError("ARG", "divider is not a number: " + args[0])

    capture = instrument.run(divider)
    edges = ",".join(str(index) for index in capture.edges)
    print("RX div=%d n=%d lvl=%d e=%s"
          % (capture.divider, capture.sample_count, capture.start_level, edges))
    print("OK RUN")


def command_pin(instrument, args):
    print("PIN rx=%d" % instrument.rx_level())


def command_bye(instrument, args):
    led.set_connected(False)
    print("OK BYE")


COMMANDS = {
    "IDN": command_idn,
    "BYE": command_bye,
    "WAVE": command_wave,
    "RUN": command_run,
    "PIN": command_pin,
}


def handle_line(instrument, line):
    parts = line.split()
    if not parts:
        return
    led.blink()
    name, args = parts[0].upper(), parts[1:]
    command = COMMANDS.get(name)
    if command is None:
        raise InstrumentError("CMD", "unknown command: " + name)
    command(instrument, args)


led = StatusLed(config.STATUS_LED, config.BLINK_MS)


def main():
    instrument = Instrument(config.TX_PIN, config.RX_PIN, config.MAX_SAMPLES)
    while True:
        line = sys.stdin.readline()
        try:
            handle_line(instrument, line)
        except InstrumentError as error:
            print("ERR %s %s" % (error.code, error.message))
        except Exception as error:
            # Keep the command loop alive; the host sees what went wrong.
            print("ERR INTERNAL %s: %s" % (type(error).__name__, error))


main()
