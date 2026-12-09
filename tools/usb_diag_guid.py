"""诊断 DHO924S:用所有可能的接口 GUID 枚举并尝试 WinUsb_Initialize(只读)。

把输出整段发回即可判断该用哪个 GUID 修代码。
"""
import ctypes
import sys
import winreg
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dho_capture import usbtmc as u

api = u._WinUsbApi()
s = api.setupapi


def enum_and_test(guid_str: str, label: str) -> bool:
    try:
        guid = u._guid_from_string(guid_str)
    except Exception as exc:
        print(f"\n=== {label} ===  GUID 解析失败: {exc}")
        return False
    info_set = s.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, u._DIGCF_PRESENT | u._DIGCF_DEVICEINTERFACE
    )
    print(f"\n=== {label} === {guid_str}")
    if info_set in (None, u._INVALID_HANDLE_VALUE):
        print("  SetupDiGetClassDevs 失败")
        return False
    idx = 0
    found = 0
    any_ok = False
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
        print("  [设备]", path)
        ctypes.set_last_error(0)
        h = api.kernel32.CreateFileW(
            path, u._GENERIC_READ | u._GENERIC_WRITE,
            u._FILE_SHARE_READ | u._FILE_SHARE_WRITE, None,
            u._OPEN_EXISTING, u._FILE_ATTRIBUTE_NORMAL, None,
        )
        print("    CreateFile:", hex(h), "err=", ctypes.get_last_error())
        if h in (None, u._INVALID_HANDLE_VALUE):
            continue
        ih = ctypes.c_void_p()
        ctypes.set_last_error(0)
        ok = api.winusb.WinUsb_Initialize(h, ctypes.byref(ih))
        print("    WinUsb_Initialize:", bool(ok), "err=", ctypes.get_last_error() if not ok else 0)
        if ok:
            any_ok = True
            desc = u._USBDeviceDescriptor()
            t = ctypes.c_ulong(0)
            gok = api.winusb.WinUsb_GetDescriptor(
                ih, 1, 0, 0, ctypes.byref(desc), ctypes.sizeof(desc), ctypes.byref(t)
            )
            print(f"    Descriptor: {bool(gok)} VID={desc.idVendor:04X} PID={desc.idProduct:04X}")
            api.winusb.WinUsb_Free(ih)
        api.kernel32.CloseHandle(h)
    s.SetupDiDestroyDeviceInfoList(info_set)
    print(f"  共 {found} 个匹配接口, 可初始化={any_ok}")
    return any_ok


# 1) 标准 USB 设备接口 GUID（项目当前写死的）
enum_and_test(u._GUID_USB_DEVICE, "标准 USB 设备 GUID")

# 2) 从注册表读 Zadig 注册的 DeviceInterfaceGUIDs
reg_guids: list[str] = []
try:
    base = r"SYSTEM\CurrentControlSet\Enum\USB\VID_1AB1&PID_044C"
    key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    i = 0
    while True:
        try:
            sub = winreg.EnumKey(key, i)
        except OSError:
            break
        i += 1
        try:
            dk = winreg.OpenKey(key, sub + r"\Device Parameters")
            try:
                val, _ = winreg.QueryValueEx(dk, "DeviceInterfaceGUIDs")
                if isinstance(val, (list, tuple)):
                    reg_guids.extend(v for v in val if isinstance(v, str))
                elif isinstance(val, str):
                    reg_guids.append(val)
            except OSError:
                pass
            winreg.CloseKey(dk)
        except OSError:
            pass
    winreg.CloseKey(key)
except Exception as exc:
    print("注册表读取失败:", exc)

print("\n注册表 DeviceInterfaceGUIDs:", reg_guids)
for g in dict.fromkeys(reg_guids):  # 去重保序
    enum_and_test(g, "注册表 GUID")
