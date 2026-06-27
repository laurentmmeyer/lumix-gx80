#!/usr/bin/env python3
"""Set each file's modified-time to its capture date.

Photos (JPG/JPEG) use the EXIF DateTimeOriginal tag; videos (MP4/MOV) use the
QuickTime mvhd atom. Stdlib only, both parsers read straight from the file.

Usage:  python3 set_capture_mtime.py DIR
        python3 set_capture_mtime.py DIR --dry-run
        python3 set_capture_mtime.py --selftest
"""

import argparse, calendar, os, struct, sys, time


def exif_datetime(path):
    """Return EXIF 'YYYY:MM:DD HH:MM:SS' string, or None."""
    with open(path, "rb") as f:
        data = f.read(256 * 1024)  # EXIF lives in the first APP1 segment
    return _parse_jpeg(data)


def _parse_jpeg(data):
    if data[:2] != b"\xff\xd8":  # not a JPEG
        return None
    i = 2
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
        seg = data[i + 4:i + 2 + seglen]
        if marker == 0xE1 and seg[:6] == b"Exif\x00\x00":
            return _parse_tiff(seg[6:])
        if marker in (0xDA, 0xD9):  # start of scan / end — no EXIF
            break
        i += 2 + seglen
    return None


def _parse_tiff(t):
    if t[:2] == b"II":
        en = "<"
    elif t[:2] == b"MM":
        en = ">"
    else:
        return None
    u16 = lambda o: struct.unpack(en + "H", t[o:o + 2])[0]
    u32 = lambda o: struct.unpack(en + "I", t[o:o + 4])[0]

    def find(ifd, tag):
        if ifd + 2 > len(t):
            return None
        n = u16(ifd)
        for k in range(n):
            e = ifd + 2 + k * 12
            if u16(e) == tag:
                cnt = u32(e + 4)
                off = u32(e + 8) if cnt > 4 else e + 8
                return cnt, off
        return None

    ifd0 = u32(4)
    target = ifd0
    exif_ptr = find(ifd0, 0x8769)  # Exif sub-IFD holds DateTimeOriginal
    if exif_ptr:
        target = u32(exif_ptr[1])
    tag = find(target, 0x9003) or find(ifd0, 0x0132)  # DateTimeOriginal | DateTime
    if not tag:
        return None
    cnt, off = tag
    s = t[off:off + cnt].split(b"\x00")[0].decode("ascii", "replace").strip()
    return s or None


def to_epoch(s):
    """'2026:06:18 14:03:13' (camera local wall-clock) -> epoch seconds."""
    return time.mktime(time.strptime(s, "%Y:%m:%d %H:%M:%S"))


# ---- MP4 / MOV: capture date lives in the QuickTime 'mvhd' atom -------------

QT_EPOCH = 2082844800  # seconds between 1904-01-01 and 1970-01-01


