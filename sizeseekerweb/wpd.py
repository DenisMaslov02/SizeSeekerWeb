"""Thin access to Windows Portable Devices (MTP phones): reading, and deleting single files.

Derived from ``spikes/mtp_probe.py``. :func:`open_device` and :class:`Device`, which the
whole app uses, are read-only by construction:

* devices are opened with ``WPD_CLIENT_DESIRED_ACCESS = GENERIC_READ``;
* only ``IPortableDeviceManager`` getters, ``IPortableDeviceContent.EnumObjects``,
  ``IPortableDeviceProperties.GetValues`` and
  ``IPortableDeviceResources.GetSupportedResources`` / ``GetStream(STGM_READ)``
  are used.

:func:`open_for_deleting` is the one exception, for the last step of moving files
(:mod:`media_transfer`) and nothing else. Its :class:`DeletingDevice` can also delete:
one object per call, never with what is in it, and only an object the device itself
describes as the expected file right before. There is no recycle bin on a phone.
Nothing on a device is ever created, changed or moved.

Only one transfer stream may be open per device at a time (otherwise
0x800700AA), so every stream is released as soon as it is read, and every
WPD access of the app goes through :data:`LOCK`: device open/close, listings,
properties, and a whole stream from its first block until it is closed.

Windows only; ``comtypes`` is imported lazily. Without it (or on other
systems) :func:`list_devices` returns an empty list.

COM is initialised once per calling thread (apartment threaded, like the
comtypes default of the main thread) and never uninitialised, so no COM
object can outlive its apartment.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000  # only for DeletingDevice
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
SECURITY_IMPERSONATION = 0x00020000
STGM_READ = 0x0
VT_DATE = 7
VT_ERROR = 10
VT_LPWSTR = 31
DELETE_NO_RECURSION = 0  # PORTABLE_DEVICE_DELETE_NO_RECURSION
RPC_E_CHANGED_MODE = 0x80010106
ROOT = "DEVICE"
# Answers that are part of everyday use and get a short log line; everything else is logged in full.
LOCKED_FOLDER = {0x80042009}  # data folders of some Android apps
UNREADABLE_OBJECT = {
    0x80004005,               # E_FAIL: pictures without a thumbnail
    0x80042009,
}
# The device does not let anybody delete: trying its other files is pointless. The 0x8004.... codes are the
# answers of MTP itself (0x2000 + n), passed on by Windows the way 0x80042009 above is.
DELETING_REFUSED = {
    0x80070005,               # E_ACCESSDENIED
    0x80070013,               # ERROR_WRITE_PROTECT
    0x80070032,               # ERROR_NOT_SUPPORTED
    0x80004001,               # E_NOTIMPL
    0x80042005,               # Operation_Not_Supported
    0x8004200E,               # Store_Read_Only
    0x8004200F,               # Access_Denied
}
CHUNK = 256 * 1024

CLIENT_INFO_FMTID = "{204D9F0C-2292-4080-9F42-40664E70F859}"
OBJECT_FMTID = "{EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C}"
DEVICE_FMTID = "{26D4979A-E643-4626-9E2B-736DC0C92FDC}"
STORAGE_FMTID = "{01A3057A-74D6-4E80-BEA7-DC4C212CE50A}"
RESOURCE_DEFAULT_FMTID = "{E81E79BE-34F0-41BF-B53F-F1A06AE87842}"
RESOURCE_THUMBNAIL_FMTID = "{C7C407BA-98FA-46B5-9960-23FEC124CFDE}"
MEDIA_FMTID = "{2ED8BA05-0AD3-42DC-B0D0-BC95AC396AC8}"  # WPD_MEDIA_PROPERTIES_V1
MEDIA_DURATION_PID = 19  # WPD_MEDIA_DURATION, milliseconds
CT_FOLDER = "{27E2E392-A111-48E0-AB0C-E17705A05F85}"
CT_FUNCTIONAL = "{99ED0160-17FF-4C44-9D98-1D7A6F941921}"
CT_IMAGE = "{EF2107D5-A52A-4243-A26B-62D4176D7603}"
CT_VIDEO = "{9261B03C-3D78-4519-85E3-02C5E1F50BB9}"
CT_GENERIC_FILE = "{0085E0A6-8D34-45D7-BC5C-447E59C73D48}"
DELETABLE_TYPES = {CT_IMAGE, CT_VIDEO, CT_GENERIC_FILE}  # everything else is no file or not known to be one

LOCK = threading.RLock()
"""Serialises every WPD access of the app (re-entrant, so callers may hold it
around several steps, e.g. a whole transfer)."""
LIST_WAIT = 1.0  # list_devices() waits this long for LOCK, then answers from the last list
_last_devices: list = []
_reported: dict[str, str] = {}  # device id ("" = the list itself) -> error in the log


def _locked(method):
    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        with LOCK:
            return method(*args, **kwargs)
    return wrapper


@dataclass
class DeviceInfo:
    id: str               # WPD/PnP device id
    name: str
    manufacturer: str
    model: str
    protocol: str         # e.g. "MTP: 1.00" or "MSC:" for USB mass storage
    serial: str
    total: int | None     # sum over all storages, None if not readable
    free: int | None

    @property
    def is_mtp(self) -> bool:
        return self.protocol.strip().upper().startswith("MTP")


@dataclass
class ObjectInfo:
    id: str               # WPD object id (only valid on this device and until it is unplugged)
    name: str             # original file name if the device reports one
    size: int | None
    modified: float | None  # WPD_OBJECT_DATE_MODIFIED as epoch seconds (local time)
    is_folder: bool
    content_type: str | None = None  # WPD_OBJECT_CONTENT_TYPE


class NotDeletedError(Exception):
    """Nothing was deleted, the device was not even asked to. ``reason`` is a code for the UI."""

    def __init__(self, reason: str, detail="") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, str(detail)


class DeleteError(OSError):
    """The device answered that it did not delete the object."""

    def __init__(self, code: int) -> None:
        self.hresult = code & 0xFFFFFFFF
        super().__init__(f"the device did not delete the object (0x{self.hresult:08X})")


def hresult(exc: BaseException) -> int | None:
    """The error code of a COM error as the usual unsigned number (comtypes gives a signed one)."""
    code = getattr(exc, "hresult", None)
    if code is None:
        code = getattr(exc, "winerror", None)
    return code & 0xFFFFFFFF if isinstance(code, int) else None


# ---------------------------------------------------------------- COM plumbing
_com = None
_thread = threading.local()


def _api():
    """(comtypes, comtypes.client, api module, types module) or None."""
    global _com
    if _com is None:
        if sys.platform != "win32":
            _com = False
        else:
            try:
                import comtypes
                import comtypes.client as cc

                api = cc.GetModule("portabledeviceapi.dll")
                types = cc.GetModule("portabledevicetypes.dll")
                ole32 = ctypes.windll.ole32
                ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
                ole32.CoTaskMemFree.restype = None
                _com = (comtypes, cc, api, types)
            except Exception:  # noqa: BLE001 - no comtypes / no WPD: no devices
                log.info("WPD not available", exc_info=True)
                _com = False
    return _com or None


def available() -> bool:
    return _api() is not None


def _init_thread() -> None:
    if getattr(_thread, "ready", False):
        return
    comtypes = _api()[0]
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
    except OSError as exc:  # already initialised differently in this thread: fine
        if (getattr(exc, "winerror", 0) or 0) & 0xFFFFFFFF != RPC_E_CHANGED_MODE:
            raise
    _thread.ready = True


def _key(fmtid: str, pid: int):
    comtypes, _cc, api, _types = _api()
    k = api._tagpropertykey()
    k.fmtid = comtypes.GUID(fmtid)
    k.pid = pid
    return k


def _create(cls, interface):
    comtypes, cc, _api_mod, _types = _api()
    return cc.CreateObject(cls, clsctx=comtypes.CLSCTX_INPROC_SERVER, interface=interface)


def _keys(*keys):
    _comtypes, _cc, api, types = _api()
    coll = _create(types.PortableDeviceKeyCollection, api.IPortableDeviceKeyCollection)
    for k in keys:
        coll.Add(ctypes.byref(k))
    return coll


_UNION = "__MIDL____MIDL_itf_PortableDeviceApi_0001_00000001"  # the value in a PROPVARIANT


def _clear(pv) -> None:
    try:
        ctypes.windll.ole32.PropVariantClear(ctypes.byref(pv))
    except Exception:  # noqa: BLE001
        pass


def _items(coll) -> list[tuple[int, object]]:
    """(type, value) of everything in an IPortableDevicePropVariantCollection; only texts and errors have a value."""
    count = ctypes.c_ulong(0)
    coll.GetCount(ctypes.byref(count))
    items = []
    for i in range(count.value):
        pv = _api()[2].tag_inner_PROPVARIANT()
        coll.GetAt(i, ctypes.byref(pv))
        try:
            value = getattr(pv, _UNION)
            items.append((pv.vt, value.pwszVal if pv.vt == VT_LPWSTR else value.scode if pv.vt == VT_ERROR else None))
        finally:
            _clear(pv)
    return items


def _one_object(object_id: str):
    """An IPortableDevicePropVariantCollection with exactly this object id."""
    _comtypes, _cc, api, types = _api()
    coll = _create(types.PortableDevicePropVariantCollection, api.IPortableDevicePropVariantCollection)
    pv = api.tag_inner_PROPVARIANT()
    pv.vt = VT_LPWSTR
    getattr(pv, _UNION).pwszVal = object_id  # belongs to Python: the collection makes its own copy
    coll.Add(ctypes.byref(pv))
    if _items(coll) != [(VT_LPWSTR, object_id)]:
        raise OSError("the list of objects is not what it should be")
    return coll


def _str(values, key) -> str | None:
    try:
        return values.GetStringValue(ctypes.byref(key))
    except Exception:  # noqa: BLE001 - property missing
        return None


def _u64(values, key) -> int | None:
    try:
        return int(values.GetUnsignedLargeIntegerValue(ctypes.byref(key)))
    except Exception:  # noqa: BLE001
        return None


def _guid(values, key) -> str | None:
    try:
        return str(values.GetGuidValue(ctypes.byref(key))).upper()
    except Exception:  # noqa: BLE001
        return None


def ole_date_to_epoch(days: float) -> float | None:
    """VT_DATE (local time, days since 1899-12-30) -> epoch seconds."""
    try:
        return (datetime(1899, 12, 30) + timedelta(days=days)).timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _date(values, key) -> float | None:
    try:
        pv = values.GetValue(ctypes.byref(key))
    except Exception:  # noqa: BLE001
        return None
    try:
        if pv.vt == VT_DATE:
            return ole_date_to_epoch(float(getattr(pv, _UNION).date))
        return None
    finally:
        _clear(pv)


def _manager_string(mgr, method: str, device_id: str) -> str:
    raw = getattr(mgr, f"_IPortableDeviceManager__com_{method}")
    n = ctypes.c_ulong(0)
    raw(device_id, None, ctypes.byref(n))
    if n.value == 0:
        return ""
    buf = ctypes.create_unicode_buffer(n.value)
    raw(device_id, ctypes.cast(buf, ctypes.POINTER(ctypes.c_ushort)), ctypes.byref(n))
    return buf.value


def _device_ids(mgr) -> list[str]:
    raw = mgr._IPortableDeviceManager__com_GetDevices
    n = ctypes.c_ulong(0)
    raw(None, ctypes.byref(n))
    if n.value == 0:
        return []
    arr = (ctypes.c_void_p * n.value)()
    raw(ctypes.cast(arr, ctypes.POINTER(ctypes.c_wchar_p)), ctypes.byref(n))
    free = ctypes.windll.ole32.CoTaskMemFree
    ids = []
    for i in range(n.value):
        if arr[i]:
            ids.append(ctypes.wstring_at(arr[i]))
            free(arr[i])
    return ids


# ---------------------------------------------------------------- devices
def list_devices() -> list[DeviceInfo]:
    """All WPD devices with protocol and storage space (opened read-only).

    While another WPD access holds :data:`LOCK` (e.g. a file transfer) the
    devices found last time are returned instead of waiting for it. A list that
    failed is empty, but not remembered as "nothing connected".
    """
    if _api() is None:
        return []
    if not LOCK.acquire(timeout=LIST_WAIT):
        return list(_last_devices)
    try:
        devices = _list_devices()
        if devices is None:
            return []
        _last_devices[:] = devices
        return devices
    finally:
        LOCK.release()


def _report(key: str, level: int, text: str, exc: Exception) -> None:
    """Log an error once until it changes: the devices are listed every few seconds."""
    if _reported.get(key) != repr(exc):
        _reported[key] = repr(exc)
        log.log(level, text, exc_info=exc)


def _list_devices() -> list[DeviceInfo] | None:
    """None if Windows could not list the devices."""
    _init_thread()
    _comtypes, _cc, api, _types = _api()
    try:
        mgr = _create(api.PortableDeviceManager, api.IPortableDeviceManager)
        try:
            mgr.RefreshDeviceList()
        except Exception:  # noqa: BLE001 - only refreshes the cached list
            pass
        ids = _device_ids(mgr)
    except Exception as exc:  # noqa: BLE001
        _report("", logging.WARNING, "could not list WPD devices", exc)
        return None
    _reported.pop("", None)
    known = {d.id: d for d in _last_devices if d.protocol}
    devices = []
    for dev_id in ids:
        info = DeviceInfo(dev_id, "", "", "", "", "", None, None)
        for attr, method in (("name", "GetDeviceFriendlyName"), ("manufacturer", "GetDeviceManufacturer")):
            try:
                setattr(info, attr, _manager_string(mgr, method, dev_id))
            except Exception:  # noqa: BLE001
                pass
        try:
            with open_device(dev_id) as dev:
                props = dev.device_properties()
                info.protocol = props.get("protocol") or ""
                info.model = props.get("model") or ""
                info.serial = props.get("serial") or ""
                info.name = info.name or props.get("name") or ""
                info.total, info.free = dev.space()
            _reported.pop(dev_id, None)
        except Exception as exc:  # noqa: BLE001 - locked phone, unplugged meanwhile, ...
            _report(dev_id, logging.INFO, "could not open WPD device", exc)
            info = known.get(dev_id, info)  # still plugged in, only busy: what it said before
        devices.append(info)
    return devices


class Device:
    """A WPD device opened with GENERIC_READ. Use :func:`open_device`."""

    _access = GENERIC_READ
    _client = "SizeSeekerWeb (read-only)"

    @_locked
    def __init__(self, device_id: str) -> None:
        _init_thread()
        _comtypes, _cc, api, types = _api()
        info = _create(types.PortableDeviceValues, api.IPortableDeviceValues)
        ci = CLIENT_INFO_FMTID
        info.SetStringValue(ctypes.byref(_key(ci, 2)), self._client)
        info.SetUnsignedIntegerValue(ctypes.byref(_key(ci, 3)), 1)
        info.SetUnsignedIntegerValue(ctypes.byref(_key(ci, 4)), 0)
        info.SetUnsignedIntegerValue(ctypes.byref(_key(ci, 5)), 0)
        info.SetUnsignedIntegerValue(ctypes.byref(_key(ci, 8)), SECURITY_IMPERSONATION)
        info.SetUnsignedIntegerValue(ctypes.byref(_key(ci, 9)), self._access)
        info.SetUnsignedIntegerValue(ctypes.byref(_key(ci, 10)), FILE_SHARE_READ | FILE_SHARE_WRITE)
        self.id = device_id
        self._device = _create(api.PortableDevice, api.IPortableDevice)
        self._device.Open(device_id, info)
        self._content = self._device.Content()
        self._props = self._content.Properties()
        self._resources = None
        self._object_keys = _keys(
            _key(OBJECT_FMTID, 4), _key(OBJECT_FMTID, 12), _key(OBJECT_FMTID, 11),
            _key(OBJECT_FMTID, 19), _key(OBJECT_FMTID, 7),
        )

    @_locked
    def close(self) -> None:
        self._resources = self._props = self._content = self._object_keys = None
        if self._device is not None:
            try:
                self._device.Close()
            finally:
                self._device = None

    @_locked
    def device_properties(self) -> dict:
        d = DEVICE_FMTID
        keys = {"protocol": _key(d, 6), "manufacturer": _key(d, 7), "model": _key(d, 8),
                "serial": _key(d, 9), "name": _key(d, 12)}
        values = self._props.GetValues(ROOT, _keys(*keys.values()))
        return {name: _str(values, k) for name, k in keys.items()}

    @_locked
    def space(self) -> tuple[int | None, int | None]:
        """Capacity and free bytes summed over the storages (None if unknown)."""
        cap_key, free_key = _key(STORAGE_FMTID, 4), _key(STORAGE_FMTID, 5)
        keys = _keys(cap_key, free_key)
        total = free = None
        for oid in self._child_ids(ROOT):
            try:
                values = self._props.GetValues(oid, keys)
            except Exception:  # noqa: BLE001
                continue
            cap, fr = _u64(values, cap_key), _u64(values, free_key)
            if cap is not None:
                total = (total or 0) + cap
            if fr is not None:
                free = (free or 0) + fr
        return total, free

    def _child_ids(self, parent_id: str, batch: int = 200) -> list[str]:
        enum = self._content.EnumObjects(0, parent_id, None)
        raw_next = enum._IEnumPortableDeviceObjectIDs__com_Next
        free = ctypes.windll.ole32.CoTaskMemFree
        ids: list[str] = []
        while True:
            arr = (ctypes.c_void_p * batch)()
            fetched = ctypes.c_ulong(0)
            raw_next(batch, ctypes.cast(arr, ctypes.POINTER(ctypes.c_wchar_p)), ctypes.byref(fetched))
            for i in range(fetched.value):
                if arr[i]:
                    ids.append(ctypes.wstring_at(arr[i]))
                    free(arr[i])
            if fetched.value < batch:
                return ids

    @_locked
    def object_info(self, object_id: str) -> ObjectInfo:
        values = self._props.GetValues(object_id, self._object_keys)
        name = _str(values, _key(OBJECT_FMTID, 12)) or _str(values, _key(OBJECT_FMTID, 4)) or object_id
        ctype = _guid(values, _key(OBJECT_FMTID, 7))
        return ObjectInfo(
            id=object_id,
            name=name,
            size=_u64(values, _key(OBJECT_FMTID, 11)),
            modified=_date(values, _key(OBJECT_FMTID, 19)),
            is_folder=ctype in (CT_FOLDER, CT_FUNCTIONAL),
            content_type=ctype,
        )

    @_locked
    def children(self, parent_id: str = ROOT) -> list[ObjectInfo]:
        """Children of an object with name, size, date and folder flag.

        Children whose properties cannot be read are left out; their count is
        in :attr:`last_failures`.
        """
        result = []
        self.last_failures = 0
        for oid in self._child_ids(parent_id):
            try:
                result.append(self.object_info(oid))
            except Exception:  # noqa: BLE001
                self.last_failures += 1
        return result

    def _transfer(self):
        if self._resources is None:
            self._resources = self._content.Transfer()
        return self._resources

    def _thumbnail_key(self, object_id: str):
        _comtypes, _cc, api, _types = _api()
        coll = self._transfer().GetSupportedResources(object_id)
        count = ctypes.c_ulong(0)
        coll.GetCount(ctypes.byref(count))
        for i in range(count.value):
            k = api._tagpropertykey()
            coll.GetAt(i, ctypes.byref(k))
            if str(k.fmtid).upper() == RESOURCE_THUMBNAIL_FMTID:
                return k
        return None

    @_locked
    def thumbnail(self, object_id: str, limit: int = 4 * 1024 * 1024) -> bytes | None:
        """The device's thumbnail (JPEG for images and videos), None if it has none."""
        key = self._thumbnail_key(object_id)
        if key is None:
            return None
        return b"".join(self._read(object_id, key, limit, 64 * 1024))

    @_locked
    def duration(self, object_id: str) -> float | None:
        """WPD_MEDIA_DURATION in seconds, None if the device does not report it."""
        key = _key(MEDIA_FMTID, MEDIA_DURATION_PID)
        try:
            values = self._props.GetValues(object_id, _keys(key))
        except Exception:  # noqa: BLE001
            return None
        millis = _u64(values, key)
        return millis / 1000 if millis else None

    def read(self, object_id: str, chunk: int = CHUNK, limit: int | None = None):
        """The object's content (default resource) as a generator of blocks.

        Holds :data:`LOCK` from the first block until the generator is closed
        or exhausted: close it (in the same thread) before reading the next
        object, the device allows a single open transfer.
        """
        return self._locked_read(object_id, _key(RESOURCE_DEFAULT_FMTID, 0), limit, chunk)

    def _locked_read(self, object_id: str, key, limit: int | None, chunk: int):
        with LOCK:
            yield from self._read(object_id, key, limit, chunk)

    def _read(self, object_id: str, key, limit: int | None, chunk: int):
        _opt, stream = self._transfer().GetStream(object_id, ctypes.byref(key), STGM_READ, 0)
        raw_read = stream._ISequentialStream__com_RemoteRead
        buf = (ctypes.c_ubyte * chunk)()
        total = 0
        try:
            while limit is None or total < limit:
                want = chunk if limit is None else min(chunk, limit - total)
                got = ctypes.c_ulong(0)
                raw_read(buf, want, ctypes.byref(got))
                if got.value == 0:
                    return
                total += got.value
                yield bytes(buf[: got.value])
        finally:
            # the bound method holds a reference too; both must go
            del raw_read, stream


