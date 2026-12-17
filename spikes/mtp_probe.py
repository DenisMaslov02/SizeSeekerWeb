"""Read-only MTP/WPD probe (spike, milestone 1 of the media gallery).

Lists WPD devices, opens the Samsung phone strictly read-only and measures
how fast folders, properties, thumbnails and file content can be read.

Read-only by construction:
  * client info requests WPD_CLIENT_DESIRED_ACCESS = GENERIC_READ,
    share mode FILE_SHARE_READ | FILE_SHARE_WRITE for other clients;
  * only IPortableDeviceContent.EnumObjects / .Properties (GetValues) /
    .Transfer (IPortableDeviceResources.GetStream with STGM_READ) are used;
  * stream data is read into memory and discarded, nothing is stored.

No file names are printed, only folder names and numbers.

Usage:  .venv\\Scripts\\python.exe spikes\\mtp_probe.py
Needs:  pip install comtypes   (not a project dependency yet)
"""

from __future__ import annotations

import ctypes
import sys
import time
import traceback
from ctypes import POINTER, byref, c_ulong, c_void_p, c_wchar_p, cast

try:
    import comtypes
    import comtypes.client as cc
    from comtypes import GUID, COMError
except ImportError:  # pragma: no cover - spike only
    print("FEHLER: comtypes fehlt (pip install comtypes in die .venv)")
    sys.exit(2)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

api = cc.GetModule("portabledeviceapi.dll")
types = cc.GetModule("portabledevicetypes.dll")

ole32 = ctypes.windll.ole32
ole32.CoTaskMemFree.argtypes = [c_void_p]
ole32.CoTaskMemFree.restype = None

# --------------------------------------------------------------------------
# Constants (PortableDevice.h / WinNT.h)
# --------------------------------------------------------------------------
GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
SECURITY_IMPERSONATION = 0x00020000
STGM_READ = 0x0
STREAM_SEEK_SET = 0
VT_DATE = 7
E_NOTIMPL = 0x80004001

TARGET_VID_PID = "VID_04E8&PID_6860"
VIDEO_READ_BYTES = 20 * 1024 * 1024
CHUNK = 256 * 1024
SAMPLE_COUNT = 5

IMAGE_EXT = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".dng", ".webp", ".gif"}
VIDEO_EXT = {".mp4", ".mov", ".3gp", ".mkv", ".webm", ".avi"}

CLIENT_INFO_FMTID = "{204D9F0C-2292-4080-9F42-40664E70F859}"
OBJECT_FMTID = "{EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C}"
RESOURCE_DEFAULT_FMTID = "{E81E79BE-34F0-41BF-B53F-F1A06AE87842}"
# WPD_RESOURCE_THUMBNAIL ({C7C407BA-...}, 0). The fmtid is matched against the
# keys the device reports (GetSupportedResources); the pid comes from there.
RESOURCE_THUMBNAIL_FMTID = "{C7C407BA-98FA-46B5-9960-23FEC124CFDE}"

CT_FOLDER = GUID("{27E2E392-A111-48E0-AB0C-E17705A05F85}")
CT_FUNCTIONAL = GUID("{99ED0160-17FF-4C44-9D98-1D7A6F941921}")
CT_IMAGE = GUID("{EF2107D5-A52A-4243-A26B-62D4176D7603}")
CT_VIDEO = GUID("{9261B03C-3D78-4519-85E3-02C5E1F50BB9}")


def pkey(fmtid: str, pid: int):
    k = api._tagpropertykey()
    k.fmtid = GUID(fmtid)
    k.pid = pid
    return k


CI_NAME = pkey(CLIENT_INFO_FMTID, 2)
CI_MAJOR = pkey(CLIENT_INFO_FMTID, 3)
CI_MINOR = pkey(CLIENT_INFO_FMTID, 4)
CI_REVISION = pkey(CLIENT_INFO_FMTID, 5)
CI_QOS = pkey(CLIENT_INFO_FMTID, 8)
CI_DESIRED_ACCESS = pkey(CLIENT_INFO_FMTID, 9)
CI_SHARE_MODE = pkey(CLIENT_INFO_FMTID, 10)

