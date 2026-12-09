#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""The USB_KEY spec (tools/usb_key.py) against the RP2040 firmware sources. No hardware and no pico-sdk."""
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import usb_key as uk

ROOT = Path(__file__).resolve().parents[1]
PIO = (ROOT / "rescue" / "blackbox-key" / "usb_key.pio").read_text()
MAIN = (ROOT / "rescue" / "blackbox-key" / "main.c").read_text()
BAT = (ROOT / "RESCUE.bat").read_bytes()


def code_only(src):
    return "\n".join(line.split("//", 1)[0] for line in src.splitlines())


class Spec(unittest.TestCase):
    def test_key_is_0x16ef_msb_first_and_d_minus_carries_the_bit(self):
        self.assertEqual(uk.key_bits(), [0, 0, 0, 1, 0, 1, 1, 0, 1, 1, 1, 0, 1, 1, 1, 1])
        edges = uk.packet_edges()
        lows = [e for e in edges if e[3] and e[1] == 0 and e[0] > 0]
        self.assertEqual([e[2] for e in lows], uk.key_bits())
        self.assertLess(uk.packet_us(), uk.KEY_PACKET_US)
        self.assertFalse(edges[-1][3], "the packet ends with both lines released, so the ROM can ACK")

    def test_clock_high_time_matches_the_pio_delays(self):
        edges = uk.packet_edges()
        highs = [b[0] - a[0] for a, b in zip(edges, edges[1:]) if a[3] and a[1] == 1]
        self.assertEqual(highs, [uk.CYCLES_HIGH + uk.CYCLES_JMP] * 15 + [uk.CYCLES_HIGH_LAST])
        self.assertIn("out pins, 1         side 0  [7]", PIO)
        self.assertIn("nop                 side 1  [10]", PIO)
        self.assertIn("nop                 side 1  [9]", PIO)
        self.assertIn("jmp x-- bitloop     side 1", PIO)
        self.assertIn("set x, 14", PIO)
        self.assertNotIn("usb_key_pp_gap", PIO, "XIAO GP0/GP1 are adjacent; the gapped program is the Debug Probe's")

    def test_handoff_flips_the_mux_only_after_the_rom_is_ready_and_releases_after(self):
        self.assertEqual(uk.Handoff().mux, uk.MUX_KEY)
        with self.assertRaises(RuntimeError):
            uk.Handoff().advance(uk.HANDOFF_PULSE_MS, True)
        early = uk.Handoff()
        early.ack()
        early.advance(uk.CAL_DONE_MIN_MS - 1, False)
        self.assertEqual(early.phase, "pulsing")
        self.assertTrue(early.driving)
        early.advance(1, False)
        self.assertEqual(early.events, ["ack", "mux-pc", "release"])
        self.assertEqual(early.mux, uk.MUX_PC)
        self.assertFalse(early.driving)

        held = uk.Handoff()
        held.ack()
        held.advance(uk.HANDOFF_PULSE_MS - 1, True)
        self.assertEqual(held.phase, "pulsing")
        held.advance(1, True)
        self.assertEqual(held.phase, "pc")
        self.assertLess(MAIN.index("mux_select(MUX_PC)"), MAIN.index("release_bus();", MAIN.index("handoff_to_pc")))

    def test_firmware_constants_match_and_it_cannot_write_flash(self):
        expect = {
            "USB_KEY_WORD": "0x16EF", "PIO_HZ": "1000000", "KEY_PACKET_US": "340",
            "HANDOFF_PULSE_MS": "6000", "CAL_DONE_MIN_MS": "1000",
            "PIN_DP": "0", "PIN_DM": "1", "MUX_PIN": "2", "MUX_PC": "1",
        }
        for name, value in expect.items():
            self.assertEqual(getattr(uk, name), int(value, 0))
            self.assertIn(f"#define {name} {value}", MAIN)
        body = code_only(MAIN)
        for token in ("0xFB01", "0xFB02", "0xFB04", "0xFC12", "WRITE_FLASH", "ERASE_SECTOR", "CHIP_ERASE"):
            self.assertNotIn(token, body)
        uf2 = (ROOT / "rescue" / "blackbox-key" / "blackbox-key.uf2").read_bytes()
        self.assertEqual(len(uf2) % 512, 0)
        self.assertEqual(uf2[:8], bytes.fromhex("5546320a57515d9e"))
        self.assertEqual(int.from_bytes(uf2[28:32], "little"), 0xE48BFF56, "RP2040 UF2 family")
        self.assertIn(b"BLACKBOX-KEY", uf2)
        self.assertIn(b"mux=pc", uf2)
        for token in (b"0xFB04", b"FB04", b"WRITE_FLASH"):
            self.assertNotIn(token, uf2)

    def test_rescue_bat_is_crlf_and_does_not_assume_a_unix_shell(self):
        self.assertTrue(BAT.startswith(b"@echo off\r\n"))
        self.assertNotIn(b"\n", BAT.replace(b"\r\n", b""))
        self.assertIn(b"fltmc.exe", BAT)
        self.assertIn(b"tools\\uboot_rescue.py %*", BAT)
        self.assertNotIn(b"sudo", BAT)
        self.assertNotIn(b"libusb", BAT)
        self.assertNotIn(b"pwd", BAT)


if __name__ == "__main__":
    unittest.main(verbosity=1)
