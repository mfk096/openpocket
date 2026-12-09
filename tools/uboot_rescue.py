#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""uboot_rescue.py - restore the official firmware of an M-VAVE BlackBox from its UBOOT state.

Between crashes a looping pedal sits about 44 s in the JieLi mask-ROM USB boot state (USB 4C4A:8057, "WL82 UBOOT1.00"):
a USB Mass Storage device with vendor SCSI commands. This tool waits for it, loads JieLi's RAM loader (wl82loader.bin)
and rewrites from 0x4000 to the end of the official image. On a BlackBox V22 or V23 that range includes the bootloader
tail [0x4000, 0x5CA0) which an older OpenPocket install overwrote. See docs/RESCUE.md (macOS) and
docs/RESCUE-WINDOWS.md (Windows, and the case where no USB device appears at all).

  tools/uboot_rescue.py                      read-only: steps 1 to 4 below, nothing is ever written to the flash
  tools/uboot_rescue.py --write              the rescue (needs the read-only run to have passed)
  options: --package FILE.fwsc (default ~/Documents/BlackBox (2).fwsc, BlackBox_016; V22 and V23 are accepted)
           --image flash.bin  --extract OUT.bin  --diagnose  --log FILE
           --loader FILE  --backup-dir DIR (default ~/OpenPocket-rescue)  --attempts N (default 10)

macOS: `brew install libusb`, then run with sudo (the mass-storage driver owns the device). Windows: no driver to
install and no libusb; an administrator Command Prompt runs RESCUE.bat, which uses SCSI pass-through. Python 3 and
its standard library only.

Steps, in this order (a rerun starts again at step 1 and resumes: only the sectors that still differ are written):
  1 wait for 4C4A:8057 and start the moment it appears; SCSI INQUIRY must answer WL82 / UBOOT1.00
  2 upload the pinned wl82loader.bin to RAM (SHA-256 checked) and run it; read the chip key (0x980F) and the flash id
  3 back up the whole flash to a file, before anything is written
  4 check that the pedal's flash [0, 0x4000) is the head of the image
  5 --write only: for each 4 KiB sector in [0x4000, end of the image) that differs: erase, write, read back, compare
  6 run-app: the pedal restarts into its firmware
Guards that cannot be switched off: no write outside [0x4000, end of the image) with the end never above 0xFF000; a
whitelist of loader commands (no chip erase FB02, no key burn FC12); the chip key and the flash size must match.
"""
import argparse, ctypes, ctypes.util, hashlib, os, struct, sys, time, urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pocketx_fw
from pocketx_fw import crc16

VID, PID = 0x4C4A, 0x8057
LOADER_URL = ("https://raw.githubusercontent.com/kagaimiq/jl-uboot-tool/"
              "c32b28e7a04f873f526ba929cb1bae9f05442fe9/data/loaderblobs/usb/wl82loader.bin")
LOADER_SHA256 = "d41da6126760c9d66660bcc0cac8d27d221806c5e369a8036921efe68dca5376"
LOADER_SIZE = 24064
LOADER_AT = 0x1C02000
CHIP_KEY = pocketx_fw.CHIPKEY
FLASH_SIZE = 1 << 20
SECTOR = 0x1000
IO = 512
WRITE_FROM = 0x4000
WRITE_LIMIT = 0xFF000

WINDOWS = os.name == "nt"


def as_root():
    """macOS / Linux: running as root (under sudo). Windows has no root; an administrator is is_admin()."""
    return not WINDOWS and hasattr(os, "geteuid") and os.geteuid() == 0


def user_home():
    """The home of the person who typed sudo, not root's. Windows has no pwd module."""
    name = os.environ.get("SUDO_USER")
    if as_root() and name:
        import pwd                      # POSIX only, and only when we are root with SUDO_USER
        return Path(pwd.getpwnam(name).pw_dir)
    return Path.home()