P_NAME = pkey(OBJECT_FMTID, 4)
P_CONTENT_TYPE = pkey(OBJECT_FMTID, 7)
P_SIZE = pkey(OBJECT_FMTID, 11)
P_ORIGINAL_FILE_NAME = pkey(OBJECT_FMTID, 12)
P_DATE_CREATED = pkey(OBJECT_FMTID, 18)
P_DATE_MODIFIED = pkey(OBJECT_FMTID, 19)

RES_DEFAULT = pkey(RESOURCE_DEFAULT_FMTID, 0)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def ms(t0: float) -> float:
    return (time.perf_counter() - t0) * 1000.0


def err(e: BaseException) -> str:
    if isinstance(e, COMError):
        return f"COMError hr=0x{e.hresult & 0xFFFFFFFF:08X} {e.text}"
    if isinstance(e, OSError) and getattr(e, "winerror", None) is not None:
        return f"OSError winerror=0x{e.winerror & 0xFFFFFFFF:08X} {e.strerror}"
    return f"{type(e).__name__}: {e}"


def section(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def row(label: str, value) -> None:
    print(f"  {label:<46} {value}")


def new_values():
    return cc.CreateObject(
        types.PortableDeviceValues,
        clsctx=comtypes.CLSCTX_INPROC_SERVER,
        interface=api.IPortableDeviceValues,
    )


def new_keys(*keys):
    coll = cc.CreateObject(
        types.PortableDeviceKeyCollection,
        clsctx=comtypes.CLSCTX_INPROC_SERVER,
        interface=api.IPortableDeviceKeyCollection,
    )
    for k in keys:
        coll.Add(byref(k))
    return coll


def manager_string(mgr, method_name: str, device_id: str) -> str:
    """Call one of the GetDevice{FriendlyName,Manufacturer,...} getters."""
    raw = getattr(mgr, f"_IPortableDeviceManager__com_{method_name}")
    n = c_ulong(0)
    raw(device_id, None, byref(n))
    if n.value == 0:
        return ""
    buf = ctypes.create_unicode_buffer(n.value)
    raw(device_id, cast(buf, POINTER(ctypes.c_ushort)), byref(n))
    return buf.value


def list_device_ids(mgr) -> list[str]:
    raw = mgr._IPortableDeviceManager__com_GetDevices
    n = c_ulong(0)
    raw(None, byref(n))
    if n.value == 0:
        return []
    arr = (c_void_p * n.value)()
    raw(cast(arr, POINTER(c_wchar_p)), byref(n))
    out = []
    for i in range(n.value):
        p = arr[i]
        if p:
            out.append(ctypes.wstring_at(p))
            ole32.CoTaskMemFree(p)
    return out


def enum_children(content, parent_id: str, batch: int = 200) -> list[str]:
    en = content.EnumObjects(0, parent_id, None)
    raw_next = en._IEnumPortableDeviceObjectIDs__com_Next
    ids: list[str] = []
    while True:
        arr = (c_void_p * batch)()
        fetched = c_ulong(0)
        raw_next(batch, cast(arr, POINTER(c_wchar_p)), byref(fetched))
        for i in range(fetched.value):
            p = arr[i]
            if p:
                ids.append(ctypes.wstring_at(p))
                ole32.CoTaskMemFree(p)
        if fetched.value < batch:
            break
    return ids


def get_str(values, key) -> str | None:
    try:
        return values.GetStringValue(byref(key))
    except COMError:
        return None


def get_u64(values, key) -> int | None:
    try:
        return int(values.GetUnsignedLargeIntegerValue(byref(key)))
    except COMError:
        return None


def get_guid(values, key):
    try:
        return values.GetGuidValue(byref(key))
    except COMError:
        return None


def get_date(values, key) -> float | None:
    """Return the VT_DATE double or None (value itself is not printed)."""
    try:
        pv = values.GetValue(byref(key))
    except COMError:
        return None
    try:
        if pv.vt == VT_DATE:
            union = getattr(pv, "__MIDL____MIDL_itf_PortableDeviceApi_0001_00000001")
            return float(union.date)
        return None
    finally:
        try:
            ole32.PropVariantClear(byref(pv))
        except Exception:
            pass


def ext_of(name: str | None) -> str:
    if not name or "." not in name:
        return ""
    return "." + name.rsplit(".", 1)[1].lower()


def read_stream(stream, limit: int | None, chunk: int = CHUNK):
    """Read up to `limit` bytes into a reused buffer. Returns (bytes, ms, head)."""
    buf = (ctypes.c_ubyte * chunk)()
    raw_read = stream._ISequentialStream__com_RemoteRead
    total = 0
    head = b""
    t0 = time.perf_counter()
    while limit is None or total < limit:
        want = chunk if limit is None else min(chunk, limit - total)
        got = c_ulong(0)
        raw_read(buf, want, byref(got))
        if got.value == 0:
            break
        if not head:
            head = bytes(buf[:16])
        total += got.value
        if got.value < want and limit is None:
            # short read: try once more, a 0-byte read ends the loop
            continue
    return total, ms(t0), head


def read_exact_at(stream, length: int) -> bytes:
    """Read `length` bytes from the current position (for the seek check)."""
    buf = (ctypes.c_ubyte * length)()
    raw_read = stream._ISequentialStream__com_RemoteRead
    got = c_ulong(0)
    out = bytearray()
    while len(out) < length:
        got.value = 0
        raw_read(buf, length - len(out), byref(got))
        if got.value == 0:
            break
        out += bytes(buf[: got.value])
    return bytes(out)


def magic(head: bytes) -> str:
    if head.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if head.startswith(b"\x89PNG"):
        return "PNG"
    if head[4:8] == b"ftyp":
        return "ISO-BMFF"
    return head[:4].hex() if head else "-"


# --------------------------------------------------------------------------
# Probe steps
# --------------------------------------------------------------------------
def step_devices(mgr):
    section("1. WPD-Geräte")
    try:
        ids = list_device_ids(mgr)
    except Exception as e:
        print(f"  FEHLER GetDevices: {err(e)}")
        return None
    if not ids:
        print("  keine WPD-Geräte gefunden")
        return None
    target = None
    for i, dev_id in enumerate(ids, 1):
        try:
            name = manager_string(mgr, "GetDeviceFriendlyName", dev_id)
        except Exception as e:
            name = f"<{err(e)}>"
        try:
            manu = manager_string(mgr, "GetDeviceManufacturer", dev_id)
        except Exception as e:
            manu = f"<{err(e)}>"
        is_target = TARGET_VID_PID.lower() in dev_id.lower()
        mark = "  <- Ziel" if is_target else ""
        print(f"  [{i}] Name: {name} | Hersteller: {manu}{mark}")
        print(f"      ID:   {dev_id}")
        if is_target and target is None:
            target = (dev_id, name)
    if target is None:
        print(f"  Zielgerät ({TARGET_VID_PID}) nicht gefunden")
    return target


def step_open(dev_id: str):
    section("2. Gerät öffnen (GENERIC_READ, Share read|write)")
    info = new_values()
    info.SetStringValue(byref(CI_NAME), "SizeSeeker MTP probe (read-only)")
    info.SetUnsignedIntegerValue(byref(CI_MAJOR), 0)
    info.SetUnsignedIntegerValue(byref(CI_MINOR), 1)
    info.SetUnsignedIntegerValue(byref(CI_REVISION), 0)
    info.SetUnsignedIntegerValue(byref(CI_QOS), SECURITY_IMPERSONATION)
    info.SetUnsignedIntegerValue(byref(CI_DESIRED_ACCESS), GENERIC_READ)
    info.SetUnsignedIntegerValue(byref(CI_SHARE_MODE), FILE_SHARE_READ | FILE_SHARE_WRITE)
    device = cc.CreateObject(
        api.PortableDevice,
        clsctx=comtypes.CLSCTX_INPROC_SERVER,
        interface=api.IPortableDevice,
    )
    t0 = time.perf_counter()
    try:
        device.Open(dev_id, info)
    except Exception as e:
        row("Open (nur lesend)", f"FEHLGESCHLAGEN: {err(e)}")
        print("  -> Gerät wird NICHT mit Schreibrechten geöffnet. Abbruch.")
        return None
    row("Open (nur lesend)", f"ok ({ms(t0):.0f} ms)")
    return device


def object_info(props, oid: str, keys):
    vals = props.GetValues(oid, keys)
    return vals


def step_structure(content, props):
    section("3. Ordnerstruktur (nur Ordnernamen + Anzahl Kindobjekte)")
    keys = new_keys(P_NAME, P_CONTENT_TYPE)
    t0 = time.perf_counter()
    try:
        storages = enum_children(content, "DEVICE")
    except Exception as e:
        print(f"  FEHLER EnumObjects(DEVICE): {err(e)}")
        return None
    row("Objekte unter DEVICE", f"{len(storages)} ({ms(t0):.0f} ms)")
    if not storages:
        print("  BEFUND: keine Speicher sichtbar -> Handy gesperrt oder")
        print("  Datenzugriff am Handy nicht freigegeben. Nicht umgangen.")
        return None

    dcim_candidates = []
    for sid in storages:
        try:
            v = object_info(props, sid, keys)
            sname = get_str(v, P_NAME) or "?"
        except Exception as e:
            print(f"  Speicher ?: FEHLER GetValues: {err(e)}")
            continue
        try:
            t1 = time.perf_counter()
            top = enum_children(content, sid)
            t_top = ms(t1)
        except Exception as e:
            print(f"  Speicher '{sname}': FEHLER EnumObjects: {err(e)}")
            continue
        print(f"\n  Speicher '{sname}': {len(top)} Objekte auf oberster Ebene ({t_top:.0f} ms)")
        files = 0
        for oid in top:
            try:
                v = object_info(props, oid, keys)
            except Exception as e:
                print(f"    ? FEHLER GetValues: {err(e)}")
                continue
            ct = get_guid(v, P_CONTENT_TYPE)
            name = get_str(v, P_NAME) or "?"
            if ct not in (CT_FOLDER, CT_FUNCTIONAL):
                files += 1
                continue
            try:
                kids = enum_children(content, oid)
                n_kids = str(len(kids))
            except Exception as e:
                kids, n_kids = [], f"FEHLER {err(e)}"
            print(f"    {name + '/':<32} {n_kids:>7} Kindobjekte")
            if name.upper() == "DCIM":
                dcim_candidates.append((sname, oid, kids))
        if files:
            print(f"    {'(Dateien auf oberster Ebene)':<32} {files:>7}")

    if not dcim_candidates:
        print("\n  BEFUND: kein DCIM-Ordner gefunden")
        return None

    best = None  # (count, label, oid)
    for sname, dcim_id, kids in dcim_candidates:
        print(f"\n  '{sname}'/DCIM:")
        for oid in kids:
            try:
                v = object_info(props, oid, keys)
            except Exception as e:
                print(f"    ? FEHLER GetValues: {err(e)}")
                continue
            ct = get_guid(v, P_CONTENT_TYPE)
            if ct not in (CT_FOLDER, CT_FUNCTIONAL):
                continue
            name = get_str(v, P_NAME) or "?"
            try:
                n = len(enum_children(content, oid))
                n_s = str(n)
            except Exception as e:
                n, n_s = -1, f"FEHLER {err(e)}"
            print(f"    {name + '/':<32} {n_s:>7} Kindobjekte")
            label = f"{sname}/DCIM/{name}"
            is_camera = name.lower() == "camera"
            score = (1 if is_camera else 0, n)
            if best is None or score > best[0]:
                best = (score, label, oid)
    if best is None:
        print("\n  BEFUND: DCIM hat keine Unterordner")
        return None
    return best[1], best[2]


def step_listing(content, props, label: str, folder_id: str):
    section(f"4. Auflisten mit Eigenschaften: {label}")
    t0 = time.perf_counter()
    try:
        ids = enum_children(content, folder_id)
    except Exception as e:
        print(f"  FEHLER EnumObjects: {err(e)}")
        return []
    t_enum = ms(t0)
    row("Objekte", len(ids))
    row("EnumObjects (nur IDs)", f"{t_enum:.0f} ms")

    keys = new_keys(P_NAME, P_ORIGINAL_FILE_NAME, P_SIZE, P_DATE_MODIFIED,
                    P_DATE_CREATED, P_CONTENT_TYPE)
    items = []
    failures = 0
    have_mod = have_cre = have_size = 0
    t1 = time.perf_counter()
    for oid in ids:
        try:
            v = props.GetValues(oid, keys)
        except Exception as e:
            failures += 1
            if failures <= 3:
                print(f"    GetValues FEHLER: {err(e)}")
            continue
        fname = get_str(v, P_ORIGINAL_FILE_NAME) or get_str(v, P_NAME)
        size = get_u64(v, P_SIZE)
        dmod = get_date(v, P_DATE_MODIFIED)
        dcre = get_date(v, P_DATE_CREATED)
        ct = get_guid(v, P_CONTENT_TYPE)
        have_size += size is not None
        have_mod += dmod is not None
        have_cre += dcre is not None
        ext = ext_of(fname)
        if ct == CT_IMAGE or ext in IMAGE_EXT:
            kind = "image"
        elif ct == CT_VIDEO or ext in VIDEO_EXT:
            kind = "video"
        elif ct in (CT_FOLDER, CT_FUNCTIONAL):
            kind = "folder"
        else:
            kind = "other"
        items.append({"id": oid, "ext": ext or "?", "size": size or 0, "kind": kind})
    t_props = ms(t1)
    n = max(len(ids), 1)
    row("GetValues je Objekt (6 Eigenschaften), gesamt", f"{t_props:.0f} ms")
    row("  pro Objekt", f"{t_props / n:.1f} ms")
    row("EnumObjects + GetValues gesamt", f"{t_enum + t_props:.0f} ms")
    row("GetValues-Fehler", failures)
    row("mit Größe / Datum geändert / Datum erstellt",
        f"{have_size} / {have_mod} / {have_cre} von {len(ids)}")
    kinds = {}
    for it in items:
        kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1
    row("Art (Bild/Video/Ordner/sonstig)",
        f"{kinds.get('image', 0)} / {kinds.get('video', 0)} / "
        f"{kinds.get('folder', 0)} / {kinds.get('other', 0)}")
    total = sum(it["size"] for it in items)
    row("Summe Größe", f"{total / 1024**3:.2f} GiB")
    return items


def find_thumbnail_key(resources, oid: str):
    """Return (key, list of supported resource keys as text)."""
    coll = resources.GetSupportedResources(oid)
    count = c_ulong(0)
    coll.GetCount(byref(count))
    found = None
    names = []
    for i in range(count.value):
        k = api._tagpropertykey()
        coll.GetAt(i, byref(k))
        names.append(f"{str(k.fmtid)[:9]}..,{k.pid}")
        if str(k.fmtid).upper() == RESOURCE_THUMBNAIL_FMTID.upper() and found is None:
            found = k
    return found, names


def step_thumbnails(resources, items):
    section("5. Thumbnail-Ressource (WPD_RESOURCE_THUMBNAIL)")
    images = [it for it in items if it["kind"] == "image"][:SAMPLE_COUNT]
    videos = [it for it in items if it["kind"] == "video"][:SAMPLE_COUNT]
    print(f"  {'Datei':<16} {'verfügbar':<10} {'Bytes':>9} {'ms':>8}  Format  Hinweis")
    ok = True
    for label, group in (("Bild", images), ("Video", videos)):
        if not group:
            print(f"  ({label}: keine Objekte im Ordner)")
        for i, it in enumerate(group, 1):
            name = f"{label} {i}{it['ext']}"
            t0 = time.perf_counter()
            try:
                key, supported = find_thumbnail_key(resources, it["id"])
            except Exception as e:
                print(f"  {name:<16} {'?':<10} {'-':>9} {ms(t0):>8.0f}  -       "
                      f"GetSupportedResources: {err(e)}")
                ok = False
                continue
            t_sup = ms(t0)
            if key is None:
                print(f"  {name:<16} {'nein':<10} {'-':>9} {t_sup:>8.0f}  -       "
                      f"Ressourcen: {', '.join(supported) or 'keine'}")
                continue
            t1 = time.perf_counter()
            try:
                _opt, stream = resources.GetStream(it["id"], byref(key), STGM_READ, 0)
                nbytes, _t, head = read_stream(stream, None, 64 * 1024)
                del stream
            except Exception as e:
                print(f"  {name:<16} {'Fehler':<10} {'-':>9} {ms(t1):>8.0f}  -       {err(e)}")
                ok = False
                continue
            t_read = ms(t1)
            print(f"  {name:<16} {'ja':<10} {nbytes:>9} {t_read:>8.0f}  "
                  f"{magic(head):<7} (+{t_sup:.0f} ms Ressourcenliste)")
    return ok


def step_video_read(resources, items):
    section("6. Lesedurchsatz Video (WPD_RESOURCE_DEFAULT, nur in den Speicher)")
    videos = [it for it in items if it["kind"] == "video"]
    if not videos:
        print("  keine Videos im Ordner")
        return False
    big = [v for v in videos if v["size"] >= VIDEO_READ_BYTES]
    vid = big[0] if big else max(videos, key=lambda v: v["size"])
    size = vid["size"]
    limit = min(VIDEO_READ_BYTES, size) if size else VIDEO_READ_BYTES
    row("Datei", f"Video (Test){vid['ext']}, {size / 1024**2:.1f} MiB")

    probe_off = 10 * 1024 * 1024
    probe_len = 64 * 1024
    reference = None
    ok = True
    try:
        t0 = time.perf_counter()
        opt, stream = resources.GetStream(vid["id"], byref(RES_DEFAULT), STGM_READ, 0)
        t_open = ms(t0)
        row("GetStream (öffnen)", f"{t_open:.0f} ms, optimale Puffergröße {opt} B")
        chunk = opt if opt and opt >= 64 * 1024 else CHUNK
        # sequential read; keep a 64 KiB slice at 10 MiB as seek reference
        buf = (ctypes.c_ubyte * chunk)()
        raw_read = stream._ISequentialStream__com_RemoteRead
        total = 0
        ttfb = None
        ref = bytearray()
        t1 = time.perf_counter()
        while total < limit:
            want = min(chunk, limit - total)
            got = c_ulong(0)
            raw_read(buf, want, byref(got))
            if got.value == 0:
                break
            if ttfb is None:
                ttfb = ms(t1)
            start, end = total, total + got.value
            if end > probe_off and start < probe_off + probe_len:
                a = max(probe_off, start) - start
                b = min(probe_off + probe_len, end) - start
                ref += bytes(buf[a:b])
            total += got.value
        t_read = ms(t1)
        # release the stream (the bound read method holds a reference too);
        # MTP allows only one open transfer, a lingering stream blocks the next
        del raw_read, stream
        if len(ref) == probe_len:
            reference = bytes(ref)
        mbps = (total / 1024**2) / (t_read / 1000.0) if t_read > 0 else 0.0
        row("Gelesen", f"{total / 1024**2:.1f} MiB in {t_read:.0f} ms (Chunk {chunk} B)")
        row("Durchsatz", f"{mbps:.1f} MiB/s")
        row("Zeit bis erstes Byte", f"{ttfb or 0:.0f} ms")
    except Exception as e:
        print(f"  FEHLER Lesen: {err(e)}")
        ok = False

    section("7. Teil-Lesen ab Offset (IStream::Seek auf Ressourcen-Stream)")
    for off_label, offset, compare in (
        ("10 MiB", probe_off, True),
        ("90 % der Datei", int(size * 0.9) if size else probe_off, False),
    ):
        stream = None
        try:
            t0 = time.perf_counter()
            _opt, stream = resources.GetStream(vid["id"], byref(RES_DEFAULT), STGM_READ, 0)
            t_open = ms(t0)
            t1 = time.perf_counter()
            newpos = stream.RemoteSeek(offset, STREAM_SEEK_SET)
            t_seek = ms(t1)
            t2 = time.perf_counter()
            data = read_exact_at(stream, probe_len)
            t_rd = ms(t2)
            del stream
            verdict = ""
            if compare:
                if reference is None:
                    verdict = "kein Referenzblock (Datei < 10 MiB + 64 KiB?)"
                elif data == reference:
                    verdict = "Bytes identisch mit sequentiellem Lesen -> echtes Seek"
                else:
                    verdict = "Bytes ABWEICHEND vom sequentiellen Lesen"
            row(f"Seek auf {off_label}",
                f"ok, Position {int(newpos)} (open {t_open:.0f} ms, seek {t_seek:.0f} ms, "
                f"64 KiB lesen {t_rd:.0f} ms, {len(data)} B) {verdict}")
        except COMError as e:
            if (e.hresult & 0xFFFFFFFF) == E_NOTIMPL:
                # a result, not a probe failure: the stream cannot seek
                row(f"Seek auf {off_label}", f"NICHT UNTERSTÜTZT: {err(e)}")
            else:
                row(f"Seek auf {off_label}", f"FEHLGESCHLAGEN: {err(e)}")
                ok = False
        except Exception as e:
            row(f"Seek auf {off_label}", f"FEHLGESCHLAGEN: {err(e)}")
            ok = False
        finally:
            # release before the next GetStream: MTP allows one open transfer
            stream = None
    return ok


def main() -> int:
    t_all = time.perf_counter()
    try:
        mgr = cc.CreateObject(
            api.PortableDeviceManager,
            clsctx=comtypes.CLSCTX_INPROC_SERVER,
            interface=api.IPortableDeviceManager,
        )
    except Exception as e:
        print(f"FEHLER PortableDeviceManager: {err(e)}")
        return 1
    target = step_devices(mgr)
    if target is None:
        return 1
    dev_id, _name = target
    device = step_open(dev_id)
    if device is None:
        return 1
    try:
        content = device.Content()
        props = content.Properties()
        resources = content.Transfer()
    except Exception as e:
        print(f"FEHLER Content/Properties/Transfer: {err(e)}")
        device.Close()
        return 1

    rc = 0
    try:
        found = step_structure(content, props)
        if found is None:
            rc = 1
        else:
            label, folder_id = found
            items = step_listing(content, props, label, folder_id)
            try:
                if not step_thumbnails(resources, items):
                    rc = 1
            except Exception as e:
                print(f"  FEHLER Thumbnails: {err(e)}")
                rc = 1
            try:
                if not step_video_read(resources, items):
                    rc = 1
            except Exception as e:
                print(f"  FEHLER Video: {err(e)}")
                rc = 1
    except Exception as e:
        print(f"FEHLER: {err(e)}")
        traceback.print_exc()
        rc = 1
    finally:
        try:
            device.Close()
        except Exception as e:
            print(f"FEHLER Close: {err(e)}")
    section("Ende")
    row("Laufzeit gesamt", f"{ms(t_all) / 1000:.1f} s")
    return rc


if __name__ == "__main__":
    sys.exit(main())
