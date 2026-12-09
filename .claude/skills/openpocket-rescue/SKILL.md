---
name: openpocket-rescue
description: Rescue a Donner Pocket X / M-VAVE BlackBox that restarts in a loop or no longer boots (make rescue, tools/uboot_rescue.py, RESCUE.bat on Windows, over the chip's USB UBOOT boot state). Use when the installer's rescue mode cannot finish, the pedal loops after a bad image, a flash left the app area broken, or a BlackBox V22/V23 shows a black screen and Windows sees no USB device. Covers the safety rules, who runs the write, and the USB_KEY handoff.
---

# Rescue a looping or bricked pedal

The pedal's mask ROM enters the USB boot state ("UBOOT": USB `4C4A:8057`, shown as `WL82 UBOOT1.00`) when it will not boot
from flash, and that ROM cannot be damaged. `tools/uboot_rescue.py` waits for that state, loads JieLi's RAM loader and rewrites
from `0x4000` to the end of the official image. On BlackBox V22/V23 the bootloader runs to `0x5CA0` and the app starts at
`0x6000`; an OpenPocket build that wrote from `0x4000` overwrote that tail, and the ROM can then jump into the tail and never
enumerate. That case needs the USB_KEY handoff in `docs/RESCUE-WINDOWS.md` before this tool can see the pedal. macOS walkthrough
and the first real run: `docs/RESCUE.md`. Windows: `docs/RESCUE-WINDOWS.md` and `RESCUE.bat`.

## When to use it

- The pedal restarts in a loop and the installer page's rescue mode (or `node tools/op.mjs flash`) cannot finish. Try those first:
  they need no root.
- The pedal stays in the boot state (no loop, no sound) after an interrupted flash: the rescue finishes the job.
- Not for Bluetooth or firmware behaviour questions, and not on a pedal that works.

## Rules (read first)

1. **Read-only first.** `make rescue` writes nothing to the flash (the loader goes to RAM only) and saves a backup of the whole flash
   to `~/OpenPocket-rescue`. Read its output before anything else.
2. **The captain runs the write.** `make rescue-write` and every `sudo` command need the captain's password and instruction. An
   agent runs neither: prepare the exact command and give it with the `!` prefix.
3. The write range is only whole 4 KiB sectors in `[0x4000, end of the image)`, and the end is never above `0xFF000`.
   For the classic BlackBox package that is `[0x4000, 0xA3000)`. For official V23 it is `[0x4000, 0x9F000)`, which includes
   the bootloader tail `[0x4000, 0x5CA0)`. Never write the head `[0, 0x4000)` or anything above the image. The tool refuses;
   do not work around it.
4. Never chip erase (`FB02`) and never burn a key (`FC12`). The tool cannot send them; do not add them.
5. Stop on any `REFUSED` (wrong device, chip key not `0x980F`, flash not 1 MiB, head differs from the package, a V22+ image CRC).
   A refusal before the first erase wrote nothing. If the message says a sector reads back differently, that sector was erased;
   rerun the same `--write`, it resumes. Report the message.
6. Keep the first backup. Never commit or publish a backup or a package: they hold the official firmware.
7. After a restore, do not reinstall the Bluetooth test image until the cause of the loop is known.

## Windows

`RESCUE.bat` (administrator Command Prompt, 64-bit Python) is the same tool through SCSI pass-through. No libusb, no Zadig,
no `sudo`. `--package` accepts an official BlackBox V22/V23 `.fwsc` and the write puts the bootloader tail back. On a pedal
that returns to UBOOT by itself, the read-only run still comes first. On a black-screen pedal that only entered UBOOT
through the USB_KEY handoff, that read-only run restarts the chip and it does not come back: check the package with
`pocketx_fw.py info`, then one `--write` (it backs up and checks the head before the first erase). A pedal Windows does
not enumerate at all is not this command yet: `docs/RESCUE-WINDOWS.md`. The agent still does not run `--write`.

## How

```
brew install libusb          # once
make doctor                  # rescue lines: libusb, official package, loader, root
make rescue                  # read-only: INQUIRY, loader to RAM, key, flash id, backup, head check, sectors that differ
make rescue-write            # only on the captain's instruction, after the read-only run passed
```

Options go after `ARGS=` (`make rescue ARGS="--package FILE.fwsc"`; `--image flash.bin`, `--loader FILE`, `--backup-dir DIR`,
`--attempts N`). Plug the pedal straight into the Mac (no hub). Start the command first; it waits for the pedal and starts by
itself the moment it appears (the pedal is in UBOOT about 44 s of every 70 s while it loops). Needs the official BlackBox package
(default `~/Documents/BlackBox (2).fwsc`) and Python 3.

## Reading the result

| Output | Meaning |
| --- | --- |
| `INQUIRY: WL82 UBOOT1.00 1.00` | the right device |
| `loader running: chip key 0x980f, flash id ...  (1024 KiB)` | the checks passed; record the flash id |
| `backup saved: ...dump.bin` | the rollback copy is complete on disk |
| `head [0, 0x4000) matches the image` | the package fits this pedal |
| `N of 160 sectors ... differ` | what a write would do; a rerun after a partial write shows fewer |
| `Read-only run finished, nothing was written` | exit 0, the read-only run is done |
| `Done: N sectors written and verified` | exit 0 after `--write`; power-cycle the pedal |
| `the pedal went away ... waiting for it again` | the window closed; it resumes by itself |
| exit 1 `ERROR` | setup: libusb, `sudo`, missing package; the message names the fix |
| exit 2 `REFUSED` | a safety check stopped it, nothing written |
| `LIBUSB_ERROR_ACCESS` | run with `sudo` (`make rescue` does); if it persists as root, report it |

Save the output of a real run (`make rescue 2>&1 | tee rescue.log`) and add its numbers to `docs/RESCUE.md`.

## Tests

`make rescue-check` runs the tool against a simulated UBOOT pedal (protocol, guards, resume, no hardware); it is part of
`make test`. Hardware behaviour is not covered by any test.