def hand_back(path):
    """Under sudo, give a file or folder we create back to the person who typed it."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if as_root() and uid and gid:
        os.chown(path, int(uid), int(gid))


def make_dir(path):
    missing = [p for p in reversed(path.parents) if not p.exists()] + ([path] if not path.exists() else [])
    path.mkdir(parents=True, exist_ok=True)
    for p in missing:
        hand_back(p)


DEFAULT_PACKAGE = user_home() / "Documents" / "BlackBox (2).fwsc"
DEFAULT_BACKUPS = user_home() / "OpenPocket-rescue"
LOADER_CACHE = ROOT / "build" / "cache" / "wl82loader.bin"

# the commands of the mask ROM and of the RAM loader (kagaimiq/jl-uboot-tool docs, fm1buddy), and the only ones this
# tool can send
WRITE_MEMORY, JUMP = 0xFB06, 0xFB08
READ_KEY, ONLINE_DEVICE, USB_BUFFER, READ_FLASH, RUN_APP = 0xFC09, 0xFC0A, 0xFC14, 0xFD05, 0xFC0C
ERASE_SECTOR, WRITE_FLASH = 0xFB01, 0xFB04
READ_ONLY_OPS = frozenset({WRITE_MEMORY, JUMP, READ_KEY, ONLINE_DEVICE, USB_BUFFER, READ_FLASH, RUN_APP})
WRITE_OPS = frozenset({ERASE_SECTOR, WRITE_FLASH})

# JieLi "CrcDecode" cipher of the chip key answer (key 0xFFFFFFFF); the magic is "孟黎我爱你，玉林" in GB2312
MAGIC = bytes.fromhex("c3cfc0e8ced2b0aec4e3a3acd3f1c1d6")


class RescueError(Exception):
    """Setup problem (no libusb, no access, no image): fix it and rerun."""


class GuardError(Exception):
    """A safety check refused to go on. Nothing more is sent to the pedal."""


class ScsiError(Exception):
    """A command failed; the pedal may be back after a reset."""


class DeviceGone(ScsiError):
    """The pedal left the bus (it rebooted)."""


def cipher(data):
    crc = crc16(b"\xff\xff", 0xFFFF)
    out = bytearray(data)
    for i in range(len(out)):
        crc = crc16(MAGIC[i % 16:i % 16 + 1], crc)
        out[i] ^= crc & 0xFF
    return bytes(out)


@dataclass(frozen=True)
class Window:
    """The only flash range this run may erase or write."""
    lo: int
    hi: int

    @staticmethod
    def for_image(size):
        if size % SECTOR or not WRITE_FROM < size <= WRITE_LIMIT:
            raise GuardError(f"the image is {size:#x} bytes: it must be whole 4 KiB sectors and end in "
                             f"({WRITE_FROM:#x}, {WRITE_LIMIT:#x}]")
        return Window(WRITE_FROM, size)

    def holds(self, addr, n):
        return self.lo <= addr and addr + n <= self.hi


@dataclass
class Chip:
    key: int
    flash_id: int
    size: int
    io: int


class Uboot:
    """The mask ROM / loader protocol over a mass-storage transport: msc.execute(cdb, out, in_len, timeout_ms) -> bytes.
    Without a window nothing can be erased or written."""

    def __init__(self, msc, window=None, clock=time.monotonic):
        self.msc, self.window, self.clock = msc, window, clock

    def _command(self, op, args, out=None, in_len=0, answer=False, tries=3, timeout=2000):
        if op not in READ_ONLY_OPS and not (self.window and op in WRITE_OPS):
            raise GuardError(f"command {op:04X} is not allowed in this run")
        cdb = (op.to_bytes(2, "big") + args).ljust(16, b"\xff")
        err = None
        for _ in range(tries):
            try:
                data = self.msc.execute(cdb, out, 16 if answer else in_len, timeout)
            except DeviceGone:
                raise
            except ScsiError as e:
                err = e
                continue
            if answer and (len(data) != 16 or int.from_bytes(data[:2], "big") != op):
                err = ScsiError(f"command {op:04X}: wrong answer")
                continue
            if not answer and len(data) != in_len:
                err = ScsiError(f"command {op:04X}: {len(data)} of {in_len} bytes")
                continue
            return data[2:] if answer else data
        raise err

    def inquiry(self):
        data = self.msc.execute(b"\x12\x00\x00\x00\x24\x00", None, 36, 1000)
        text = lambda a, b: data[a:b].decode("ascii", "replace").strip()
        return text(8, 16), text(16, 32), text(32, 36)

    def mem_write(self, addr, data):
        if not (LOADER_AT <= addr and addr + len(data) <= LOADER_AT + LOADER_SIZE):
            raise GuardError(f"memory write at {addr:#x}: only the loader's RAM may be written")
        crc = crc16(data)
        self._command(WRITE_MEMORY, struct.pack(">IHB", addr, len(data), 0) + crc.to_bytes(2, "little"), out=data)

    def jump(self):
        try:  # the answer may be lost; the loader runs when READ_KEY answers
            self._command(JUMP, struct.pack(">IH", LOADER_AT, 1), answer=True, tries=1)
        except ScsiError:
            pass

    def chip_key(self):
        a = self._command(READ_KEY, struct.pack(">I", 0xAC6900), answer=True)
        k = cipher(bytes([a[5], a[4]]))
        return k[0] | k[1] << 8

    def online_device(self):
        return int.from_bytes(self._command(ONLINE_DEVICE, b"", answer=True)[2:6], "little")

    def usb_buffer(self):
        return int.from_bytes(self._command(USB_BUFFER, b"", answer=True, tries=2, timeout=1000)[:4], "big")

    keepalive = online_device

    def flash_read(self, addr, n):
        return self._command(READ_FLASH, struct.pack(">IH", addr, n), in_len=n)

    def erase_sector(self, addr):
        if self.window is None or addr % SECTOR or not self.window.holds(addr, SECTOR):
            raise GuardError(f"erase at {addr:#x} refused")
        self._command(ERASE_SECTOR, struct.pack(">I", addr), answer=True, timeout=5000)

    def flash_write(self, addr, data):
        if self.window is None or not data or (addr % SECTOR) + len(data) > SECTOR or not self.window.holds(addr, len(data)):
            raise GuardError(f"write at {addr:#x} refused")
        self._command(WRITE_FLASH, struct.pack(">IHB", addr, len(data), 0) + crc16(data).to_bytes(2, "little"), out=data)

    def run_app(self):
        try:  # it may restart before it answers
            self._command(RUN_APP, struct.pack(">I", 1), answer=True, tries=1, timeout=500)
        except ScsiError:
            pass

    def read_range(self, addr, n, io):
        out = bytearray()
        for a in range(addr, addr + n, io):
            out += self.flash_read(a, min(io, addr + n - a))
        return bytes(out)

    def write_sector(self, addr, data):
        """Erase, write in 512-byte pieces, read back and compare. NOR flash: a failed attempt is simply repeated."""
        for attempt in range(3):
            self.erase_sector(addr)
            for off in range(0, SECTOR, IO):
                self.flash_write(addr + off, data[off:off + IO])
            if self.read_range(addr, SECTOR, IO) == data:
                return
        raise GuardError(f"sector {addr:#x} reads back differently after 3 attempts; that sector was erased. "
                         "Rerun the same --write command: it writes the sectors that still differ. "
                         "This refusal is not a clean stop")


def attach(dev, loader, log):
    """Steps 1 and 2: INQUIRY, loader into RAM, run it, chip key and flash id. Refuses the wrong device, key or size."""
    for _ in range(50):
        try:
            vendor, product, rev = dev.inquiry()
            break
        except DeviceGone:
            raise
        except ScsiError:
            time.sleep(0.2)
    else:
        raise ScsiError("the pedal does not answer INQUIRY")
    log(f"INQUIRY: {vendor} {product} {rev}")
    if vendor != "WL82" or not product.startswith("UBOOT1.00"):
        raise GuardError(f"this is not the WL82 UBOOT1.00 boot state ({vendor!r} {product!r})")
    for off in range(0, len(loader), IO):
        dev.mem_write(LOADER_AT + off, loader[off:off + IO])
    key = None
    for _ in range(3):
        dev.jump()
        try:
            key = dev.chip_key()
            break
        except DeviceGone:
            raise
        except ScsiError:
            pass
    if key is None:
        raise ScsiError("the loader did not start")
    flash_id = dev.online_device()
    size = 1 << (flash_id & 0xFF) if 0x10 <= flash_id & 0xFF <= 0x18 else 0
    log(f"loader running: chip key {key:#06x}, flash id {flash_id:#08x} ({size // 1024} KiB)")
    if key != CHIP_KEY:
        raise GuardError(f"chip key {key:#06x} is not {CHIP_KEY:#06x}: this is not a BlackBox, nothing was written")
    if size != FLASH_SIZE:
        raise GuardError(f"flash id {flash_id:#08x} is not a 1 MiB flash: nothing was written")
    io = IO
    try:  # as big as the loader's USB buffer allows (fm1buddy: two readings of 1 MiB at 512 B took 8 s)
        top = min(dev.usb_buffer(), 0x8000) // IO * IO
    except ScsiError:
        top = IO
    while top > IO:
        try:
            if len(dev.flash_read(0, top)) == top:
                io = top
                break
        except DeviceGone:
            raise
        except ScsiError:
            pass
        top //= 2
    return Chip(key, flash_id, size, io)


def rescue_pass(dev, loader, image, write, save_backup, log):
    """One try at steps 1 to 6 on an open device. Returns the number of sectors that differ (and were written)."""
    chip = attach(dev, loader, log)
    flash = dev.read_range(0, chip.size, chip.io)
    log(f"flash read: {len(flash) // 1024} KiB")
    save_backup(flash)
    dev.keepalive()
    if flash[:WRITE_FROM] != image[:WRITE_FROM]:
        raise GuardError("the flash head [0, 0x4000) is not the image's head: this package belongs to another layout; "
                         "nothing was written")
    log("head [0, 0x4000) matches the image")
    window = dev.window or Window.for_image(len(image))
    todo = [a for a in range(window.lo, window.hi, SECTOR) if flash[a:a + SECTOR] != image[a:a + SECTOR]]
    log(f"{len(todo)} of {(window.hi - window.lo) // SECTOR} sectors in [{window.lo:#x}, {window.hi:#x}) differ")
    if window.hi < 0xA3000:
        log(f"[{window.hi:#x}, 0xA3000) is outside this image and is not written")
    if not write:
        log("read-only: no sector was erased. The pedal restarts when this command ends; a black-screen "
            "unit does not come back to UBOOT on its own (docs/RESCUE-WINDOWS.md)")
    if write:
        for n, addr in enumerate(todo, 1):
            dev.write_sector(addr, image[addr:addr + SECTOR])
            if n % 16 == 0 or n == len(todo):
                log(f"  written {n}/{len(todo)}")
    dev.run_app()
    log("run-app sent: the pedal restarts")
    return len(todo)


def rescue(open_device, loader, image, write, backup_dir, attempts, log, clock=time.monotonic):
    """Run the passes until one completes (each pass is safe to repeat: only differing sectors are written)."""
    saved = []

    def save_backup(flash):
        if saved:
            return
        make_dir(backup_dir)
        path = backup_dir / f"blackbox-{datetime.now():%Y%m%d-%H%M%S}.dump.bin"
        with open(path, "wb") as f:
            f.write(flash)
            f.flush()
            os.fsync(f.fileno())
        hand_back(path)
        if path.stat().st_size != len(flash):
            raise RescueError(f"the backup {path} is incomplete")
        saved.append(path)
        log(f"backup saved: {path}")

    window = Window.for_image(len(image)) if write else None
    for attempt in range(1, attempts + 1):
        msc = open_device()
        try:
            return rescue_pass(Uboot(msc, window, clock), loader, image, write, save_backup, log), saved
        except ScsiError as e:
            log(f"the pedal went away or stopped answering ({e}); waiting for it again ({attempt}/{attempts})")
        finally:
            msc.close()
    raise RescueError(f"gave up after {attempts} tries; rerun the command, it resumes where it stopped")


# ---------------------------------------------------------------- the image and the loader
def load_image(package=None, image=None):
    """flash.bin of the official package (every CRC verified first, V22 and V23 included) or a raw flash image.

    A raw image whose own head is the V22+ layout must pass the app-area CRCs and the bootloader's own CRC.
    The tail [0x4000, 0x5CA0) is inside uboot.boot; a bad byte there would be written over the only copy of it."""
    if image:
        try:
            data = Path(image).read_bytes()
        except OSError as e:
            raise RescueError(f"cannot read {image}: {e.strerror}")
    else:
        path = Path(package or DEFAULT_PACKAGE).expanduser()
        if not path.exists():
            raise RescueError(f"{path} not found: pass --package FILE.fwsc (the official BlackBox package) or --image flash.bin")
        try:
            data, _, checks = pocketx_fw.package_flash(path)
        except OSError as e:
            raise RescueError(f"cannot read {path}: {e.strerror}")
        bad = [k for k, v in checks.items() if not v]
        if bad:
            raise RescueError(f"{path}: CRC check failed ({', '.join(bad)}); not using it")
    check_image(data)
    return data


def tail_unchecked(data, base):
    """Byte offset in [WRITE_FROM, base) that is not 0xFF and not inside a boot file whose data CRC passed.

    uboot.boot and isd_config.ini are the files a V22+ restore writes past the head. A hole between them
    would be programmed with whatever the file happens to hold. Returns (head_file_checks, offset or None)."""
    checks = pocketx_fw.head_file_checks(data)
    names = {"uboot.boot": "uboot.boot data crc", "isd_config.ini": "isd_config.ini data crc"}
    extents = []
    for e in pocketx_fw.head_directory(data):
        key = names.get(e["name"])
        if key and checks.get(key) and 0 <= e["addr"] and e["len"] < 0x100000:
            extents.append((e["addr"], e["addr"] + e["len"]))
    i, limit = WRITE_FROM, min(base, len(data))
    while i < limit:
        nxt = next((b for a, b in extents if a <= i < b), None)
        if nxt is not None:
            i = nxt
            continue
        if data[i] != 0xFF:
            return checks, i
        i += 1
    return checks, None


def check_image(data):
    """Size window, and for a V22+ head the app-area CRCs and the bootloader tail. Returns describe_flash()."""
    info = pocketx_fw.describe_flash(data)
    if info["broken"]:
        raise GuardError("the image head names an app area that does not decrypt; refusing")
    if info["v22"]:
        if not info["uboot_end"] or info["uboot_end"] > len(data):
            raise GuardError("this V22+ image does not cover its own bootloader; refusing")
        if info["uboot_end"] <= WRITE_FROM:
            raise GuardError(f"this V22+ image's uboot.boot ends at {info['uboot_end']:#x}, at or before "
                             f"{WRITE_FROM:#x}; the tail would be written without its CRC; refusing")
        base = info["base"]
        dec = pocketx_fw.flash_decrypt(data, base)
        bad = [k for k, v in pocketx_fw.flash_checks(dec, pocketx_fw.flash_parse(dec, base), base).items() if not v]
        checks, gap = tail_unchecked(data, base)
        bad += [k for k, v in checks.items() if not v]
        if "uboot.boot data crc" not in checks:
            bad.append("uboot.boot data crc missing")
        for e in pocketx_fw.head_directory(data):
            if (e["name"] == "isd_config.ini" and WRITE_FROM <= e["addr"] < base
                    and "isd_config.ini data crc" not in checks):
                bad.append("isd_config.ini data crc missing")
        if gap is not None:
            bad.append(f"byte {gap:#x} is not 0xFF and is not inside a checked boot file")
        if bad:
            raise GuardError("this V22+ image failed its own checks (" + ", ".join(bad)
                             + "); refusing so the bootloader tail is not overwritten")
        if base <= WRITE_FROM:
            raise GuardError(f"V22+ app area at {base:#x} is not past {WRITE_FROM:#x}; refusing")
    Window.for_image(len(data))
    return info


def layout_line(info, size):
    if info["v22"]:
        return (f"V22+ layout: bootloader through {info['uboot_end']:#x}, app at {info['base']:#x}; "
                f"the write restores [{WRITE_FROM:#x}, {size:#x}), including the bootloader tail OpenPocket overwrote")
    return f"classic layout: app area at {info['base']:#x}; the write is [{WRITE_FROM:#x}, {size:#x})"


def get_loader(path=None):
    """The pinned wl82loader.bin: --loader FILE, else the git-ignored cache, else downloaded; SHA-256 checked each time."""
    def checked(blob, where):
        if hashlib.sha256(blob).hexdigest() != LOADER_SHA256 or len(blob) != LOADER_SIZE:
            raise RescueError(f"{where} is not the pinned wl82loader.bin (SHA-256 {LOADER_SHA256}); not using it")
        return blob
    if path:
        try:
            blob = Path(path).read_bytes()
        except OSError as e:
            raise RescueError(f"cannot read {path}: {e.strerror}")
        return checked(blob, path)
    if LOADER_CACHE.exists() and hashlib.sha256(LOADER_CACHE.read_bytes()).hexdigest() == LOADER_SHA256:
        return LOADER_CACHE.read_bytes()
    try:
        with urllib.request.urlopen(LOADER_URL, timeout=30) as r:
            blob = r.read()
    except OSError as e:
        raise RescueError(f"could not download the loader ({e}); download {LOADER_URL} and pass --loader FILE")
    checked(blob, LOADER_URL)
    make_dir(LOADER_CACHE.parent)
    LOADER_CACHE.write_bytes(blob)
    hand_back(LOADER_CACHE)
    return blob


# ---------------------------------------------------------------- USB: libusb through ctypes, Bulk-Only transport
def cbw(tag, cdb, data_len, data_in):
    return struct.pack("<4sIIBBB16s", b"USBC", tag, data_len, 0x80 if data_in else 0, 0, len(cdb), cdb.ljust(16, b"\0"))


def parse_csw(raw, tag):
    sig, rtag, residue, status = struct.unpack("<4sIIB", raw)
    if sig != b"USBS" or rtag != tag:
        raise ScsiError("bad status wrapper")
    return residue, status


def mass_storage_endpoints(config):
    """(interface, bulk in, bulk out) of the Mass Storage / SCSI / Bulk-Only interface in a raw configuration descriptor."""
    iface = None
    eps = {}
    i = 0
    while i + 2 <= len(config) and config[i]:
        kind = config[i + 1]
        if kind == 4:
            iface = config[i + 2] if config[i + 5:i + 8] == bytes([8, 6, 0x50]) else None
        elif kind == 5 and iface is not None and config[i + 3] & 3 == 2:
            eps["in" if config[i + 2] & 0x80 else "out"] = config[i + 2]
        i += config[i]
    if iface is None or len(eps) != 2:
        raise RescueError("no Mass Storage Bulk-Only interface found on the device")
    return iface, eps["in"], eps["out"]


class DevDesc(ctypes.Structure):
    _fields_ = [("bLength", ctypes.c_uint8), ("bDescriptorType", ctypes.c_uint8), ("bcdUSB", ctypes.c_uint16),
                ("bDeviceClass", ctypes.c_uint8), ("bDeviceSubClass", ctypes.c_uint8), ("bDeviceProtocol", ctypes.c_uint8),
                ("bMaxPacketSize0", ctypes.c_uint8), ("idVendor", ctypes.c_uint16), ("idProduct", ctypes.c_uint16),
                ("bcdDevice", ctypes.c_uint16), ("iManufacturer", ctypes.c_uint8), ("iProduct", ctypes.c_uint8),
                ("iSerialNumber", ctypes.c_uint8), ("bNumConfigurations", ctypes.c_uint8)]


E_ACCESS, E_NO_DEVICE, E_BUSY, E_TIMEOUT, E_PIPE, E_NOT_SUPPORTED = -3, -4, -6, -7, -9, -12
SUDO_HINT = ("macOS keeps its mass-storage driver on the pedal and libusb needs root to take the interface: run the "
             "command again with sudo in front of it (docs/RESCUE.md)")
ROOT_HINT = ("macOS did not let go of the pedal even for root. Nothing was sent to it; send this output to whoever helps "
             "you (the other routes are in docs/RESCUE.md)")


class Libusb:
    def __init__(self):
        self.lib = self._load()
        v, p, i, u8, u16 = ctypes.c_void_p, ctypes.POINTER, ctypes.c_int, ctypes.c_uint8, ctypes.c_uint16
        sig = {"libusb_init": ([p(v)], i), "libusb_exit": ([v], None), "libusb_get_device_list": ([v, p(p(v))], ctypes.c_ssize_t),
               "libusb_free_device_list": ([p(v), i], None), "libusb_get_device_descriptor": ([v, p(DevDesc)], i),
               "libusb_open": ([v, p(v)], i), "libusb_close": ([v], None), "libusb_detach_kernel_driver": ([v, i], i),
               "libusb_claim_interface": ([v, i], i), "libusb_release_interface": ([v, i], i),
               "libusb_clear_halt": ([v, u8], i), "libusb_error_name": ([i], ctypes.c_char_p),
               "libusb_control_transfer": ([v, u8, u8, u16, u16, v, u16, ctypes.c_uint], i),
               "libusb_bulk_transfer": ([v, u8, v, i, p(i), ctypes.c_uint], i)}
        for name, (args, res) in sig.items():
            f = getattr(self.lib, name)
            f.argtypes, f.restype = args, res
        self.ctx = ctypes.c_void_p()
        self.check(self.lib.libusb_init(ctypes.byref(self.ctx)), "libusb_init")

    @staticmethod
    def _load():
        for path in [os.environ.get("LIBUSB_PATH"), "/opt/homebrew/lib/libusb-1.0.dylib", "/usr/local/lib/libusb-1.0.dylib"]:
            if path and os.path.exists(path):
                return ctypes.CDLL(path)
        if ctypes.util.find_library("usb-1.0"):
            return ctypes.CDLL(ctypes.util.find_library("usb-1.0"))
        raise RescueError("libusb not found: run `brew install libusb` once (or set LIBUSB_PATH)")

    def name(self, code):
        return self.lib.libusb_error_name(code).decode()

    def check(self, code, what):
        if code < 0:
            raise RescueError(f"{what}: {self.name(code)}")
        return code

    def open_pedal(self):
        """A claimed Bulk-Only transport to the pedal, or None when it is not on the bus (yet)."""
        devs = ctypes.POINTER(ctypes.c_void_p)()
        n = self.lib.libusb_get_device_list(self.ctx, ctypes.byref(devs))
        try:
            for i in range(max(n, 0)):
                desc = DevDesc()
                if self.lib.libusb_get_device_descriptor(devs[i], ctypes.byref(desc)) == 0 and (desc.idVendor, desc.idProduct) == (VID, PID):
                    return self._claim(devs[i])
        finally:
            self.lib.libusb_free_device_list(devs, 1)
        return None

    def _claim(self, dev):
        handle = ctypes.c_void_p()
        code = self.lib.libusb_open(dev, ctypes.byref(handle))
        if code in (E_ACCESS, E_BUSY, E_NOT_SUPPORTED):
            raise RescueError(f"cannot open the pedal ({self.name(code)}). {ROOT_HINT if as_root() else SUDO_HINT}")
        if code < 0:
            return None
        buf = ctypes.create_string_buffer(512)
        got = self.lib.libusb_control_transfer(handle, 0x80, 6, 2 << 8, 0, buf, 512, 1000)
        if got < 9:
            self.lib.libusb_close(handle)
            return None
        iface, ep_in, ep_out = mass_storage_endpoints(buf.raw[:got])
        self.lib.libusb_detach_kernel_driver(handle, iface)  # macOS: root (or an entitlement); other codes are fine here
        code = self.lib.libusb_claim_interface(handle, iface)
        if code in (E_ACCESS, E_BUSY, E_NOT_SUPPORTED):
            self.lib.libusb_close(handle)
            raise RescueError(f"cannot take the interface from macOS ({self.name(code)}). {ROOT_HINT if as_root() else SUDO_HINT}")
        if code < 0:
            self.lib.libusb_close(handle)
            return None
        return LibusbMsc(self, handle, iface, ep_in, ep_out)


class LibusbMsc:
    def __init__(self, usb, handle, iface, ep_in, ep_out):
        self.usb, self.lib, self.handle, self.iface, self.ep_in, self.ep_out = usb, usb.lib, handle, iface, ep_in, ep_out
        self.tag = 0

    def close(self):
        self.lib.libusb_release_interface(self.handle, self.iface)
        self.lib.libusb_close(self.handle)

    def _bulk(self, ep, data, n, timeout):
        buf = ctypes.create_string_buffer(data, n) if data is not None else ctypes.create_string_buffer(n)
        done = ctypes.c_int()
        code = self.lib.libusb_bulk_transfer(self.handle, ep, buf, n, ctypes.byref(done), timeout)
        if code == E_NO_DEVICE:
            raise DeviceGone("the pedal left the bus")
        if code == E_PIPE:
            self.lib.libusb_clear_halt(self.handle, ep)
        if code < 0:
            raise ScsiError(f"USB transfer: {self.usb.name(code)}")
        return buf.raw[:done.value]

    def execute(self, cdb, out, in_len, timeout=2000):
        self.tag += 1
        data_len = len(out) if out is not None else in_len
        self._bulk(self.ep_out, cbw(self.tag, cdb, data_len, out is None and in_len > 0), 31, timeout)
        data = b""
        stalled = False
        try:
            if out is not None:
                self._bulk(self.ep_out, out, len(out), timeout)
            elif in_len:
                data = self._bulk(self.ep_in, None, in_len, timeout)
        except DeviceGone:
            raise
        except ScsiError:
            stalled = True
        try:
            _, status = parse_csw(self._bulk(self.ep_in, None, 13, timeout), self.tag)
        except ScsiError:
            raise ScsiError("no status after the command")
        if status or stalled:
            raise ScsiError("command failed")
        return data


# ---------------------------------------------------------------- Windows: its own mass-storage driver, SCSI pass-through
# Windows keeps its mass-storage driver on the pedal as macOS does, but lets an administrator send any SCSI command
# through it (IOCTL_SCSI_PASS_THROUGH_DIRECT): no libusb, no Zadig, no driver change. kagaimiq/jl-uboot-tool
# (scsiio/win32port.py) reaches these chips the same way. The IOCTL is defined with
# FILE_READ_ACCESS | FILE_WRITE_ACCESS, so a GENERIC_READ handle returns error 5 and the command is not sent.
# The scan therefore asks the bus type on a read-only handle (that IOCTL allows it) and sends INQUIRY only to a
# disk whose bus type is USB, reopened read-write for that one command. Anything else is closed with no SCSI command.
IOCTL_SCSI_PASS_THROUGH_DIRECT = 0x4D014
IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
SCSI_DATA_OUT, SCSI_DATA_IN, SCSI_DATA_NONE = 0, 1, 2
BUS_TYPE_USB = 0x07
# CreateFile / DeviceIoControl errors that mean the pedal left the bus: file or path not found, not ready, no such
# device, device not connected
WIN_GONE = frozenset({2, 3, 21, 433, 1167})
ADMIN_HINT = ("Windows lets only an administrator send these commands to the pedal: open a Command Prompt as "
              "administrator (right-click Start, Terminal (Admin)) and run RESCUE.bat there (docs/RESCUE-WINDOWS.md)")
NO_UBOOT = ("No WL82 UBOOT disk is on this computer (USB 4C4A:8057). Nothing was written. If the screen stays black "
            "and Windows shows no new USB device at all, the mask ROM did not fall back to UBOOT: the V22/V23 "
            "bootloader tail was overwritten and the ROM jumped into it. See docs/RESCUE-WINDOWS.md, the USB_KEY handoff.")


class SPTD(ctypes.Structure):
    """SCSI_PASS_THROUGH_DIRECT (ntddscsi.h). ctypes lays it out as MSVC does: 56 bytes on 64-bit Windows, the
    DataBuffer pointer 8-byte aligned."""
    _fields_ = [("Length", ctypes.c_uint16), ("ScsiStatus", ctypes.c_uint8), ("PathId", ctypes.c_uint8),
                ("TargetId", ctypes.c_uint8), ("Lun", ctypes.c_uint8), ("CdbLength", ctypes.c_uint8),
                ("SenseInfoLength", ctypes.c_uint8), ("DataIn", ctypes.c_uint8), ("DataTransferLength", ctypes.c_uint32),
                ("TimeOutValue", ctypes.c_uint32), ("DataBuffer", ctypes.c_void_p), ("SenseInfoOffset", ctypes.c_uint32),
                ("Cdb", ctypes.c_uint8 * 16)]


class StorageQuery(ctypes.Structure):
    _fields_ = [("PropertyId", ctypes.c_int), ("QueryType", ctypes.c_int), ("AdditionalParameters", ctypes.c_byte * 1)]


class StorageDescriptor(ctypes.Structure):
    """The head of STORAGE_DEVICE_DESCRIPTOR. BusType is the byte at offset 28."""
    _fields_ = [("Version", ctypes.c_uint32), ("Size", ctypes.c_uint32), ("DeviceType", ctypes.c_uint8),
                ("DeviceTypeModifier", ctypes.c_uint8), ("RemovableMedia", ctypes.c_uint8),
                ("CommandQueueing", ctypes.c_uint8), ("VendorIdOffset", ctypes.c_uint32),
                ("ProductIdOffset", ctypes.c_uint32), ("ProductRevisionOffset", ctypes.c_uint32),
                ("SerialNumberOffset", ctypes.c_uint32), ("BusType", ctypes.c_uint8)]


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def require_windows_64bit(pointer_bytes=None):
    """SCSI_PASS_THROUGH_DIRECT carries a pointer, so a 32-bit process and the 64-bit driver disagree on
    its size. Refuse before a handle is opened: a mismatched struct must not be handed to the driver."""
    n = ctypes.sizeof(ctypes.c_void_p) if pointer_bytes is None else pointer_bytes
    if n != 8:
        raise RescueError("64-bit Python is required. A 32-bit Python on 64-bit Windows mis-sizes "
                          "SCSI_PASS_THROUGH_DIRECT, so this tool will not send any command. Install the "
                          "64-bit Python from python.org. Nothing was sent to a disk.")


class Kernel32:
    """The kernel32 calls the transport needs. Each failure carries its Windows error code."""

    GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000

    def __init__(self):
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        v, u32 = ctypes.c_void_p, ctypes.c_uint32
        self.create = k.CreateFileW
        self.create.argtypes, self.create.restype = [ctypes.c_wchar_p, u32, u32, v, u32, u32, v], v
        self.ioctl_ = k.DeviceIoControl
        self.ioctl_.argtypes = [v, u32, v, u32, v, u32, ctypes.POINTER(u32), v]
        self.ioctl_.restype = ctypes.c_int
        self.close_ = k.CloseHandle
        self.close_.argtypes, self.close_.restype = [v], ctypes.c_int

    def open(self, path, write=False):
        """A handle to the disk or volume at path, or OSError(winerror). write=False is GENERIC_READ only."""
        access = self.GENERIC_READ | (self.GENERIC_WRITE if write else 0)
        h = self.create(path, access, 3, None, 3, 0, None)   # share read | write, OPEN_EXISTING
        if h is None or h == ctypes.c_void_p(-1).value:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateFile {path}: Windows error {err}")
        return h

    def ioctl(self, handle, sptd):
        """IOCTL_SCSI_PASS_THROUGH_DIRECT in place on sptd: 0, or the Windows error code."""
        n = ctypes.c_uint32()
        size = ctypes.sizeof(sptd)
        ok = self.ioctl_(handle, IOCTL_SCSI_PASS_THROUGH_DIRECT, ctypes.byref(sptd), size, ctypes.byref(sptd), size,
                         ctypes.byref(n), None)
        return 0 if ok else ctypes.get_last_error() or -1

    def bus_type(self, handle):
        """'usb', 'other', or None when the storage query cannot be answered (the caller then sends INQUIRY)."""
        query = StorageQuery()
        desc = StorageDescriptor()
        n = ctypes.c_uint32()
        ok = self.ioctl_(handle, IOCTL_STORAGE_QUERY_PROPERTY, ctypes.byref(query), ctypes.sizeof(query),
                         ctypes.byref(desc), ctypes.sizeof(desc), ctypes.byref(n), None)
        if not ok or n.value < 29:
            return None
        return "usb" if desc.BusType == BUS_TYPE_USB else "other"

    def close(self, handle):
        self.close_(handle)


class WinScsi:
    """One opened disk or volume: msc.execute(cdb, out, in_len, timeout_ms) -> bytes, as LibusbMsc."""

    def __init__(self, kernel, path, handle=None, write=False):
        self.kernel, self.path = kernel, path
        self.handle = handle if handle is not None else kernel.open(path, write=write)

    def close(self):
        if self.handle is not None:
            self.kernel.close(self.handle)
            self.handle = None

    def execute(self, cdb, out, in_len, timeout=2000):
        s = SPTD()
        s.Length, s.TargetId, s.CdbLength = ctypes.sizeof(SPTD), 1, len(cdb)
        s.Cdb[:len(cdb)] = cdb
        s.TimeOutValue = max(1, -(-timeout // 1000))                # seconds, at least 1
        if out is not None:
            buf = ctypes.create_string_buffer(bytes(out), len(out))
            s.DataIn, s.DataTransferLength = SCSI_DATA_OUT, len(out)
        elif in_len:
            buf = ctypes.create_string_buffer(in_len)
            s.DataIn, s.DataTransferLength = SCSI_DATA_IN, in_len
        else:
            buf = None
            s.DataIn = SCSI_DATA_NONE
        s.DataBuffer = ctypes.cast(buf, ctypes.c_void_p).value if buf is not None else None
        err = self.kernel.ioctl(self.handle, s)
        if err in WIN_GONE:
            raise DeviceGone("the pedal left the bus")
        if err:
            raise ScsiError(f"SCSI pass-through: Windows error {err}")
        if s.ScsiStatus:
            raise ScsiError("command failed")
        return buf.raw[:s.DataTransferLength] if out is None and in_len else b""


class WinDisks:
    """Finds the pedal: the USB disk that answers INQUIRY as WL82 UBOOT1.00.

    A disk whose bus type is not USB is opened read-only, asked nothing, and closed. A USB disk is reopened
    read-write for INQUIRY only (the pass-through IOCTL requires it) and closed again. The pedal is then
    opened read-write for the session: Windows will not carry even a read on a read-only handle."""
    POLL = 0.25
    PATHS = ([rf"\\.\PhysicalDrive{i}" for i in range(32)] + [rf"\\.\{c}:" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
             + [rf"\\.\HarddiskVolume{i}" for i in range(1, 64)])

    def __init__(self, kernel=None):
        if kernel is None:
            require_windows_64bit()
            if not is_admin():
                raise RescueError(ADMIN_HINT)
            kernel = Kernel32()
        self.kernel = kernel

    def _scan(self):
        """(path, vendor, product, revision) for every disk we could ask, and the path of the pedal or None.

        vendor is None when the disk was not sent INQUIRY. Every handle this opens is closed before it returns."""
        found = []
        pedal = None
        for path in self.PATHS:
            try:
                handle = self.kernel.open(path, write=False)
            except OSError:
                continue
            try:
                usb = self.kernel.bus_type(handle) == "usb"
            finally:
                self.kernel.close(handle)
            if not usb:
                found.append((path, None, None, None))
                continue
            try:
                handle = self.kernel.open(path, write=True)
            except OSError:
                found.append((path, "?", "?", "?"))
                continue
            msc = WinScsi(self.kernel, path, handle)
            try:
                try:
                    vendor, product, rev = Uboot(msc).inquiry()
                except ScsiError:
                    found.append((path, "?", "?", "?"))
                    continue
                found.append((path, vendor, product, rev))
                if pedal is None and vendor == "WL82" and product.startswith("UBOOT1.00"):
                    pedal = path
            finally:
                msc.close()
        return found, pedal

    def open_pedal(self):
        """The pedal's disk, opened read-write, or None when it is not there (yet)."""
        _, path = self._scan()
        if path is None:
            return None
        try:
            return WinScsi(self.kernel, path, self.kernel.open(path, write=True))
        except OSError as e:
            # The probe already saw UBOOT. Access denied is not "the pedal left": say so instead of waiting forever.
            if getattr(e, "winerror", None) == 5 or e.errno == 5:
                raise RescueError(f"{ADMIN_HINT} ({path})")
            return None


