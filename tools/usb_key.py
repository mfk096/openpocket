#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Reference model of the JieLi USB_KEY waveform and the BlackBox handoff.

The bit timing is the polarity that worked on the FM-1 (same AC791N): D+ is the clock, D- is the data,
key 0x16EF, MSB first. kagaimiq's note has the wires the other way round; the FM-1 transporter's
hardware runs (kurogedelic/FM-1-transporter, MIT) are what this follows. rescue/blackbox-key/usb_key.pio
is that program. This module does not touch a pedal. It is the spec the firmware and the tests share.

The firmware only gets the mask ROM into UBOOT and then connects the pedal's D+/D- to the PC through a
USB mux. It never writes flash. tools/uboot_rescue.py does the write, with the same guards as on macOS.
"""
from dataclasses import dataclass, field

USB_KEY_WORD = 0x16EF
PIO_HZ = 1_000_000
# PIO delay slots are extra cycles on top of the instruction itself. At 1 MHz one cycle is 1 us.
CYCLES_LOW = 8            # out pins, 1  side 0  [7]
CYCLES_HIGH = 11          # nop         side 1  [10]
CYCLES_JMP = 1            # jmp x-- bitloop side 1: one more clock-high cycle, not after the last bit
CYCLES_HIGH_LAST = 10     # nop         side 1  [9]
KEY_PACKET_US = 340       # the firmware waits this long for one packet to leave the FIFO
HANDOFF_PULSE_MS = 6000   # D+ held high this long: hand the bus to the PC anyway
CAL_DONE_MIN_MS = 1000    # a D+ drop before this is a blip, not the ROM finishing calibration
PULSE_LOW_US = 300        # three 100 us samples: longer than one 4 us pulse, so it is the ROM letting go
PIN_DP = 0                # XIAO RP2040 D6
PIN_DM = 1                # XIAO RP2040 D7
MUX_PIN = 2               # XIAO RP2040 D8, TS3USB221 S: low = RP2040, high = PC
MUX_KEY = 0
MUX_PC = 1


def key_bits(word=USB_KEY_WORD):
    """MSB first, 16 bits."""
    return [(word >> i) & 1 for i in range(15, -1, -1)]


def packet_edges(word=USB_KEY_WORD):
    """(us_from_start, dp_level, dm_level, driven) for one key packet, then the lines released.

    driven is False on the last edge: both pins go high-Z, which is how the ROM is given the bus
    between packets so it can pull D- down for the ACK."""
    edges = [(0, 0, 0, True)]
    t = 1  # set pins, 0 — both driven low for the leading edge
    bits = key_bits(word)
    for i, bit in enumerate(bits):
        high = CYCLES_HIGH_LAST if i == len(bits) - 1 else CYCLES_HIGH + CYCLES_JMP
        edges.append((t, 0, bit, True))
        t += CYCLES_LOW
        edges.append((t, 1, bit, True))
        t += high
    edges.append((t, 0, 0, False))
    return edges


def packet_us(word=USB_KEY_WORD):
    return packet_edges(word)[-1][0]


@dataclass
class Handoff:
    """When the mux may flip. The PC must already be enumerating on the other side of the mux.

    Order at the flip: the mux selects the PC while the pulses are still running, then the RP2040
    pins are released. Releasing first would leave the ROM with neither pulses nor a host."""
    phase: str = "keying"
    mux: int = MUX_KEY
    pins_released: bool = False
    elapsed_ms: int = 0
    events: list = field(default_factory=list)

    def ack(self):
        if self.phase != "keying":
            raise RuntimeError(f"ACK in {self.phase}")
        self.phase = "pulsing"
        self.events.append("ack")

    def advance(self, ms, dp_high):
        if self.phase != "pulsing":
            raise RuntimeError(f"pulses in {self.phase}")
        self.elapsed_ms += ms
        done = (self.elapsed_ms >= CAL_DONE_MIN_MS and not dp_high) or self.elapsed_ms >= HANDOFF_PULSE_MS
        if done:
            self._flip()

    def _flip(self):
        self.events.append("mux-pc")
        self.mux = MUX_PC
        self.events.append("release")
        self.pins_released = True
        self.phase = "pc"

    @property
    def driving(self):
        return not self.pins_released


def main():
    edges = packet_edges()
    bits = "".join(str(b) for b in key_bits())
    print(f"USB_KEY 0x{USB_KEY_WORD:04X} MSB first {bits}")
    print(f"packet {packet_us()} us (budget {KEY_PACKET_US} us), D+ clock, D- data, pins GP{PIN_DP}/GP{PIN_DM}")
    print(f"handoff: D+ drop after {CAL_DONE_MIN_MS} ms, or {HANDOFF_PULSE_MS} ms, mux GP{MUX_PIN} then release")
    print("spec ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
