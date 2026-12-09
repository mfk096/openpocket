#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""tools/uboot_rescue.py against a simulated UBOOT pedal (tests/uboot_sim.py): protocol layer, guards, resume. No hardware.
  python3 tests/test_uboot_rescue.py [official-BlackBox.fwsc]   (the package tests are skipped without the official file)
"""
import contextlib, ctypes, io, os, random, struct, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import uboot_sim
import uboot_rescue as ur
import blackbox_v21_factory as factory
import pocketx_fw
import pxpkg
from uboot_rescue import DeviceGone, GuardError, RescueError, ScsiError, Uboot, Window

PACKAGE = Path(sys.argv.pop(1)) if len(sys.argv) > 1 and sys.argv[1].endswith(".fwsc") else ur.DEFAULT_PACKAGE
SECTOR, HI = ur.SECTOR, 0xA3000
FORBIDDEN = (0xFC12, 0xFB02, 0xFB00, 0xFB03)


def noise(seed, n):
    return random.Random(seed).randbytes(n)


LOADER = noise(1, ur.LOADER_SIZE)
IMAGE = noise(2, HI)


def crashed_flash(same_sectors=(0x10, 0x11, 0x50)):
    """What the looping pedal holds: the official head, other app bytes (a few sectors already right), other data above."""
    flash = bytearray(noise(3, ur.FLASH_SIZE))
    flash[:0x4000] = IMAGE[:0x4000]
    for s in same_sectors:
        flash[s * SECTOR:(s + 1) * SECTOR] = IMAGE[s * SECTOR:(s + 1) * SECTOR]
    return flash


def differing(flash):
    return sum(flash[a:a + SECTOR] != IMAGE[a:a + SECTOR] for a in range(0x4000, HI, SECTOR))


def jl_entry(dcrc, addr, ln, attr, idx, name):
    nm = name.encode() + b"\0"
    nm = nm + bytes([0xFF]) * (16 - len(nm))
    body = struct.pack("<HIIBBH16s", dcrc, addr, ln & 0xFFFFFFFF, attr, 0, idx, nm)
    return struct.pack("<H", ur.crc16(body)) + body


def bank_file(payload):
    """Ciphered single-bank uboot.boot, and the JLFS data CRC of the deciphered file."""
    hdr = bytearray(16)
    struct.pack_into("<HHIIH", hdr, 0, 1, len(payload), 0x01C02000, 16, ur.crc16(payload))
    struct.pack_into("<H", hdr, 14, ur.crc16(bytes(hdr[:14])))
    return pocketx_fw.enc(bytes(hdr)) + pocketx_fw.enc(payload), ur.crc16(bytes(hdr) + payload)


def tail_marker(image):
    """The plaintext marker planted in the bootloader tail, which is stored ciphered."""
    return b"UBOOT-TAIL" in pocketx_fw.enc(image[0xB0:0x5CA0])


def v22_image(size=0x7000, uboot_end=0x5CA0):
    """A BlackBox V23-shaped flash.bin: uboot.boot through uboot_end, app area at 0x6000, SFC from there.

    Small on purpose (default 0x7000) so a rescue test rewrites a handful of sectors, not a whole megabyte.
    The boot file is a real single-bank container; its payload carries UBOOT-TAIL at flash offset 0x4000
    when the file is long enough to reach it."""
    flash = bytearray(b"\xFF" * size)
    payload = bytearray(b"\x11" * (uboot_end - 0xA0 - 16))
    mark_at = 0x4000 - 0xB0
    if 0 <= mark_at <= len(payload) - 10:
        payload[mark_at:mark_at + 10] = b"UBOOT-TAIL"
    uboot, dcrc = bank_file(bytes(payload))
    isd = b"ISD-CONFIG-V23" + b"\x00" * 16
    flash[0xA0:0xA0 + len(uboot)] = uboot
    flash[0x5CA0:0x5CA0 + len(isd)] = isd
    app = b"V23-APP-OK" + b"\x5A" * 48
    area = bytearray(b"\xFF" * (size - 0x6000))
    area[0x120:0x120 + len(app)] = app
    area[0x20:0x40] = jl_entry(ur.crc16(app), 0x120, len(app), 0x82, 0, "app.bin")
    hl = 0x120 + len(app)
    area[0:32] = jl_entry(ur.crc16(bytes(area[0x20:hl])), 0x02000120, hl, 0x83, 0, "app_area_head")
    flash[0x6000:] = pocketx_fw.sfc(bytes(area), 0)
    entries = [
        jl_entry(dcrc, 0xA0, len(uboot), 0x00, 0, "uboot.boot"),
        jl_entry(ur.crc16(isd), 0x5CA0, len(isd), 0x02, 0, "isd_config.ini"),
        jl_entry(0xFFFF, 0x6000, 0xFFFFFFFF, 0x81, 0, "app_dir_head"),
        jl_entry(0xFFFF, 0xFF000, 0x1000, 0x12, 0xFFFF, "key_mac"),
    ]
    for i, entry in enumerate(entries):
        flash[0x20 + i * 32:0x40 + i * 32] = pocketx_fw.enc(entry)
    return bytes(flash)


def v22_package(image=None):
    image = v22_image() if image is None else image
    return pxpkg.ufw(image, b"OTA" * 16, "BlackBox_023")


def damaged_v22_pedal(image):
    """1 MiB flash: the image's head, and 0xA5 from 0x4000 to the end of the image (bootloader tail gone)."""
    flash = bytearray(noise(9, ur.FLASH_SIZE))
    flash[:0x4000] = image[:0x4000]
    flash[0x4000:len(image)] = b"\xA5" * (len(image) - 0x4000)
    return flash