def wait_for_pedal(usb, log):
    """Poll until the pedal is on the bus; claim it at once (the UBOOT window is only about 44 s)."""
    announced = False
    while True:
        msc = usb.open_pedal()
        if msc:
            return msc
        if not announced:
            where = "this computer" if WINDOWS else "this Mac"
            extra = " If Windows offers to format a drive, click Cancel." if WINDOWS else ""
            log(f"waiting for the pedal in its UBOOT state (USB 4C4A:8057; plug it straight into {where}).{extra}")
            if WINDOWS:
                log(NO_UBOOT)
            announced = True
        time.sleep(usb.POLL if hasattr(usb, "POLL") else 0.05)


def transport():
    """This computer's way to the pedal: Windows' own driver through SCSI pass-through, else libusb."""
    return WinDisks() if WINDOWS else Libusb()


def check(a):
    """Prerequisites, one line each, for `op.mjs doctor`; exit 1 only when the tool cannot run at all."""
    bad = 0
    if WINDOWS:
        print("ok   Windows: no driver to install (Windows' own mass-storage driver, SCSI pass-through)")
    else:
        try:
            Libusb()
            print("ok   libusb found")
        except RescueError as e:
            print(f"FAIL {e}")
            bad = 1
    package = Path(a.package or DEFAULT_PACKAGE).expanduser()
    print(f"ok   official package {package}" if a.image or package.exists() else
          f"note official package not found at {package}: pass --package FILE.fwsc (the BlackBox package from M-VAVE)")
    print("ok   wl82loader.bin cached" if LOADER_CACHE.exists() else "note wl82loader.bin is downloaded on the first run (SHA-256 checked)")
    if WINDOWS and not is_admin():
        print("note the rescue needs an administrator: run RESCUE.bat from a Command Prompt opened as administrator")
    elif not WINDOWS and not as_root():
        print("note the rescue needs root to take the pedal from macOS's mass-storage driver: `make rescue` asks for your password (sudo)")
    return bad