@contextmanager
def open_device(device_id: str):
    """Open a device read-only for the duration of the ``with`` block."""
    if _api() is None:
        raise OSError("Windows Portable Devices are not available")
    device = Device(device_id)
    try:
        yield device
    finally:
        device.close()


# ---------------------------------------------------------------- deleting
class DeletingDevice(Device):
    """A phone that is also opened for writing, to delete files. Use :func:`open_for_deleting`."""

    _access = GENERIC_READ | GENERIC_WRITE  # the phone, only to delete originals with checked copies
    _client = "SizeSeekerWeb"

    @_locked
    def delete_object(self, object_id: str, expected: ObjectInfo) -> bool:
        """Deletes one file for good. ``expected``: what this session said about it when it was looked up.

        True: the device confirmed it for this object. False: the call succeeded, but the device said
        nothing (usable) about the object. NotDeletedError: refused here, the device was not asked. Every
        other error leaves open whether the object still exists. Never call it again after an error.
        """
        if object_id == ROOT:
            raise NotDeletedError("not_a_file")
        try:
            info = self.object_info(object_id)
            objects = _one_object(object_id)
        except Exception as exc:  # noqa: BLE001 - COM errors
            raise NotDeletedError("device_error", exc) from exc
        if info.is_folder:
            raise NotDeletedError("not_a_file")
        if info.content_type not in DELETABLE_TYPES:
            raise NotDeletedError("unknown_type", info.content_type)
        if (info.name, info.size, info.modified) != (expected.name, expected.size, expected.modified):
            raise NotDeletedError("file_changed")
        results = ctypes.POINTER(_api()[2].IPortableDevicePropVariantCollection)()
        # one original on the phone, never with children; raises if the call as a whole fails
        code = self._content._IPortableDeviceContent__com_Delete(DELETE_NO_RECURSION, objects, ctypes.byref(results))
        items = _items(results) if results else []
        for kind, value in items:
            if kind == VT_ERROR and value != 0:
                raise DeleteError(value)
        return code == 0 and items == [(VT_ERROR, 0)]


@contextmanager
def open_for_deleting(device_id: str):
    """Open a phone for the duration of the ``with`` block so that single files can be deleted.

    Only for the last step of moving files. Refuses everything that is not an MTP device: Windows
    lists USB drives among the portable devices as well.
    """
    if _api() is None:
        raise OSError("Windows Portable Devices are not available")
    with LOCK:
        with open_device(device_id) as device:  # asks read-only first
            protocol = device.device_properties().get("protocol") or ""
        if not protocol.strip().upper().startswith("MTP"):
            raise OSError("not an MTP device")
        device = DeletingDevice(device_id)
    try:
        yield device
    finally:
        device.close()