class OtherDisk:
    """A disk that is not the pedal: it answers INQUIRY and nothing else."""

    def __init__(self, vendor, product, bus="other"):
        self.vendor, self.product, self.bus = vendor, product, bus
        self.inquiries = 0

    def execute(self, cdb, out, in_len, timeout=2000):
        if cdb[0] != 0x12:
            raise ScsiError("not asked")
        self.inquiries += 1
        return (bytes(8) + self.vendor.encode().ljust(8) + self.product.encode().ljust(16) + b"1.00")[:in_len]


class FakeKernel:
    """kernel32 as WinScsi uses it. A failed command is CHECK CONDITION (status 2), a pedal that left the bus is
    ERROR_DEVICE_NOT_CONNECTED (1167). bus_type is 'usb' unless the device says otherwise.

    IOCTL_SCSI_PASS_THROUGH_DIRECT needs a read-write handle. A read-only one returns Windows error 5 and the
    device sees nothing, which is what a real disk does."""

    def __init__(self, devices):
        self.devices, self.handles, self.next, self.opens = devices, {}, 100, []

    def open(self, path, write=False):
        dev = self.devices.get(path)
        if dev is None or getattr(dev, "present", True) is False:
            raise OSError(2, f"CreateFile {path}: Windows error 2")
        if dev == "denied":
            raise OSError(5, f"CreateFile {path}: Windows error 5")
        self.opens.append((path, write))
        self.next += 1
        self.handles[self.next] = (dev, write)
        return self.next

    def close(self, handle):
        del self.handles[handle]

    def bus_type(self, handle):
        dev, _write = self.handles[handle]
        return getattr(dev, "bus", "usb")

    def ioctl(self, handle, s):
        dev, write = self.handles[handle]
        if not write:
            return 5
        assert s.Length == ctypes.sizeof(ur.SPTD) and 0 < s.CdbLength <= 16 and s.TimeOutValue >= 1
        cdb = bytes(s.Cdb[:s.CdbLength])
        try:
            if s.DataIn == ur.SCSI_DATA_OUT:
                dev.execute(cdb, ctypes.string_at(s.DataBuffer, s.DataTransferLength), 0, s.TimeOutValue * 1000)
            elif s.DataIn == ur.SCSI_DATA_IN:
                data = dev.execute(cdb, None, s.DataTransferLength, s.TimeOutValue * 1000)
                ctypes.memmove(s.DataBuffer, data, len(data))
                s.DataTransferLength = len(data)
            else:
                dev.execute(cdb, None, 0, s.TimeOutValue * 1000)
        except DeviceGone:
            return 1167
        except ScsiError:
            s.ScsiStatus = 2
        return 0


