"""诊断 DHO924S 的 WinUSB 枚举与初始化状态（只读，不改变设备）。"""
import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dho_capture import usbtmc as u

api = u._WinUsbApi()
s = api.setupapi
guid = u._guid_from_string(u._GUID_USB_DEVICE)
info_set = s.SetupDiGetClassDevsW(
    ctypes.byref(guid), None, None, u._DIGCF_PRESENT | u._DIGCF_DEVICEINTERFACE
)
print("SetupDiGetClassDevs:", hex(info_set))
idx = 0
found = 0
while idx < 500:
    it = u._SPDeviceInterfaceData()
    it.cbSize = ctypes.sizeof(it)
    if not s.SetupDiEnumDeviceInterfaces(info_set, None, ctypes.byref(guid), idx, ctypes.byref(it)):
        break
    idx += 1
    req = ctypes.c_ulong(0)
    s.SetupDiGetDeviceInterfaceDetailW(info_set, ctypes.byref(it), None, 0, ctypes.byref(req), None)
    if not req.value:
        continue
    buf = ctypes.create_string_buffer(req.value)
    d = ctypes.cast(buf, ctypes.POINTER(u._SPDeviceInterfaceDetailDataW))
    d.contents.cbSize = ctypes.sizeof(u._SPDeviceInterfaceDetailDataW)
    if not s.SetupDiGetDeviceInterfaceDetailW(info_set, ctypes.byref(it), d, req.value, ctypes.byref(req), None):
        continue
    path = ctypes.cast(
        ctypes.addressof(d.contents) + ctypes.sizeof(ctypes.c_ulong), ctypes.c_wchar_p
    ).value
    if not path or "vid_1ab1&pid_044c" not in path.lower():
        continue
    found += 1
    print("\n[设备]", path)
    ctypes.set_last_error(0)
    h = api.kernel32.CreateFileW(
        path, u._GENERIC_READ | u._GENERIC_WRITE,
        u._FILE_SHARE_READ | u._FILE_SHARE_WRITE, None,
        u._OPEN_EXISTING, u._FILE_ATTRIBUTE_NORMAL, None,
    )
    print("  CreateFile:", hex(h) if h else h, "err=", ctypes.get_last_error())
    if h in (None, u._INVALID_HANDLE_VALUE):
        continue
    ih = ctypes.c_void_p()
    ctypes.set_last_error(0)
    ok = api.winusb.WinUsb_Initialize(h, ctypes.byref(ih))
    print("  WinUsb_Initialize:", ok, "err=", ctypes.get_last_error() if not ok else 0)
    if ok:
        desc = u._USBDeviceDescriptor()
        t = ctypes.c_ulong(0)
        gok = api.winusb.WinUsb_GetDescriptor(
            ih, 1, 0, 0, ctypes.byref(desc), ctypes.sizeof(desc), ctypes.byref(t)
        )
        print(f"  GetDescriptor: {gok}  VID={desc.idVendor:04X}  PID={desc.idProduct:04X}")
        iface = u._USBInterfaceDescriptor()
        qok = api.winusb.WinUsb_QueryInterfaceSettings(ih, 0, ctypes.byref(iface))
        print(f"  Interface: class={iface.bInterfaceClass:02X} sub={iface.bInterfaceSubClass:02X} endpoints={iface.bNumEndpoints}")
        api.winusb.WinUsb_Free(ih)
    api.kernel32.CloseHandle(h)
s.SetupDiDestroyDeviceInfoList(info_set)
print(f"\n共找到 {found} 个 DHO924S 接口")
