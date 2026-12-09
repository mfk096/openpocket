#!/usr/bin/env python3
"""pocketx_fw.py - unpack / verify / repack JieLi AC791N .fwsc packages
(Donner Pocket X, M-VAVE / Sinco ANN BlackBox; same format as the M-VAVE FM-1).

  pocketx_fw.py info    PKG.fwsc
  pocketx_fw.py unpack  PKG.fwsc OUTDIR
  pocketx_fw.py pack    OUTDIR NEW.fwsc [--tag PocketX_016]
  pocketx_fw.py extract PKG.fwsc flash.bin

`unpack` writes every package entry, the decrypted flash image (flash_dec.bin),
the decrypted app (app.bin), cfg_tool.bin and a manifest. Edit app.bin in place
(same size: patches, strings, tables) and run `pack`: only the 32-byte flash
blocks you changed are re-encrypted, then every CRC is rebuilt
(app.bin data CRC, its JLFS entry CRC, app_area_head CRC, flash.bin CRC in the
UFW list, list CRC, header CRC) and the 20 identity markers are re-encoded.
`pack` on an untouched unpack reproduces the original file byte for byte.

Format (all CRCs are CRC16 poly 0x1021 init 0, JieLi "ENC" = 16-bit LFSR XOR):
  .fwsc   = logical UFW image with one marker byte after each of the first 20
            0x2F-byte blocks (marker = identity char + index + 1, 0x7D = unused)
  UFW     = 0x40 header (ENC 0xFFFF): hdr_crc=crc(hdr[2:0x40]), list_crc,
            total, count, "AC791N"; then count x 0x50 entries (each ENC 0xFFFF,
            list_crc = crc of the encrypted entries); flash.bin, info.log,
            isd_config.ini, ota.bin (usb_hid_ota.bin loader), script.ver,
            blimit.bin, tail.bin
  flash   = [0,0x4000) head: flash header + JLFS (ENC 0xFFFF per 32 B), SPL
            uboot.boot, isd_config blob (chip key 0x980F)
            Classic (through BlackBox V21, Pocket X): app area at 0x4000.
            BlackBox V22/V23: uboot.boot runs to 0x5CA0, isd_config at 0x5CA0,
            app area at 0x6000. SFC starts at the app area, key 0x980F ^ (rel>>2).
            app_area_head (dcrc = crc(area[0x20:len])), app.bin, cfg_tool.bin,
            VM / PRCT / BTIF / USR region descriptors
"""
import argparse, hashlib, json, os, struct, sys
from pathlib import Path

CHIPKEY = 0x980F
NSLOT = 20
UNUSED = 0x7D


def enc(data, key=0xFFFF):
    out = bytearray(data)
    for i in range(len(out)):
        out[i] ^= key & 0xFF
        key = ((key << 1) ^ (0x1021 if key & 0x8000 else 0)) & 0xFFFF
    return bytes(out)


_T = []
for _i in range(256):
    _c = _i << 8
    for _ in range(8):
        _c = ((_c << 1) ^ 0x1021) if _c & 0x8000 else (_c << 1)
    _T.append(_c & 0xFFFF)


def crc16(data, crc=0):
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ _T[((crc >> 8) ^ b) & 0xFF]
    return crc


def sfc_block(blk, rel, key=CHIPKEY):
    return enc(blk, (key ^ (rel >> 2)) & 0xFFFF)


def sfc(data, base_rel, key=CHIPKEY):
    return b"".join(sfc_block(data[i:i + 32], base_rel + i, key) for i in range(0, len(data), 32))


# ---------------------------------------------------------------- .fwsc layer
def fwsc_to_logical(raw):
    tag = ""
    L = bytearray()
    for i in range(NSLOT):
        L += raw[i * 0x30:i * 0x30 + 0x2F]
        m = raw[i * 0x30 + 0x2F]
        if m != UNUSED:
            tag += chr((m - i - 1) & 0xFF)
    return bytes(L + raw[NSLOT * 0x30:]), tag


def logical_to_fwsc(L, tag):
    if len(tag) > NSLOT or any((ord(c) + i + 1) & 0xFF == UNUSED for i, c in enumerate(tag)):
        raise SystemExit(f"tag {tag!r}: max 20 chars, none encoding to 0x7D")
    raw = bytearray()
    for i in range(NSLOT):
        m = (ord(tag[i]) + i + 1) & 0xFF if i < len(tag) else UNUSED
        raw += L[i * 0x2F:(i + 1) * 0x2F] + bytes([m])
    return bytes(raw + L[NSLOT * 0x2F:])