class Rescue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backups = Path(self.tmp.name)
        self.logs = []

    def pedal(self, flash=None, **kw):
        sim = uboot_sim.SimPedal(flash if flash is not None else crashed_flash(), LOADER, **kw)
        self.opened = 0

        def open_device():
            self.opened += 1
            return sim if self.opened == 1 else sim.reenumerate()
        return sim, open_device

    def run_rescue(self, open_device, sim, write, attempts=10, image=IMAGE):
        return ur.rescue(open_device, LOADER, image, write, self.backups, attempts, self.logs.append, sim.clock)

    def test_v21_factory_restore_backs_up_and_changes_only_the_sound_bank(self):
        before = bytes(crashed_flash())
        firmware = before[:factory.V21_SIZE]
        bank = noise(4, 0x3C000 + 7370)
        lo, hi = factory.BANK.lo, factory.BANK.hi
        target = before[:lo] + bank + before[lo + len(bank):]
        for write in (False, True):
            with self.subTest(write=write):
                sim, _ = self.pedal(before)
                backups = []
                sim.on_first_write = lambda: self.assertEqual(backups, [before])
                count = factory.restore(sim, LOADER, firmware, bank, write, backups.append, self.logs.append)
                self.assertEqual(backups, [before])
                self.assertEqual(count, (hi - lo) // SECTOR)
                self.assertEqual(bytes(sim.flash), target if write else before)
                self.assertEqual(sim.erases(), list(range(lo, hi, SECTOR)) if write else [])
                self.assertEqual(sim.seen[-1][0], ur.RUN_APP)

    def test_v21_factory_restore_refuses_nonstock_app(self):
        flash = crashed_flash()
        firmware = bytes(flash[:factory.V21_SIZE])
        flash[0x9E273] ^= 1
        sim, _ = self.pedal(flash)
        with self.assertRaisesRegex(GuardError, "complete original BlackBox V21"):
            factory.restore(sim, LOADER, firmware, noise(4, 0x3C000 + 7370), True,
                            self.fail, self.logs.append)
        self.assertFalse(sim.writes() or sim.erases())

    # ---- the read-only mode
    def test_read_only_never_writes_and_backs_up(self):
        flash = crashed_flash()
        before = bytes(flash)
        sim, open_device = self.pedal(flash)
        n, saved = self.run_rescue(open_device, sim, write=False)
        self.assertEqual(n, differing(before))
        self.assertEqual(bytes(sim.flash), before)
        self.assertFalse(sim.writes() or sim.erases())
        self.assertEqual(sim.seen[-1][0], ur.RUN_APP)
        self.assertEqual(saved[0].read_bytes(), before)
        self.assertTrue(saved[0].name.endswith(".dump.bin"))

    def test_read_only_uboot_cannot_erase_or_write(self):
        sim, _ = self.pedal()
        dev = Uboot(sim, None, sim.clock)
        for call in (lambda: dev.erase_sector(0x5000), lambda: dev.flash_write(0x5000, b"x" * 512)):
            self.assertRaises(GuardError, call)
        self.assertEqual(sim.seen, [])

    # ---- the rescue
    def test_write_restores_only_the_window(self):
        flash = crashed_flash()
        before = bytes(flash)
        sim, open_device = self.pedal(flash)
        sim.on_first_write = lambda: self.assertTrue(list(self.backups.glob("*.dump.bin")), "backup before the first write")
        n, saved = self.run_rescue(open_device, sim, write=True)
        self.assertEqual(n, differing(before))
        self.assertEqual(bytes(sim.flash[:HI]), IMAGE)
        self.assertEqual(bytes(sim.flash[HI:]), before[HI:], "everything above the image is untouched")
        self.assertEqual(sim.erases(), sorted(sim.erases()))
        self.assertEqual(len(sim.erases()), n, "sectors that already match are not erased")
        self.assertTrue(all(0x4000 <= a < HI for a in sim.erases() + sim.writes()))
        self.assertFalse(any(op in FORBIDDEN for op, _ in sim.seen))
        self.assertEqual(sim.seen[-1][0], ur.RUN_APP)
        self.assertEqual(saved[0].read_bytes(), before)
        self.assertEqual(self.opened, 1, "the loader's watchdog never fired: a command is always sent in time")

    def test_rerun_after_success_writes_nothing(self):
        sim, open_device = self.pedal()
        self.run_rescue(open_device, sim, write=True)
        sim.seen.clear()
        n, _ = self.run_rescue(open_device, sim, write=True)
        self.assertEqual(n, 0)
        self.assertFalse(sim.writes() or sim.erases())

    def test_resume_after_the_pedal_drops_off(self):
        original = bytes(crashed_flash())
        for drop in (3, 60, 200, 700, 1500, 2600):
            with self.subTest(drop_after_commands=drop):
                self.backups = Path(tempfile.mkdtemp(dir=self.tmp.name))
                sim, open_device = self.pedal()
                sim.drop_at = drop
                n, saved = self.run_rescue(open_device, sim, write=True)
                self.assertGreater(self.opened, 1)
                self.assertEqual(bytes(sim.flash[:HI]), IMAGE)
                self.assertEqual(bytes(sim.flash[HI:]), original[HI:])
                self.assertLessEqual(len(sim.erases()), differing(original) + 1, "only the interrupted sector is done twice")
                self.assertEqual(len(list(self.backups.glob("*.dump.bin"))), 1)
                self.assertEqual(saved[0].read_bytes(), original, "the backup is the flash before anything was written")

    def test_the_loader_watchdog_is_simulated(self):
        sim, open_device = self.pedal()
        dev = Uboot(sim, None, sim.clock)
        ur.attach(dev, LOADER, self.logs.append)
        sim.clock.t += 4
        self.assertRaises(DeviceGone, dev.keepalive)

    def test_gives_up_after_the_attempts(self):
        sim, open_device = self.pedal()
        flaky = lambda: (sim.reenumerate(), setattr(sim, "drop_at", 5))[0]
        with self.assertRaises(RescueError):
            self.run_rescue(flaky, sim, write=True, attempts=3)

    # ---- the refusals
    def refused(self, sim, open_device, write=True):
        with self.assertRaises(GuardError) as cm:
            self.run_rescue(open_device, sim, write=write)
        self.assertFalse(sim.writes() or sim.erases(), "nothing was erased or written")
        return str(cm.exception)

    def test_refuses_another_device(self):
        sim, open_device = self.pedal(vendor="UDISK")
        self.assertIn("not the WL82 UBOOT1.00", self.refused(sim, open_device))
        self.assertEqual(sim.seen, [], "not even the loader was sent")

    def test_refuses_another_chip_key(self):
        sim, open_device = self.pedal(key=0x1234)
        self.assertIn("chip key 0x1234", self.refused(sim, open_device))

    def test_refuses_another_flash_size(self):
        sim, open_device = self.pedal(flash_id=0xEB6015)
        self.assertIn("1 MiB", self.refused(sim, open_device))

    def test_refuses_a_package_with_another_head(self):
        flash = crashed_flash()
        flash[0x100] ^= 0xFF
        sim, open_device = self.pedal(flash)
        self.assertIn("head", self.refused(sim, open_device))
        self.assertEqual(len(list(self.backups.glob("*.dump.bin"))), 1, "the backup was made before the head check")

    def test_loader_commands_are_a_whitelist(self):
        sim, _ = self.pedal()
        dev = Uboot(sim, Window.for_image(HI), sim.clock)
        for op in FORBIDDEN + (0xFC13, 0xFB31):
            with self.subTest(op=hex(op)):
                self.assertRaises(GuardError, dev._command, op, b"")
        self.assertEqual(sim.seen, [])

    def test_write_window(self):
        sim, _ = self.pedal()
        dev = Uboot(sim, Window.for_image(HI), sim.clock)
        for addr in (0, 0x3000, 0x3FFF, HI, HI + SECTOR, 0xFF000, 0x5001):
            with self.subTest(erase=hex(addr)):
                self.assertRaises(GuardError, dev.erase_sector, addr)
        for addr, n in ((0, 512), (0x3E00, 512), (HI, 512), (HI - 256, 512), (0x4F00, 512), (0x4000, 0)):
            with self.subTest(write=(hex(addr), n)):
                self.assertRaises(GuardError, dev.flash_write, addr, b"x" * n)
        self.assertRaises(GuardError, dev.mem_write, 0x1C00000, b"x" * 512)
        self.assertRaises(GuardError, dev.mem_write, ur.LOADER_AT + ur.LOADER_SIZE - 100, b"x" * 512)
        self.assertEqual(sim.seen, [])

    def test_window_comes_from_the_image_and_never_exceeds_0xff000(self):
        self.assertEqual(Window.for_image(HI), Window(0x4000, HI))
        self.assertEqual(Window.for_image(0xFF000), Window(0x4000, 0xFF000))
        for size in (0x4000, 0x100000, 0xFF800, HI + 1, 0):
            with self.subTest(size=hex(size)):
                self.assertRaises(GuardError, Window.for_image, size)

    # ---- pieces
    def test_cipher_and_magic(self):
        self.assertEqual(ur.MAGIC, "孟黎我爱你，玉林".encode("gb2312"))

        def bit_crc(data, crc):
            for b in data:
                crc ^= b << 8
                for _ in range(8):
                    crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
            return crc
        crc, ks = bit_crc(b"\xff\xff", 0xFFFF), []
        for i in range(40):
            crc = bit_crc(ur.MAGIC[i % 16:i % 16 + 1], crc)
            ks.append(crc & 0xFF)
        self.assertEqual(ur.cipher(bytes(40)), bytes(ks))
        self.assertEqual(ur.cipher(ur.cipher(b"abc")), b"abc")

    def test_bulk_only_framing(self):
        w = ur.cbw(7, b"\x12\0\0\0\x24\0", 36, True)
        self.assertEqual((len(w), w[:4], w[12], w[14]), (31, b"USBC", 0x80, 6))
        self.assertEqual(ur.parse_csw(b"USBS" + (7).to_bytes(4, "little") + bytes(5), 7), (0, 0))
        self.assertRaises(ScsiError, ur.parse_csw, b"USBS" + (8).to_bytes(4, "little") + bytes(5), 7)
        self.assertRaises(ScsiError, ur.parse_csw, b"XXXX" + (7).to_bytes(4, "little") + bytes(5), 7)

    def test_finds_the_bulk_only_interface(self):
        cfg = bytes.fromhex("0902200001010080c80904000002080650000705810240000107050102400001")  # read from the real pedal
        self.assertEqual(ur.mass_storage_endpoints(cfg), (0, 0x81, 0x01))
        hid = bytes.fromhex("0902190001010080320904000001030100000705810340000a")
        self.assertRaises(RescueError, ur.mass_storage_endpoints, hid)

    def test_loader_must_match_the_pin(self):
        bad = Path(self.tmp.name) / "wl82loader.bin"
        bad.write_bytes(LOADER)
        self.assertRaises(RescueError, ur.get_loader, str(bad))
        sha, ur.LOADER_SHA256 = ur.LOADER_SHA256, __import__("hashlib").sha256(LOADER).hexdigest()
        self.addCleanup(setattr, ur, "LOADER_SHA256", sha)
        self.assertEqual(ur.get_loader(str(bad)), LOADER)

    def test_image_checks_and_exit_codes(self):
        small = Path(self.tmp.name) / "short.bin"
        small.write_bytes(b"x" * 1000)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ur.main(["--image", str(small)]), 2)
            self.assertEqual(ur.main(["--image", str(small) + ".missing"]), 1)
            self.assertEqual(ur.main(["--package", str(small) + ".missing"]), 1)
        self.assertIn("REFUSED", err.getvalue())

    def test_check_reports_the_prerequisites(self):
        r = subprocess.run([sys.executable, str(Path(ur.__file__)), "--check", "--package", str(Path(self.tmp.name) / "none.fwsc")],
                           capture_output=True, text=True)
        lines = r.stdout.splitlines()
        self.assertTrue(any("libusb" in l for l in lines), r.stdout)
        self.assertTrue(any(l.startswith("note official package not found") for l in lines), r.stdout)
        self.assertEqual(r.returncode, 1 if any(l.startswith("FAIL") for l in lines) else 0)

    def test_pwd_is_not_imported_for_a_normal_run(self):
        src = Path(ur.__file__).read_text().split("def user_home")[0]
        self.assertNotIn("import pwd", src)
        self.assertNotIn("import pwd", Path(pocketx_fw.__file__).read_text())

    def test_v22_package_is_accepted_and_names_its_layout(self):
        image = v22_image()
        info = pocketx_fw.describe_flash(image)
        self.assertEqual((info["v22"], info["base"], info["uboot_end"], info["broken"]), (True, 0x6000, 0x5CA0, False))
        self.assertFalse([k for k, v in pocketx_fw.flash_checks(
            pocketx_fw.flash_decrypt(image), pocketx_fw.flash_parse(pocketx_fw.flash_decrypt(image))).items() if not v])
        pkg = Path(self.tmp.name) / "BlackBox_023.fwsc"
        pkg.write_bytes(v22_package(image))
        loaded = ur.load_image(package=pkg)
        self.assertEqual(loaded, image)
        self.assertEqual(ur.Window.for_image(0x9F000), ur.Window(0x4000, 0x9F000))
        self.assertLess(0x5CA0, 0x9F000)
        self.assertLess(0x9F000, 0xA3000)
        out = Path(self.tmp.name) / "flash.bin"
        err = io.StringIO()
        with contextlib.redirect_stdout(err):
            self.assertEqual(ur.main(["--package", str(pkg), "--extract", str(out)]), 0)
        self.assertEqual(out.read_bytes(), image)
        self.assertIn("V22+", err.getvalue())
        self.assertIn("bootloader", err.getvalue())

    def test_v22_write_restores_the_bootloader_tail_and_nothing_outside_the_image(self):
        image = v22_image()
        flash = damaged_v22_pedal(image)
        before = bytes(flash)
        self.assertNotEqual(bytes(flash[0x4000:0x5CA0]), image[0x4000:0x5CA0])
        sim, open_device = self.pedal(flash)
        n, saved = self.run_rescue(open_device, sim, write=True, image=image)
        self.assertGreater(n, 0)
        self.assertEqual(bytes(sim.flash[:len(image)]), image)
        self.assertTrue(tail_marker(sim.flash), "the overwritten bootloader tail is back")
        self.assertEqual(bytes(sim.flash[len(image):]), before[len(image):], "past the image, including VM, is untouched")
        self.assertEqual(bytes(sim.flash[:0x4000]), before[:0x4000], "the head is never written")
        self.assertTrue(all(0x4000 <= a < len(image) for a in sim.erases()))
        self.assertFalse(any(op in FORBIDDEN for op, _ in sim.seen))
        self.assertEqual(saved[0].read_bytes(), before)
        self.assertTrue(any("outside this image" in line for line in self.logs))

    def test_v22_read_only_does_not_repair_the_tail(self):
        image = v22_image()
        flash = damaged_v22_pedal(image)
        before = bytes(flash)
        sim, open_device = self.pedal(flash)
        self.run_rescue(open_device, sim, write=False, image=image)
        self.assertEqual(bytes(sim.flash), before)
        self.assertFalse(sim.writes() or sim.erases())

    def test_a_damaged_v22_image_is_refused_before_any_command(self):
        image = bytearray(v22_image())
        image[0x6120] ^= 0xFF                                  # inside the SFC app payload
        raw = Path(self.tmp.name) / "bad.bin"
        raw.write_bytes(image)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ur.main(["--image", str(raw)]), 2)
        self.assertIn("REFUSED", err.getvalue())
        self.assertIn("app.bin", err.getvalue())
        pkg = Path(self.tmp.name) / "bad.fwsc"
        pkg.write_bytes(v22_package(bytes(image)))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ur.main(["--package", str(pkg)]), 1)
        self.assertIn("CRC check failed", err.getvalue())

    def test_a_damaged_bootloader_tail_is_refused(self):
        image = bytearray(v22_image())
        image[0x4500] ^= 0xFF                                 # inside uboot.boot, past the head the rescue compares
        raw = Path(self.tmp.name) / "tail.bin"
        raw.write_bytes(image)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ur.main(["--image", str(raw)]), 2)
        self.assertIn("uboot.boot data crc", err.getvalue())
        image = bytearray(v22_image())
        image[0x5CB0] ^= 0xFF                                 # isd_config, also inside the write window
        raw.write_bytes(image)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ur.main(["--image", str(raw)]), 2)
        self.assertIn("isd_config.ini data crc", err.getvalue())

    def test_a_bootloader_that_stops_at_the_head_is_refused(self):
        raw = Path(self.tmp.name) / "short-uboot.bin"
        raw.write_bytes(v22_image(uboot_end=0x4000))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ur.main(["--image", str(raw)]), 2)
        self.assertIn("ends at 0x4000", err.getvalue())

    def test_an_unchecked_byte_between_boot_files_is_refused(self):
        image = bytearray(v22_image())
        self.assertEqual(image[0x5F00], 0xFF, "the synthetic gap is empty, so the flip is the only change")
        image[0x5F00] = 0xA5
        raw = Path(self.tmp.name) / "gap.bin"
        raw.write_bytes(image)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ur.main(["--image", str(raw)]), 2)
        self.assertIn("byte 0x5f00", err.getvalue())
        pkg = Path(self.tmp.name) / "ok.fwsc"
        pkg.write_bytes(v22_package())
        _, L, _, u = pocketx_fw.load(pkg)
        checks = pocketx_fw.package_checks(L, u)
        self.assertTrue(checks["uboot.boot data crc"])
        self.assertTrue(checks["isd_config.ini data crc"])

    def test_classic_package_still_parses_as_classic(self):
        sdk = Path(ur.__file__).resolve().parents[1] / "firmware" / "sdk" / "packager"
        files = pxpkg.sdk_files(None, sdk)
        app = b"\x00" * 64 + b"OP-PRODUCT:BlackBox_900" + b"\x00" * 10 + b"\x22" * 2000
        image = pxpkg.flash_image(app, files)
        pkg = Path(self.tmp.name) / "BlackBox_900.fwsc"
        pkg.write_bytes(pxpkg.ufw(image, b"OTA" * 16, "BlackBox_900"))
        loaded = ur.load_image(package=pkg)
        info = pocketx_fw.describe_flash(loaded)
        self.assertEqual(loaded, image)
        self.assertFalse(info["v22"])
        self.assertEqual(info["base"], 0x4000)
        self.assertLessEqual(info["uboot_end"], 0x4000)

    def test_diagnose_on_this_host_writes_nothing_and_can_log(self):
        log = Path(self.tmp.name) / "diag.log"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ur.main(["--diagnose", "--log", str(log)]), 0)
        self.assertIn("not Windows", out.getvalue())
        self.assertIn("RESCUE-WINDOWS.md", log.read_text())

    # ---- Windows: the same rescue through SCSI pass-through, on a fake kernel32
    def windows(self, sim, others=None):
        """open_device for ur.rescue through WinDisks. The pedal is PhysicalDrive3; an ATA disk is not sent INQUIRY."""
        ata = OtherDisk("ATA", "Samsung SSD", bus="other")
        usb = OtherDisk("USB", "Flash Disk", bus="usb")
        kernel = FakeKernel({r"\\.\PhysicalDrive0": ata, r"\\.\C:": ata,
                             r"\\.\PhysicalDrive1": "denied", r"\\.\PhysicalDrive2": usb,
                             r"\\.\PhysicalDrive3": sim, **(others or {})})
        self.kernel, self.opened, self.ata, self.usb_disk = kernel, 0, ata, usb

        def open_device():
            self.opened += 1
            if self.opened > 1:
                sim.reenumerate()
            return ur.WinDisks(kernel).open_pedal()
        return open_device

    def test_windows_sptd_is_the_ntddscsi_layout(self):
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            self.skipTest("64-bit layout")
        offsets = {f[0]: getattr(ur.SPTD, f[0]).offset for f in ur.SPTD._fields_}
        self.assertEqual(ctypes.sizeof(ur.SPTD), 56)
        self.assertEqual((offsets["DataIn"], offsets["DataTransferLength"], offsets["TimeOutValue"], offsets["DataBuffer"],
                          offsets["SenseInfoOffset"], offsets["Cdb"]), (8, 12, 16, 24, 32, 36))
        self.assertEqual(ur.StorageDescriptor.BusType.offset, 28)

    def test_windows_finds_only_the_pedal_and_skips_internal_disks(self):
        sim, _ = self.pedal()
        msc = self.windows(sim)()
        self.assertEqual(msc.path, r"\\.\PhysicalDrive3")
        self.assertEqual(sim.seen, [], "the probe asked INQUIRY only; INQUIRY is not a loader command")
        self.assertEqual(self.ata.inquiries, 0, "an internal disk is not sent INQUIRY")
        self.assertEqual(self.usb_disk.inquiries, 1, "a USB disk that is not the pedal is asked, then closed")
        self.assertEqual([d for d, w in self.kernel.handles.values()], [sim], "only the pedal's handle stays open")
        self.assertTrue(all(w for _, w in self.kernel.handles.values()))
        opened = {}
        for path, write in self.kernel.opens:
            opened.setdefault(path, []).append(write)
        self.assertEqual(opened[r"\\.\PhysicalDrive0"], [False], "an internal disk is never opened for write")
        self.assertEqual(opened[r"\\.\C:"], [False])
        self.assertEqual(opened[r"\\.\PhysicalDrive2"], [False, True], "bus type read-only, then INQUIRY read-write")
        self.assertEqual(opened[r"\\.\PhysicalDrive3"], [False, True, True])
        self.assertIsNone(ur.WinDisks(FakeKernel({r"\\.\C:": OtherDisk("ATA", "Samsung SSD")})).open_pedal())

    def test_windows_does_not_inquiry_a_disk_whose_bus_type_is_unknown(self):
        mystery = OtherDisk("ATA", "Unknown", bus=None)
        kernel = FakeKernel({r"\\.\PhysicalDrive0": mystery})
        found, pedal = ur.WinDisks(kernel)._scan()
        self.assertIsNone(pedal)
        self.assertEqual(mystery.inquiries, 0)
        self.assertEqual(kernel.opens, [(r"\\.\PhysicalDrive0", False)])
        self.assertEqual(found, [(r"\\.\PhysicalDrive0", None, None, None)])

    def test_32bit_python_is_refused_before_a_disk_is_opened(self):
        with self.assertRaisesRegex(RescueError, "64-bit Python"):
            ur.require_windows_64bit(4)
        ur.require_windows_64bit(8)

    def test_windows_needs_an_administrator(self):
        if ur.is_admin():
            self.skipTest("running as a Windows administrator")
        with self.assertRaisesRegex(RescueError, "administrator"):
            ur.WinDisks()

    def test_windows_read_only_and_write(self):
        flash = crashed_flash()
        before = bytes(flash)
        sim, _ = self.pedal(flash)
        n, saved = self.run_rescue(self.windows(sim), sim, write=False)
        self.assertEqual((n, bytes(sim.flash)), (differing(before), before))
        self.assertFalse(sim.writes() or sim.erases())
        self.assertEqual(saved[0].read_bytes(), before)
        self.backups = Path(tempfile.mkdtemp(dir=self.tmp.name))
        sim.reenumerate()
        self.run_rescue(self.windows(sim), sim, write=True)
        self.assertEqual(bytes(sim.flash[:HI]), IMAGE)
        self.assertEqual(bytes(sim.flash[HI:]), before[HI:])
        self.assertTrue(all(0x4000 <= a < HI for a in sim.erases() + sim.writes()))
        self.assertFalse(any(op in FORBIDDEN for op, _ in sim.seen))
        self.assertEqual(sim.seen[-1][0], ur.RUN_APP)

    def test_windows_resumes_after_the_pedal_drops_off(self):
        original = bytes(crashed_flash())
        for drop in (60, 700, 2600):
            with self.subTest(drop_after_commands=drop):
                self.backups = Path(tempfile.mkdtemp(dir=self.tmp.name))
                sim, _ = self.pedal()
                sim.drop_at = drop
                n, saved = self.run_rescue(self.windows(sim), sim, write=True)
                self.assertGreater(self.opened, 1)
                self.assertEqual(bytes(sim.flash[:HI]), IMAGE)
                self.assertEqual(saved[0].read_bytes(), original)

    def test_windows_refusals_write_nothing(self):
        for kw, why in (({"key": 0x1234}, "chip key 0x1234"), ({"flash_id": 0xEB6015}, "1 MiB")):
            with self.subTest(**kw):
                sim, _ = self.pedal(**kw)
                self.assertIn(why, self.refused(sim, self.windows(sim)))
        flash = crashed_flash()
        flash[0x100] ^= 0xFF
        sim, _ = self.pedal(flash)
        self.assertIn("head", self.refused(sim, self.windows(sim)))

    def test_windows_v22_restores_the_bootloader_tail(self):
        image = v22_image()
        flash = damaged_v22_pedal(image)
        before = bytes(flash)
        sim, _ = self.pedal(flash)
        self.run_rescue(self.windows(sim), sim, write=True, image=image)
        self.assertEqual(bytes(sim.flash[:len(image)]), image)
        self.assertTrue(tail_marker(sim.flash))
        self.assertEqual(bytes(sim.flash[len(image):]), before[len(image):])
        self.assertFalse(any(a < 0x4000 or a >= len(image) for a in sim.erases()))

    def test_windows_diagnose_names_the_pedal_or_says_it_is_absent(self):
        sim, _ = self.pedal()
        self.windows(sim)()                                            # one probe, so the kernel and the ATA disk exist
        lines = []
        self.assertEqual(ur.diagnose(self.kernel, lines.append), 0)
        text = "\n".join(lines)
        self.assertIn(r"\\.\PhysicalDrive3", text)
        self.assertIn("WL82", text)
        self.assertIn("not a USB disk", text)
        self.assertEqual(self.ata.inquiries, 0)
        lines = []
        empty = FakeKernel({r"\\.\PhysicalDrive0": OtherDisk("ATA", "Samsung SSD")})
        self.assertEqual(ur.diagnose(empty, lines.append), 2)
        self.assertIn("No WL82 UBOOT", "\n".join(lines))

    # ---- the official package
    @unittest.skipUnless(PACKAGE.exists(), "official BlackBox package not found")
    def test_official_package(self):
        image = ur.load_image(package=PACKAGE)
        info = pocketx_fw.describe_flash(image)
        self.assertEqual(Window.for_image(len(image)), Window(0x4000, len(image)))
        self.assertLessEqual(len(image), ur.WRITE_LIMIT)
        _, L, _, u = pocketx_fw.load(PACKAGE)
        checks = pocketx_fw.package_checks(L, u)
        self.assertTrue(all(checks.values()), [k for k, v in checks.items() if not v])
        if info["v22"]:
            self.assertGreater(info["uboot_end"], 0x4000)
            self.assertGreater(info["base"], 0x4000)
            self.assertTrue(checks["uboot.boot data crc"])
            self.assertTrue(checks["isd_config.ini data crc"])
        else:
            self.assertEqual(len(image), HI)
        flash = bytearray(noise(4, ur.FLASH_SIZE))
        flash[:0x4000] = image[:0x4000]
        before = bytes(flash)
        sim = uboot_sim.SimPedal(flash, LOADER)
        n, _ = ur.rescue(lambda: sim, LOADER, image, True, self.backups, 1, self.logs.append, sim.clock)
        self.assertEqual(bytes(sim.flash[:len(image)]), image)
        self.assertEqual(bytes(sim.flash[len(image):]), before[len(image):])
        broken = Path(self.tmp.name) / "broken.fwsc"
        raw = bytearray(PACKAGE.read_bytes())
        raw[len(raw) // 2] ^= 1
        broken.write_bytes(raw)
        self.assertRaises(RescueError, ur.load_image, package=broken)


if __name__ == "__main__":
    unittest.main(verbosity=1)
