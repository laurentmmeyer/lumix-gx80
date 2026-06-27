#!/usr/bin/env python3
"""Pull photos and videos off a Panasonic LUMIX DMC-GX80/GX85 over its own WiFi.

No dependencies (stdlib only). Steps:
  1. Camera: Wi-Fi -> New Connection -> Remote Shooting & View.
  2. Mac: join the camera's Wi-Fi network.
  3. Run one of the commands below.

Common usage:
  python3 gx80_pull.py --since 2026-06-18 --dest ~/Pictures/gx80
  python3 gx80_pull.py --list --dates --limit 20      # peek at recent files
  python3 gx80_pull.py --files DO1130751.JPG DO1130749.JPG   # re-grab specific
  python3 gx80_pull.py --selftest

Key flags:
  --since DAY   files taken on/after DAY (YYYY-MM-DD) through now
  --date DAY    files taken exactly on DAY
  --dest DIR    where to save (default ./gx80_photos)
  --files A B   download these filenames directly, no scan
  --workers N   parallel requests (default 8; lower if the camera times out)
  --host IP     camera IP (default 192.168.54.1, direct-AP mode)
  --raw         dump the DLNA XML + file headers (for debugging / other bodies)

The camera speaks Panasonic's cam.cgi HTTP API (port 80) + a DLNA media
server (port 60606). NO PTP/IP, so gphoto2 / Image Capture can't see it.
"""

import argparse, os, socket, sys, time
import urllib.request, urllib.parse, xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

try:
    # Ground-truth capture date from the file itself (EXIF for JPG, mvhd for MP4).
    from set_capture_mtime import capture_epoch
except Exception:
    capture_epoch = None

# ponytail: calibration knobs for the physical camera. Direct-AP mode answers
# at 192.168.54.1; cam.cgi on :80; DLNA ContentDirectory control is hard-coded
# by libgphoto2 to :60606/Server0/CDS_control. Change --host if yours differs.
DDD_PORT = 60606
FILE_PORT = 50001  # the camera serves the actual image/video files here
CONTROL_PATH = "/Server0/CDS_control"
DDD_PATH = "/Server0/ddd"
APP_UUID = "gx80pull-0000-0000-0000-000000000001"
APP_NAME = "gx80pull"

DIDL_NS = {
    "didl": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
}


def log(msg):
    print(msg, flush=True)


def die(msg):
    sys.exit("\nERROR: " + msg)


def http_get(url, timeout=15):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


def http_text(url, timeout=8):
    """GET returning text, or None on any failure (never raises)."""
    try:
        return http_get(url, timeout).decode("utf-8", "replace").strip()
    except Exception:
        return None


def port_open(host, port, timeout=4):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def cam_cgi(host, query):
    return http_text(f"http://{host}/cam.cgi?{query}")


# ---- connection / diagnostics -------------------------------------------------

def connect(host):
    """Run the full handshake with logging. Returns the CDS control URL."""
    log(f"[1/5] Checking camera HTTP API at {host}:80 ...")
    if not port_open(host, 80):
        die(f"Cannot reach {host}:80.\n"
            "  - Is the Mac joined to the CAMERA's own Wi-Fi network?\n"
            "  - Is the camera in 'New Connection -> Remote Shooting & View'?")
    log("      reachable.")

    log("[2/5] Requesting access (accctrl)...")
    resp = cam_cgi(host, f"mode=accctrl&type=req_acc&value={APP_UUID}&value2={APP_NAME}")
    log(f"      camera replied: {resp!r}")
    if resp is None:
        die("No reply to access request. The camera dropped the HTTP API "
            "(wrong Wi-Fi mode, or another app/phone is connected — close it).")
    if not (resp or "").startswith("ok"):
        log(f"      unexpected reply, continuing anyway: {resp!r}")
    # 'ok_under_research,...' means the request was accepted; the camera now
    # shows a prompt. Once you accept it, the API opens up. We poll getstate
    # (the real readiness signal) instead of guessing an access-grant command.
    wait_until_ready(host)

    log("[3/5] Switching camera to playback mode...")
    log(f"      reply: {cam_cgi(host, 'mode=camcmd&value=playmode')!r}")

    log(f"[4/5] Checking DLNA media server at {host}:{DDD_PORT} ...")
    # Give the server a moment to come up after playmode.
    for attempt in range(1, 9):
        if port_open(host, DDD_PORT, timeout=3):
            log("      reachable.")
            break
        log(f"      not up yet ({attempt}/8), waiting...")
        time.sleep(2)
    else:
        die(f"DLNA server on {host}:{DDD_PORT} never came up.\n"
            "  - Make sure you ACCEPTED the connection prompt on the camera.\n"
            "  - The camera must stay on (not asleep).")

    log("[5/5] Locating the photo index (ContentDirectory)...")
    control_url = f"http://{host}:{DDD_PORT}{CONTROL_PATH}"
    try:
        soap_browse(control_url, "0", 0, 1)
        log("      ready.")
        return control_url
    except Exception as e:
        log(f"      default control URL failed ({e}); reading device description...")
    try:
        control_url, _ = discover_cds(host)
        soap_browse(control_url, "0", 0, 1)
        log(f"      ready (control URL: {control_url}).")
        return control_url
    except Exception as e:
        die(f"Could not query the photo index: {e}\n"
            "  - Did you accept the prompt on the camera?\n"
            "  - Try putting the camera in Playback (press the blue ► button) before running.")