# ---------------------------------------------------------------- UFW layer
def ufw_parse(L):
    hdr = enc(L[:0x40])
    hcrc, lcrc, total, count = struct.unpack_from("<HHIH", hdr)
    ents = []
    for i in range(count):
        o = 0x40 + i * 0x50
        e = enc(L[o:o + 0x50])
        typ, idx, crc, _r, off, ln, alloc = struct.unpack_from("<HHHHIII", e)
        name = e[0x40:0x50].split(b"\0")[0].decode()
        ents.append(dict(i=i, type=typ, idx=idx, crc=crc, off=off, len=ln, alloc=alloc, name=name, raw=e))
    return dict(hdr=hdr, hcrc=hcrc, lcrc=lcrc, total=total, count=count, ents=ents)


def ufw_checks(L, u):
    lst = L[0x40:0x40 + u["count"] * 0x50]
    return {"ufw header crc": crc16(u["hdr"][2:0x40]) == u["hcrc"],
            "ufw list crc": crc16(lst) == u["lcrc"]}


# ---------------------------------------------------------------- flash layer
# Two layouts share this format. Through BlackBox V21 / Pocket X the app area
# (app_area_head) is at 0x4000 and SFC starts there. BlackBox V22 and V23 keep a
# longer uboot.boot, [0xA0, 0x5CA0), isd_config at 0x5CA0 and app_area_head at
# 0x6000; SFC starts at 0x6000 with relative offset 0. The bytes [0x4000, 0x6000)
# are the tail of that bootloader, in the clear, not an app area.
CLASSIC_APP = 0x4000
V22_APP = 0x6000


def jlfs_entry(dec, o):
    e = dec[o:o + 32]
    hc, dc, addr, ln, attr, rs, idx = struct.unpack_from("<HHIIBBH", e)
    name = e[16:32].split(b"\0")[0].split(b"\xff")[0]
    return dict(o=o, hcrc=hc, dcrc=dc, addr=addr, len=ln, attr=attr, name=name.decode("latin1"),
                hdr_ok=crc16(e[2:32]) == hc, idx=idx)


def head_directory(flash):
    """JLFS entries in the flash head. Each is 32 bytes at 0x20, 0x40, ... ciphered with ENC 0xFFFF.
    Stops at the first entry whose header CRC fails, or at the last entry (non-zero index)."""
    ents = []
    for o in range(0x20, 0x400, 32):
        if o + 32 > len(flash):
            break
        e = jlfs_entry(enc(flash[o:o + 32]), 0)
        e["o"] = o
        if not e["hdr_ok"] or not e["name"] or not e["name"].isprintable():
            break
        ents.append(e)
        if e["idx"]:
            break
    return ents


def _app_head_block(flash, base):
    """True when the 32 bytes at base, SFC-decrypted as the first block of an app area, are app_area_head."""
    if base < 0 or base % 32 or base + 32 > len(flash):
        return False
    e = jlfs_entry(sfc_block(flash[base:base + 32], 0), 0)
    return e["hdr_ok"] and e["name"] == "app_area_head"


def app_base(flash):
    """Where the app area starts in a raw flash image. 0x6000 for a V22+ head, else 0x4000."""
    for e in head_directory(flash):
        if e["name"] == "app_dir_head" and _app_head_block(flash, e["addr"]):
            return e["addr"]
    if _app_head_block(flash, CLASSIC_APP):
        return CLASSIC_APP
    return CLASSIC_APP


def decrypted_app_base(dec):
    """app_area_head offset in an image flash_decrypt already produced."""
    for base in (CLASSIC_APP, V22_APP):
        if base + 32 <= len(dec):
            e = jlfs_entry(dec, base)
            if e["hdr_ok"] and e["name"] == "app_area_head":
                return base
    return CLASSIC_APP


def bankcb_ok(blob, dcrc):
    """A JieLi single-bank boot file: the 16-byte header and the payload are each ENC 0xFFFF from their own start.

    The JLFS data CRC is the CRC16 of the deciphered header and payload together (the check in ota.c). A V22/V23
    uboot.boot is this container and runs past 0x4000, so the raw bytes do not match the entry CRC."""
    if len(blob) < 16 + 0x50:
        return False
    hdr = enc(blob[:16])
    if crc16(hdr[:14]) != int.from_bytes(hdr[14:16], "little"):
        return False
    if int.from_bytes(hdr[0:2], "little") != 1:
        return False
    if int.from_bytes(hdr[2:4], "little") + 16 != len(blob):
        return False
    if int.from_bytes(hdr[4:8], "little") != 0x01C02000 or int.from_bytes(hdr[8:12], "little") != 16:
        return False
    payload = enc(blob[16:])
    if crc16(payload) != int.from_bytes(hdr[12:14], "little"):
        return False
    return crc16(hdr + payload) == dcrc