def _find_atom(f, want, start, end):
    """Return (payload_start, atom_end) of the first `want` atom in [start,end)."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size = struct.unpack(">I", hdr[:4])[0]
        typ = hdr[4:8]
        header = 8
        if size == 1:                       # 64-bit extended size
            size = struct.unpack(">Q", f.read(8))[0]
            header = 16
        elif size == 0:                     # extends to end
            size = end - pos
        if size < header:
            break
        if typ == want:
            return pos + header, pos + size
        pos += size
    return None


def mp4_epoch(path):
    """Capture time from moov/mvhd creation_time, as epoch seconds, or None."""
    end = os.path.getsize(path)
    with open(path, "rb") as f:
        moov = _find_atom(f, b"moov", 0, end)
        if not moov:
            return None
        mvhd = _find_atom(f, b"mvhd", *moov)
        if not mvhd:
            return None
        f.seek(mvhd[0])
        ver = f.read(1)[0]
        f.read(3)  # flags
        ctime = struct.unpack(">Q", f.read(8))[0] if ver == 1 else \
            struct.unpack(">I", f.read(4))[0]
    if not ctime:
        return None
    # ponytail: Panasonic writes local wall-clock into mvhd (the QuickTime spec
    # says UTC, but cameras lie). gmtime gives back that wall clock; mktime
    # re-reads it as local so the file's displayed date matches the JPGs.
    wall = time.gmtime(ctime - QT_EPOCH)
    return time.mktime(wall[:8] + (-1,))


def capture_epoch(path):
    """(epoch, display_string) for a JPG or MP4/MOV, or (None, None)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        s = exif_datetime(path)
        return (to_epoch(s), s) if s else (None, None)
    if ext in (".mp4", ".mov"):
        e = mp4_epoch(path)
        return (e, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e))) if e else (None, None)
    return (None, None)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", nargs="?")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return
    if not args.dir:
        ap.error("give a directory (or --selftest)")

    exts = (".jpg", ".jpeg", ".mp4", ".mov")
    files = sorted(f for f in os.listdir(args.dir) if f.lower().endswith(exts))
    if not files:
        sys.exit(f"No photos/videos in {args.dir}")

    done = miss = 0
    for name in files:
        path = os.path.join(args.dir, name)
        ts, shown = capture_epoch(path)
        if ts is None:
            print(f"  no capture date: {name}")
            miss += 1
            continue
        print(f"  {name}  ->  {shown}")
        if not args.dry_run:
            os.utime(path, (ts, ts))
        done += 1
    verb = "would set" if args.dry_run else "set"
    print(f"\n{verb} {done} files, {miss} without a capture date.")


def selftest():
    # Build a tiny JPEG with one APP1/EXIF (little-endian) IFD0 -> ExifIFD ->
    # DateTimeOriginal, and confirm we read it back.
    en = "<"
    dt = b"2026:06:18 14:03:13\x00"  # 20 bytes
    # TIFF: header(8) + IFD0(1 entry=2+12+4) + ExifIFD(1 entry=2+12+4) + dt
    ifd0_off = 8
    ifd0_size = 2 + 12 + 4
    exif_off = ifd0_off + ifd0_size
    exif_size = 2 + 12 + 4
    dt_off = exif_off + exif_size
    hdr = b"II" + struct.pack(en + "H", 42) + struct.pack(en + "I", ifd0_off)
    ifd0 = (struct.pack(en + "H", 1)
            + struct.pack(en + "HHII", 0x8769, 4, 1, exif_off)
            + struct.pack(en + "I", 0))
    exif = (struct.pack(en + "H", 1)
            + struct.pack(en + "HHII", 0x9003, 2, len(dt), dt_off)
            + struct.pack(en + "I", 0))
    tiff = hdr + ifd0 + exif + dt
    app1 = b"Exif\x00\x00" + tiff
    jpeg = b"\xff\xd8" + b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xd9"
    assert _parse_jpeg(jpeg) == "2026:06:18 14:03:13", _parse_jpeg(jpeg)
    assert int(to_epoch("2026:06:18 14:03:13")) == int(
        time.mktime((2026, 6, 18, 14, 3, 13, 0, 0, -1)))

    # MP4: build moov > mvhd (version 0) with a known creation_time and read back.
    wall = (2026, 6, 21, 12, 30, 0, 0, 0, 0)
    ctime = int(calendar.timegm(wall)) + QT_EPOCH
    mvhd_payload = b"\x00\x00\x00\x00" + struct.pack(">I", ctime) + b"\x00" * 80
    mvhd = struct.pack(">I", 8 + len(mvhd_payload)) + b"mvhd" + mvhd_payload
    moov = struct.pack(">I", 8 + len(mvhd)) + b"moov" + mvhd
    ftyp = struct.pack(">I", 16) + b"ftyp" + b"isom" + b"\x00" * 4
    mp4 = ftyp + moov
    tmp = os.path.join(os.path.dirname(__file__), ".selftest.mp4")
    with open(tmp, "wb") as f:
        f.write(mp4)
    try:
        got = mp4_epoch(tmp)
        # mvhd holds wall-clock; mp4_epoch re-reads it as local time.
        assert time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(got)) == \
            "2026-06-21 12:30:00", time.localtime(got)
    finally:
        os.remove(tmp)
    print("selftest OK")


if __name__ == "__main__":
    main()