def wait_until_ready(host, timeout=90):
    """Poll getstate until the API is open (camera connected & accepted)."""
    log("      >>> If a connection prompt shows on the CAMERA, accept it (Yes/Set) <<<")
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = cam_cgi(host, "mode=getstate")
        if resp and "err" not in resp.lower():
            log("      camera connected.")
            return
        log(f"      waiting for the camera to connect... ({_short(resp)})")
        time.sleep(3)
    die("Timed out waiting for the camera to connect. Accept the prompt on the "
        "camera screen, keep it awake, then re-run.")


def _short(resp):
    if not resp:
        return resp
    r = resp.replace("\r", "").replace("\n", " ")
    return (r[:70] + "...") if len(r) > 70 else r


def discover_cds(host):
    """Read the DLNA device description, return (control_url, base)."""
    ddd_url = f"http://{host}:{DDD_PORT}{DDD_PATH}"
    root = ET.fromstring(http_get(ddd_url))
    upnp = "{urn:schemas-upnp-org:device-1-0}"
    base = f"http://{host}:{DDD_PORT}"
    for svc in root.iter(f"{upnp}service"):
        st = svc.findtext(f"{upnp}serviceType") or ""
        if "ContentDirectory" in st:
            ctrl = svc.findtext(f"{upnp}controlURL") or ""
            return urllib.parse.urljoin(base + "/", ctrl.lstrip("/")), base
    raise RuntimeError("ContentDirectory service not found in device description")


# ---- DLNA browse / parse ------------------------------------------------------