def head_file_checks(flash):
    """CRCs of the head files a V22+ restore writes past 0x4000. {name: ok}.

    uboot.boot is a ciphered bank, so its data CRC is bankcb_ok. isd_config.ini is stored in the clear."""
    res = {}
    for e in head_directory(flash):
        end = e["addr"] + e["len"]
        inside = e["len"] < 0x100000 and 0 <= e["addr"] and end <= len(flash)
        if e["name"] == "uboot.boot":
            res["uboot.boot data crc"] = inside and bankcb_ok(flash[e["addr"]:end], e["dcrc"])
        elif e["name"] == "isd_config.ini" and e["dcrc"] != 0xFFFF:
            res["isd_config.ini data crc"] = inside and crc16(flash[e["addr"]:end]) == e["dcrc"]
    return res


def describe_flash(flash):
    """Layout facts the rescue uses. v22 means the bootloader crosses 0x4000 and the app is not at 0x4000.
    broken means the head claims a non-classic app area that does not decrypt as app_area_head."""
    ents = head_directory(flash)
    uboot = next((e for e in ents if e["name"] == "uboot.boot"), None)
    app = next((e for e in ents if e["name"] == "app_dir_head"), None)
    uboot_end = uboot["addr"] + uboot["len"] if uboot else None
    confirmed = bool(app and _app_head_block(flash, app["addr"]))
    broken = bool(app and app["addr"] not in (0, CLASSIC_APP) and not confirmed)
    base = app["addr"] if confirmed else (app["addr"] if broken else app_base(flash))
    # Any app area that is not at 0x4000 is the V22+ case: the rescue must check it before it
    # overwrites the bootloader tail that lives in [0x4000, base).
    v22 = broken or base != CLASSIC_APP
    return {"base": base, "uboot_end": uboot_end, "v22": v22, "broken": broken}


def flash_decrypt(flash, base=None):
    if base is None:
        base = app_base(flash)
    return flash[:base] + sfc(flash[base:], 0)


def flash_parse(dec, base=None):
    if base is None:
        base = decrypted_app_base(dec)
    head = jlfs_entry(dec, base)
    ents = [head]
    o = base + 32
    while o + 32 <= len(dec) and o < base + 0x120:
        e = jlfs_entry(dec, o)
        if not e["hdr_ok"] or not e["name"] or not e["name"].isprintable():
            break
        ents.append(e)
        o += 32
    return ents


def flash_checks(dec, ents, base=None):
    if base is None:
        base = decrypted_app_base(dec)
    res = {}
    head = ents[0]
    res["app_area_head entry crc"] = head["hdr_ok"]
    end = base + head["len"] if head["len"] < 0x1000000 else len(dec) + 1
    res["app_area_head data crc"] = end <= len(dec) and crc16(dec[base + 0x20:end]) == head["dcrc"]
    for e in ents[1:]:
        res[f"{e['name']} entry crc"] = e["hdr_ok"]
        if e["dcrc"] != 0xFFFF and e["len"] < 0x1000000:
            start = base + e["addr"]
            stop = start + e["len"]
            # Region descriptors (VM, and anything past this file) are not in flash.bin. Only a range
            # that sits entirely inside the image is a CRC this package can fail.
            if 0 <= start and stop <= len(dec):
                res[f"{e['name']} data crc"] = crc16(dec[start:stop]) == e["dcrc"]
    return res


# ---------------------------------------------------------------- commands
def load(path):
    raw = Path(path).read_bytes()
    L, tag = fwsc_to_logical(raw)
    u = ufw_parse(L)
    return raw, L, tag, u


def package_flash(path):
    """(flash.bin bytes, identity tag, {check: ok}) of a .fwsc. The checks include a V22+ app area."""
    raw, L, tag, u = load(path)
    return flash_from_ufw(L, u), tag, package_checks(L, u)


def flash_from_ufw(L, u):
    entry = next((e for e in u["ents"] if e["name"] == "flash.bin"), None)
    if entry is None:
        return b""
    return L[entry["off"]:entry["off"] + entry["len"]]