def diagnose(kernel=None, out=print):
    """List what this Windows machine can see. Nothing is written. On any other OS, point at the right document."""
    if not WINDOWS and kernel is None:
        out("diagnose: this computer is not Windows. The rescue here uses libusb (docs/RESCUE.md).")
        out("A BlackBox that never enumerates on Windows needs docs/RESCUE-WINDOWS.md (USB_KEY handoff).")
        return 0
    try:
        disks = WinDisks(kernel)
    except RescueError as e:
        out(f"FAIL {e}")
        return 1
    found, pedal = disks._scan()
    out(f"administrator: {'yes' if kernel is not None or is_admin() else 'no'}")
    if not found:
        out(NO_UBOOT)
        return 2
    for path, vendor, product, rev in found:
        if vendor is None:
            out(f"skip {path}: not a USB disk")
        else:
            mark = "  <-- the pedal" if path == pedal else ""
            out(f"INQUIRY {path}: {vendor} {product} {rev}{mark}")
    if pedal is None:
        out(NO_UBOOT)
        return 2
    out("The pedal is in UBOOT. A read-only rescue can run now (RESCUE.bat --package FILE.fwsc).")
    return 0


def _logger(path):
    fh = open(path, "a", encoding="utf-8") if path else None
    t0 = [time.monotonic()]

    def log(m):
        line = f"[{time.monotonic() - t0[0]:6.1f}s] {m}"
        print(line, flush=True)
        if fh:
            fh.write(line + "\n")
            fh.flush()

    def reset():
        t0[0] = time.monotonic()

    return log, reset, fh


