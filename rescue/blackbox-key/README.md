# BlackBox USB_KEY handoff (XIAO RP2040)

Sends the JieLi mask-ROM key (`0x16EF`, D+ clock, D− data) and then flips a TS3USB221 so the PC owns the pedal's USB
data lines. It does not write flash. Once Windows shows USB `4C4A:8057`, `RESCUE.bat` does the restore.

Wiring, order of operations and what is not yet proven on a BlackBox: [docs/RESCUE-WINDOWS.md](../../docs/RESCUE-WINDOWS.md).

Build (RP2040, not RP2350), from this directory, with the Pico SDK checked out somewhere:

```
cmake -S . -B build -DPICO_SDK_PATH=/path/to/pico-sdk -DPICO_BOARD=seeed_xiao_rp2040
cmake --build build
```

`blackbox-key.uf2` in this directory was built from these sources with pico-sdk 2.1.1 for `seeed_xiao_rp2040` (SHA-256 `105e8376deadef6ce8559d8d7fa3dc59f515d685b5ab21b9601ddfcde284ea2f`). It has not been run on a board. Copy it onto the XIAO in BOOTSEL mode. A serial terminal at 115200 shows `keying`, then `ack`, then `mux=pc`. Rebuilding replaces that file; keep the hash in this note in step with it.