def package_checks(L, u):
    """Every CRC of a package (UFW header and list, flash.bin and its JLFS entries, ota.bin, tail.bin) as {name: ok}.

    V22+ flash.bin is checked at its real app base (0x6000), not at 0x4000. A region that lives past the end of
    flash.bin (V23's VM starts at 0x9F000, where the file ends) is not a failed check."""
    ok = ufw_checks(L, u)
    for e in u["ents"]:
        d = L[e["off"]:e["off"] + e["len"]]
        if e["name"] == "flash.bin":
            ok["flash.bin crc"] = crc16(d) == e["crc"] and len(d) > 0
            base = app_base(d)
            dec = flash_decrypt(d, base)
            ok.update(flash_checks(dec, flash_parse(dec, base), base))
            # The file CRC above covers every byte, including a V22+ bootloader tail. These two
            # name the tail itself, so `info` shows a bootloader failure instead of only "flash.bin crc".
            if describe_flash(d)["v22"]:
                ok.update(head_file_checks(d))
        if e["name"] in ("ota.bin", "tail.bin"):
            ok[f"{e['name']} crc"] = crc16(d) == e["crc"]
    return ok


def cmd_info(a):
    raw, L, tag, u = load(a.pkg)
    print(f"{a.pkg}: {len(raw)} B, identity {tag!r}, sha256 {hashlib.sha256(raw).hexdigest()[:16]}")
    print(f"UFW: chip {u['hdr'][16:22].decode()}, total {u['total']:#x}, {u['count']} entries")
    for e in u["ents"]:
        d = L[e["off"]:e["off"] + e["len"]]
        print(f"  {e['name']:15s} type {e['type']:#06x} off {e['off']:#08x} len {e['len']:#08x} crc {e['crc']:04x}")
        if e["name"] == "flash.bin":
            base = app_base(d)
            dec = flash_decrypt(d, base)
            layout = describe_flash(d)
            if layout["v22"]:
                print(f"      layout V22+: uboot through {layout['uboot_end']:#x}, app area at {base:#x}")
            else:
                print(f"      layout classic: app area at {base:#x}")
            fe = flash_parse(dec, base)
            for f in fe:
                print(f"      {f['name']:15s} addr {f['addr']:#010x} len {f['len']:#08x} attr {f['attr']:#04x}")
            app = next(f for f in fe if f["name"] == "app.bin")
            a_ = dec[base + app["addr"]:base + app["addr"] + app["len"]]
            import re
            ver = [m.group().decode() for m in re.finditer(rb"[A-Za-z]+X?_\d{3}\b", a_)][:3]
            print(f"      app version strings: {ver}")
        if e["name"] == "script.ver":
            print(f"      -> {sfc(d, e['off']).decode('latin1')!r}")
    ok = package_checks(L, u)
    bad = [k for k, v in ok.items() if not v]
    for k, v in ok.items():
        print(f"  [{'OK' if v else 'FAIL'}] {k}")
    print("ALL CHECKS PASS" if not bad else f"{len(bad)} CHECK(S) FAILED")
    return 0 if not bad else 1


def cmd_unpack(a):
    raw, L, tag, u = load(a.pkg)
    out = Path(a.outdir)
    (out / "entries").mkdir(parents=True, exist_ok=True)
    man = dict(source=os.path.basename(a.pkg), sha256=hashlib.sha256(raw).hexdigest(), tag=tag, entries=[])
    for e in u["ents"]:
        d = L[e["off"]:e["off"] + e["len"]]
        (out / "entries" / e["name"]).write_bytes(d)
        man["entries"].append({k: e[k] for k in ("i", "type", "idx", "crc", "off", "len", "alloc", "name")})
        if e["name"] in ("isd_config.ini", "script.ver", "blimit.bin"):
            (out / (e["name"] + ".dec")).write_bytes(sfc(d, e["off"]))
        if e["name"] == "flash.bin":
            base = app_base(d)
            dec = flash_decrypt(d, base)
            (out / "flash_dec.bin").write_bytes(dec)
            fe = flash_parse(dec, base)
            man["jlfs"] = fe
            man["app_base"] = base
            for f in fe[1:]:
                if f["dcrc"] != 0xFFFF:
                    start, stop = base + f["addr"], base + f["addr"] + f["len"]
                    if 0 <= start and stop <= len(dec):
                        (out / f["name"]).write_bytes(dec[start:stop])
    (out / "logical.bin").write_bytes(L)
    (out / "manifest.json").write_text(json.dumps(man, indent=1))
    print(f"unpacked {a.pkg} ({tag}) to {out}/  -> edit {out}/app.bin, then: pack {out} NEW.fwsc")