def main(argv=None):
    ap = argparse.ArgumentParser(description="Restore the official firmware of a BlackBox from its UBOOT state.")
    ap.add_argument("--check", action="store_true", help="only check the prerequisites and exit")
    ap.add_argument("--diagnose", action="store_true", help="list USB disks and say whether UBOOT is present; writes nothing")
    ap.add_argument("--write", action="store_true", help="really write the flash (default: read-only, steps 1 to 4)")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--package", help="official .fwsc package (default ~/Documents/BlackBox (2).fwsc); V22 and V23 are accepted")
    src.add_argument("--image", help="raw flash image (flash.bin) instead of a package")
    ap.add_argument("--extract", help="write the raw flash image to this file and exit; nothing is sent to the pedal")
    ap.add_argument("--loader", help="wl82loader.bin (default: download once into build/cache/)")
    ap.add_argument("--backup-dir", default=str(DEFAULT_BACKUPS), help="where the flash backup goes (default ~/OpenPocket-rescue)")
    ap.add_argument("--attempts", type=int, default=10, help="UBOOT windows to try before giving up (default 10)")
    ap.add_argument("--log", help="also append every line to this file")
    a = ap.parse_args(argv)
    if a.check:
        return check(a)
    if a.diagnose:
        log, _, fh = _logger(a.log)
        try:
            return diagnose(out=log)
        finally:
            if fh:
                fh.close()

    log, reset, fh = _logger(a.log)
    try:
        try:
            image = load_image(a.package, a.image)
            info = pocketx_fw.describe_flash(image)
            if a.extract:
                Path(a.extract).write_bytes(image)
                log(f"extracted {a.extract}: {len(image):#x} bytes, sha256 {hashlib.sha256(image).hexdigest()}")
                log(layout_line(info, len(image)))
                log("nothing was sent to the pedal")
                return 0
            loader = get_loader(a.loader)
            log(f"image {len(image):#x} bytes, sha256 {hashlib.sha256(image).hexdigest()[:16]}, "
                f"loader {LOADER_SHA256[:8]}... verified; "
                + ("WRITE mode" if a.write else "read-only mode: nothing will be written"))
            log(layout_line(info, len(image)))
            usb = transport()

            def open_device():
                msc = wait_for_pedal(usb, log)
                reset()
                log("pedal found")
                return msc

            n, saved = rescue(open_device, loader, image, a.write, Path(a.backup_dir).expanduser(), a.attempts, log)
        except GuardError as e:
            print(f"\nREFUSED: {e}", file=sys.stderr)
            return 2
        except RescueError as e:
            print(f"\nERROR: {e}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\nstopped; rerunning resumes where it stopped", file=sys.stderr)
            return 130
        if a.write:
            print(f"\nDone: {n} sectors written and verified. Power-cycle the pedal. Backup: {saved[0]}")
        else:
            print(f"\nRead-only run finished, nothing was written. {n} sectors differ from the image. Backup: {saved[0]}")
        return 0
    finally:
        if fh:
            fh.close()


if __name__ == "__main__":
    sys.exit(main())
