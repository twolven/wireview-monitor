"""CPU/GPU/RAM readings straight from Windows and the NVIDIA driver (no MSI Afterburner).

Sources, all read-only and unprivileged:
- CPU usage: GetSystemTimes deltas.  RAM: GlobalMemoryStatusEx.
- CPU clock: PDH '% Processor Performance' x 'Processor Frequency'.
- CPU power: PDH 'Energy Meter(RAPL_Package0_PKG)\\Power' (milliwatts).
- GPU usage/VRAM/clocks/temperature/power: NVML (nvml.dll).
- GPU core voltage: NVAPI ClientVoltRailsGetStatus (0x465F9BCF), microvolts at offset 40.
- CPU temperature: Ryzen Tctl from C:\\ProgramData\\CpuTempBridge\\cputemp.json, written once a second
  by the elevated CpuTempBridge task via the signed PawnIO driver.
  If the file is missing or stale the tile shows a dash.

read() returns {Afterburner-style source name: dict(value, min, max)}; keys keep the old
'GPU2 ...' names so monitor.pyw is unchanged.  Values refresh at most once per second.
"""
import ctypes as c
from ctypes import wintypes as w
import json
import logging
import os
from pathlib import Path
import time

log = logging.getLogger(__name__)
PERIOD = 1.0


class _FileTime(c.Structure):
    _fields_ = [('lo', w.DWORD), ('hi', w.DWORD)]

    def value(self):
        return (self.hi << 32) | self.lo


class _MemStatus(c.Structure):
    _fields_ = [('dwLength', w.DWORD), ('dwMemoryLoad', w.DWORD), ('ullTotalPhys', c.c_ulonglong),
                ('ullAvailPhys', c.c_ulonglong), ('ullTotalPageFile', c.c_ulonglong), ('ullAvailPageFile', c.c_ulonglong),
                ('ullTotalVirtual', c.c_ulonglong), ('ullAvailVirtual', c.c_ulonglong), ('ullAvailExtendedVirtual', c.c_ulonglong)]


class _PdhValue(c.Structure):
    _fields_ = [('CStatus', w.DWORD), ('pad', w.DWORD), ('doubleValue', c.c_double)]


class _Util(c.Structure):
    _fields_ = [('gpu', c.c_uint), ('memory', c.c_uint)]


class _Mem(c.Structure):
    _fields_ = [('total', c.c_ulonglong), ('free', c.c_ulonglong), ('used', c.c_ulonglong)]


class _Pdh:
    COUNTERS = {
        'perf': r'\Processor Information(_Total)\% Processor Performance',
        'freq': r'\Processor Information(_Total)\Processor Frequency',
        'pkg_mw': r'\Energy Meter(RAPL_Package0_PKG)\Power',
    }

    def __init__(self):
        self.dll = c.WinDLL('pdh')
        self.query = c.c_void_p()
        if self.dll.PdhOpenQueryW(None, None, c.byref(self.query)):
            raise OSError('PdhOpenQuery failed')
        self.handles = {}
        for key, path in self.COUNTERS.items():
            handle = c.c_void_p()
            if self.dll.PdhAddEnglishCounterW(self.query, path, None, c.byref(handle)) == 0:
                self.handles[key] = handle
        self.dll.PdhCollectQueryData(self.query)

    def read(self):
        self.dll.PdhCollectQueryData(self.query)
        out = {}
        for key, handle in self.handles.items():
            value = _PdhValue()
            if self.dll.PdhGetFormattedCounterValue(handle, 0x200, None, c.byref(value)) == 0 and value.CStatus in (0, 1):
                out[key] = value.doubleValue
        return out


class _Nvml:
    def __init__(self):
        self.dll = c.WinDLL('nvml.dll')
        if self.dll.nvmlInit_v2():
            raise OSError('nvmlInit failed')
        self.handle = c.c_void_p()
        if self.dll.nvmlDeviceGetHandleByIndex_v2(0, c.byref(self.handle)):
            raise OSError('no NVIDIA GPU')

    def _uint(self, fn, *args):
        value = c.c_uint()
        return value.value if getattr(self.dll, fn)(self.handle, *args, c.byref(value)) == 0 else None

    def read(self):
        out = {}
        util = _Util()
        if self.dll.nvmlDeviceGetUtilizationRates(self.handle, c.byref(util)) == 0:
            out['GPU2 usage'] = (util.gpu, 0, 100)
        mem = _Mem()
        if self.dll.nvmlDeviceGetMemoryInfo(self.handle, c.byref(mem)) == 0:
            out['GPU2 memory usage'] = (mem.used / 2**20, 0, mem.total / 2**20)
        for name, args in (('GPU2 core clock', (0,)), ('GPU2 memory clock', (2,)), ('GPU2 temperature', (0,))):
            fn = 'nvmlDeviceGetTemperature' if name.endswith('temperature') else 'nvmlDeviceGetClockInfo'
            value = self._uint(fn, *args)
            if value is not None:
                out[name] = (value, 0, 0)
        milliwatts = self._uint('nvmlDeviceGetPowerUsage')
        if milliwatts is not None:
            out['GPU2 power'] = (milliwatts / 1000, 0, 0)
        return out