def cmd_pack(a):
    src = Path(a.outdir)
    man = json.loads((src / "manifest.json").read_text())
    L = bytearray((src / "logical.bin").read_bytes())
    u = ufw_parse(L)
    fe_ent = next(e for e in u["ents"] if e["name"] == "flash.bin")
    flash = bytearray(L[fe_ent["off"]:fe_ent["off"] + fe_ent["len"]])
    if app_base(bytes(flash)) != CLASSIC_APP:
        raise SystemExit("pack only rebuilds a classic app area at 0x4000 (a V22+ package is restored as-is, not repacked)")
    dec_orig = flash_decrypt(bytes(flash))
    dec = bytearray(dec_orig)
    changed = []
    for f in man["jlfs"][1:]:
        p = src / f["name"]
        if f["dcrc"] == 0xFFFF or not p.exists():
            continue
        new = p.read_bytes()
        if len(new) != f["len"]:
            raise SystemExit(f"{f['name']}: {len(new)} B, must stay {f['len']} B (same-size edits only)")
        lo = 0x4000 + f["addr"]
        if new != dec[lo:lo + f["len"]]:
            changed.append(f["name"])
            dec[lo:lo + f["len"]] = new
            # data crc -> entry, entry crc
            o = f["o"]
            struct.pack_into("<H", dec, o + 2, crc16(new))
            struct.pack_into("<H", dec, o, crc16(dec[o + 2:o + 32]))
    if changed:
        # app_area_head data crc, then its entry crc
        hl = struct.unpack_from("<I", dec, 0x4008)[0]
        struct.pack_into("<H", dec, 0x4002, crc16(dec[0x4020:0x4000 + hl]))
        struct.pack_into("<H", dec, 0x4000, crc16(dec[0x4002:0x4020]))
        nblk = 0
        for o in range(0x4000, len(dec), 32):
            if dec[o:o + 32] != dec_orig[o:o + 32]:
                flash[o:o + 32] = sfc_block(dec[o:o + 32], o - 0x4000)
                nblk += 1
        print(f"changed: {', '.join(changed)}; {nblk} flash blocks re-encrypted")
    else:
        print("no change in the app area")
    L[fe_ent["off"]:fe_ent["off"] + fe_ent["len"]] = flash
    # flash.bin crc in its UFW entry, re-encrypt entry, list crc, header crc
    e = bytearray(fe_ent["raw"])
    struct.pack_into("<H", e, 4, crc16(flash))
    L[0x40 + fe_ent["i"] * 0x50:0x40 + (fe_ent["i"] + 1) * 0x50] = enc(e)
    hdr = bytearray(u["hdr"])
    struct.pack_into("<H", hdr, 2, crc16(L[0x40:0x40 + u["count"] * 0x50]))
    struct.pack_into("<H", hdr, 0, crc16(hdr[2:0x40]))
    L[0:0x40] = enc(hdr)
    tag = a.tag if a.tag is not None else man["tag"]
    out = logical_to_fwsc(bytes(L), tag)
    Path(a.out).write_bytes(out)
    same = hashlib.sha256(out).hexdigest() == man["sha256"]
    print(f"wrote {a.out}: {len(out)} B, identity {tag!r}" + ("  (identical to the original)" if same else ""))


def cmd_extract(a):
    """Write the raw flash.bin from a package. V22 and V23 pass the same checks as `info`."""
    data, tag, checks = package_flash(a.pkg)
    bad = [k for k, v in checks.items() if not v]
    if bad:
        print(f"{a.pkg}: CRC check failed ({', '.join(bad)})")
        return 1
    Path(a.out).write_bytes(data)
    layout = describe_flash(data)
    where = (f"V22+: uboot through {layout['uboot_end']:#x}, app at {layout['base']:#x}" if layout["v22"]
             else f"classic app at {layout['base']:#x}")
    print(f"wrote {a.out}: {len(data):#x} bytes, identity {tag!r}, {where}")
    print(f"sha256 {hashlib.sha256(data).hexdigest()}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("info"); p.add_argument("pkg"); p.set_defaults(f=cmd_info)
    p = sp.add_parser("unpack"); p.add_argument("pkg"); p.add_argument("outdir"); p.set_defaults(f=cmd_unpack)
    p = sp.add_parser("pack"); p.add_argument("outdir"); p.add_argument("out"); p.add_argument("--tag")
    p.set_defaults(f=cmd_pack)
    p = sp.add_parser("extract", help="write the raw flash.bin (V22 and V23 included)")
    p.add_argument("pkg"); p.add_argument("out"); p.set_defaults(f=cmd_extract)
    a = ap.parse_args()
    sys.exit(a.f(a) or 0)


if __name__ == "__main__":
    main()