def soap_browse(control_url, object_id, start, count):
    body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"'
        ' s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        '<u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
        f"<ObjectID>{object_id}</ObjectID>"
        "<BrowseFlag>BrowseDirectChildren</BrowseFlag>"
        "<Filter>*</Filter>"
        f"<StartingIndex>{start}</StartingIndex>"
        f"<RequestedCount>{count}</RequestedCount>"
        "<SortCriteria></SortCriteria>"
        "</u:Browse></s:Body></s:Envelope>"
    ).encode()
    req = urllib.request.Request(
        control_url, data=body,
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"',
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        env = ET.fromstring(r.read())
    result = next((e.text for e in env.iter() if e.tag.endswith("Result")), None)
    total = next((e.text for e in env.iter() if e.tag.endswith("TotalMatches")), "0")
    return result or "", int(total or 0)


def parse_didl(didl_xml):
    """Return (containers, items). item = (title, best_res_url, date)."""
    if not didl_xml:
        return [], []
    root = ET.fromstring(didl_xml)
    containers, items = [], []
    for c in root.findall("didl:container", DIDL_NS):
        if c.get("id"):
            containers.append(c.get("id"))
    for it in root.findall("didl:item", DIDL_NS):
        title = it.findtext("dc:title", default="", namespaces=DIDL_NS)
        date = it.findtext("dc:date", default="", namespaces=DIDL_NS)
        best_url, best_size = None, -1
        for res in it.findall("didl:res", DIDL_NS):
            url = (res.text or "").strip()
            if not url:
                continue
            try:
                size = int(res.get("size") or 0)
            except ValueError:
                size = 0
            # Largest resource = the original file (vs thumbnail / downscaled JPEG).
            if size > best_size:
                best_size, best_url = size, url
        if best_url:
            items.append((title, best_url, date))
    return containers, items


def pages(control_url, recent, page=50):
    """Yield lists of items, page by page. recent=True walks newest-first.
    ponytail: assumes the root is flat (GX80 puts all photos at parentID=0,
    confirmed via --raw) and chronologically ordered. A nested-folder body
    would need recursion here."""
    _, total = soap_browse(control_url, "0", 0, 1)
    if total <= 0:
        return
    if recent:
        start = ((total - 1) // page) * page
        while start >= 0:
            _, items = parse_didl(soap_browse(control_url, "0", start, page)[0])
            yield list(reversed(items))  # newest-first within the page too
            start -= page
    else:
        start = 0
        while start < total:
            _, items = parse_didl(soap_browse(control_url, "0", start, page)[0])
            if not items:
                break
            yield items
            start += page


def filename_for(title, url):
    name = os.path.basename(urllib.parse.urlparse(url).path)
    return name or (title + ".jpg")


def stamp_mtime(path, rec_header):
    """Set the file's mtime to its capture date. Reads the date from the file
    (EXIF/mvhd) which is reliable for JPG *and* MP4; falls back to the camera's
    X-REC_DATE_TIME header if the parser isn't available."""
    ts = None
    if capture_epoch:
        ts, _ = capture_epoch(path)
    if ts is None and rec_header:
        try:
            ts = time.mktime(time.strptime(rec_header[:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            ts = None
    if ts:
        os.utime(path, (ts, ts))


def download_all(dest, todo, workers, retries):
    """Download [(name, url), ...] into dest in parallel, with retries and
    capture-date stamping. Returns (downloaded, failed)."""
    def fetch(item):
        name, url = item
        path = os.path.join(dest, name)
        last = None
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(url, timeout=180) as r:
                    rec = r.headers.get("X-REC_DATE_TIME", "")
                    data = r.read()
                with open(path, "wb") as f:
                    f.write(data)
                stamp_mtime(path, rec)
                return name, None
            except Exception as e:
                last = e
                time.sleep(1.5 * (attempt + 1))  # back off; camera chokes under load
        return name, last

    got = fail = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for name, err in ex.map(fetch, todo):
            if err:
                fail += 1
                log(f"  FAILED {name}: {err}")
            else:
                got += 1
                if got % 10 == 0 or got == len(todo):
                    log(f"  downloaded {got}/{len(todo)}")
    return got, fail


def rec_datetime(url):
    """Capture timestamp from the camera's X-REC_DATE_TIME HEAD header.
    Returns 'YYYY-MM-DDTHH:MM:SS' or '' if unavailable."""
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.headers.get("X-REC_DATE_TIME", "") or ""
    except Exception:
        return ""


# ---- main ---------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dest", default="gx80_photos")
    ap.add_argument("--host", default="192.168.54.1")
    ap.add_argument("--date", default="",
                    help="only photos taken exactly on this day, e.g. 2026-06-18")
    ap.add_argument("--since", default="",
                    help="photos taken on/after this day through now, e.g. 2026-06-18")
    ap.add_argument("--workers", type=int, default=8,
                    help="parallel HEAD/download requests (default 8)")
    ap.add_argument("--retries", type=int, default=3,
                    help="retry a failed download this many times (default 3)")
    ap.add_argument("--files", nargs="+", metavar="NAME",
                    help="download exactly these filenames (e.g. DO1130751.JPG), no scan")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--dates", action="store_true",
                    help="fetch each photo's capture date (1 HEAD/photo)")
    ap.add_argument("--recent", action="store_true",
                    help="scan newest photos first (implied by --since/--date)")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after N photos (handy with --list to peek)")
    ap.add_argument("--raw", action="store_true",
                    help="dump the raw DLNA XML of the top level and first items, then exit")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    control_url = connect(args.host)

    if args.raw:
        log("\n=== RAW DLNA root (ObjectID=0), first 3 entries ===")
        didl, total = soap_browse(control_url, "0", 0, 3)
        log(f"TotalMatches at root: {total}")
        log(didl)
        _, items = parse_didl(didl)
        if items:
            url = items[0][1]
            log(f"\n=== HTTP headers for first file: {url} ===")
            for verb in ("HEAD", "GET"):
                try:
                    req = urllib.request.Request(url, method=verb)
                    if verb == "GET":
                        req.add_header("Range", "bytes=0-0")
                    with urllib.request.urlopen(req, timeout=10) as r:
                        log(f"  [{verb}] status {r.status}")
                        for k, v in r.headers.items():
                            log(f"    {k}: {v}")
                    break
                except Exception as e:
                    log(f"  [{verb}] failed: {e}")
        return

    dest = os.path.expanduser(args.dest)
    os.makedirs(dest, exist_ok=True)

    if args.files:
        # Direct download by filename — no DLNA browse, no date scan. The file
        # server URL is deterministic: http://HOST:50001/<NAME>.
        todo = []
        for name in args.files:
            if os.path.exists(os.path.join(dest, name)):
                log(f"  already present: {name}")
            else:
                todo.append((name, f"http://{args.host}:{FILE_PORT}/{name}"))
        log(f"Downloading {len(todo)} requested file(s) -> {dest}/ ...")
        got, fail = download_all(dest, todo, args.workers, args.retries)
        log(f"\nDone. {got} downloaded{f', {fail} failed' if fail else ''} -> {dest}/")
        return

    # --since wins over --date. Both are 'YYYY-MM-DD'. The GX80 DLNA has no date
    # field, so when a date is needed we HEAD each file (in parallel) for its
    # X-REC_DATE_TIME header. Anything dated implies newest-first + early stop.
    threshold = args.since or args.date
    need_date = bool(threshold) or args.dates
    recent = args.recent or bool(threshold)

    def keep(d):
        if args.since:
            return bool(d) and d[:10] >= args.since
        if args.date:
            return bool(d) and d[:10] == args.date
        return True

    span = (f" since {args.since}" if args.since
            else f" on {args.date}" if args.date else "")
    log(f"\nScanning photos ({'newest first' if recent else 'oldest first'}){span} "
        f"with {args.workers} parallel requests...")

    matches = []          # (name, url, date) we want
    seen = stopped = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for items in pages(control_url, recent):
            # Fetch this page's dates in parallel (one HEAD per photo).
            dates = (list(ex.map(lambda it: rec_datetime(it[1]), items))
                     if need_date else [it[2] for it in items])
            for (title, url, _), d in zip(items, dates):
                seen += 1
                if args.limit and seen > args.limit:
                    stopped = 1
                    break
                if keep(d):
                    matches.append((filename_for(title, url), url, d))
                elif recent and threshold and d and d[:10] < threshold:
                    # gone past the window into older photos — stop.
                    stopped = 2
                    break
            log(f"  ...scanned {seen}, matched {len(matches)}")
            if stopped:
                break
    if stopped == 2:
        log(f"  reached photos older than {threshold}; stopped early.")

    log(f"\n{len(matches)} photos matched (scanned {seen}).")
    if args.list:
        for name, _, d in matches:
            log(f"  {d or '????-??-??'}  {name}")
        return

    todo = [(n, u) for (n, u, _) in matches if not os.path.exists(os.path.join(dest, n))]
    skipped = len(matches) - len(todo)
    log(f"Downloading {len(todo)} ({skipped} already present) -> {dest}/ ...")
    got, fail = download_all(dest, todo, args.workers, args.retries)
    log(f"\nDone. {got} downloaded, {skipped} already present"
        f"{f', {fail} failed' if fail else ''} -> {dest}/")


SAMPLE_DIDL = (
    '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"'
    ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
    ' xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
    '<container id="9" parentID="0"/>'
    '<item id="1" parentID="0"><dc:title>P1000123</dc:title>'
    "<dc:date>2026-06-18T14:03:22</dc:date>"
    '<res protocolInfo="x" size="2048">http://c/TN0001.JPG</res>'
    '<res protocolInfo="x" size="9437184">http://c/DO0001.JPG</res>'
    "</item>"
    '<item id="2" parentID="0"><dc:title>P1000124</dc:title>'
    "<dc:date>2026-06-19T09:00:00</dc:date>"
    '<res protocolInfo="x" size="5000">http://c/DO0002.JPG</res>'
    "</item></DIDL-Lite>"
)


def selftest():
    containers, items = parse_didl(SAMPLE_DIDL)
    assert containers == ["9"], containers
    assert len(items) == 2, items
    title, url, date = items[0]
    assert title == "P1000123", title
    assert url == "http://c/DO0001.JPG", url  # largest res, not the thumbnail
    assert date.startswith("2026-06-18"), date
    assert filename_for(title, url) == "DO0001.JPG"
    keep = [i for i in items if i[2].startswith("2026-06-18")]
    assert len(keep) == 1 and keep[0][0] == "P1000123", keep
    print("selftest OK")


if __name__ == "__main__":
    main()