class _NvVolt:
    def __init__(self):
        nv = c.WinDLL('nvapi64.dll')
        qi = nv.nvapi_QueryInterface
        qi.restype, qi.argtypes = c.c_void_p, [c.c_uint]
        if c.CFUNCTYPE(c.c_int)(qi(0x0150E828))():
            raise OSError('NvAPI_Initialize failed')
        gpus, count = (c.c_void_p * 64)(), c.c_uint()
        c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(qi(0xE5AC921F))(c.byref(gpus), c.byref(count))
        if not count.value:
            raise OSError('no NVAPI GPU')
        self.gpu = gpus[0]
        self.fn = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(qi(0x465F9BCF))

    def read(self):
        buf = (c.c_uint32 * 19)()
        buf[0] = 0x4C | (1 << 16)
        if self.fn(self.gpu, c.byref(buf)) == 0 and 300000 <= buf[10] <= 1500000:
            return {'GPU2 voltage': (buf[10] / 1e6, 0, 0)}
        return {}


CPU_TEMP_FILE = Path(os.environ.get('ProgramData', r'C:\ProgramData')) / 'CpuTempBridge' / 'cputemp.json'


def _cpu_temp():
    """Ryzen Tctl published by the CpuTempBridge task (PawnIO); None if missing or older than 5 s."""
    try:
        data = json.loads(CPU_TEMP_FILE.read_text(encoding='utf-8'))
        if abs(time.time() - data['time']) <= 5:
            return float(data['tctl_c'])
    except (OSError, ValueError, KeyError):
        pass
    return None


class Sensors:
    def __init__(self):
        self.kernel = c.WinDLL('kernel32')
        self.cpu_prev = None
        self.cache, self.stamp = None, 0.0
        self.sources = {}
        for key, factory in (('pdh', _Pdh), ('nvml', _Nvml), ('volt', _NvVolt)):
            try:
                self.sources[key] = factory()
            except Exception as error:  # a missing driver just blanks those tiles
                log.warning('sysmon: %s unavailable: %s', key, error)

    def _cpu_usage(self):
        idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
        if not self.kernel.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)):
            return None
        now = (idle.value(), kernel.value() + user.value())
        prev, self.cpu_prev = self.cpu_prev, now
        if not prev or now[1] == prev[1]:
            return None
        return max(0.0, min(100.0, 100.0 * (1 - (now[0] - prev[0]) / (now[1] - prev[1]))))

    def _sample(self):
        out = {}
        usage = self._cpu_usage()
        if usage is not None:
            out['CPU usage'] = (usage, 0, 100)
        mem = _MemStatus(); mem.dwLength = c.sizeof(mem)
        if self.kernel.GlobalMemoryStatusEx(c.byref(mem)):
            out['RAM usage'] = ((mem.ullTotalPhys - mem.ullAvailPhys) / 2**20, 0, mem.ullTotalPhys / 2**20)
        if 'pdh' in self.sources:
            pdh = self.sources['pdh'].read()
            if 'perf' in pdh and 'freq' in pdh:
                out['CPU clock'] = (pdh['freq'] * pdh['perf'] / 100, 0, 0)
            if 'pkg_mw' in pdh:
                out['CPU power'] = (pdh['pkg_mw'] / 1000, 0, 0)
        temp = _cpu_temp()
        if temp is not None:
            out['CPU temperature'] = (temp, 0, 0)
        for key in ('nvml', 'volt'):
            if key in self.sources:
                try:
                    out.update(self.sources[key].read())
                except Exception as error:
                    log.warning('sysmon: %s read failed: %s', key, error)
        return {name: dict(value=v, min=lo, max=hi) for name, (v, lo, hi) in out.items()}

    def read(self):
        """Latest readings (refreshed at most once per second), or None if nothing is readable."""
        now = time.monotonic()
        if now - self.stamp >= PERIOD:
            self.stamp = now
            try:
                self.cache = self._sample() or None
            except Exception as error:
                log.warning('sysmon: sample failed: %s', error)
                self.cache = None
        return self.cache

    def close(self):
        pass
