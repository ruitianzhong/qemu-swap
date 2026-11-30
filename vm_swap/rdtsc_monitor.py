#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 guest 内定时打印 RDTSC 及相关时钟, 用于观察 pause/resume 是否冻结 TSC。

用法(guest 内, 建议 root; rdtscp 本身不需要 root, MSR 回退需要):
    python3 rdtsc_monitor.py
    python3 rdtsc_monitor.py --interval 0.5
    python3 rdtsc_monitor.py --interval 0.2 --count 100
    python3 rdtsc_monitor.py --tsc-hz 2100000000

每行输出:
    mono/boot/real: guest 的 CLOCK_MONOTONIC / BOOTTIME / REALTIME
    tsc:            原始 RDTSC 值, 括号内为按校准频率换算的秒数
    dTSC/dMONO:     与上一次打印之间的差值
    jump = dTSC - dMONO

判读:
    - jump ≈ 0            TSC 与 CLOCK_MONOTONIC 同步, pause 期间 TSC 被冻结
    - jump ≈ pause 时长   TSC 在 pause 期间继续走(未启用 x-freeze-tsc)
    - jump 为明显负值     TSC 被回拨(例如 resume 瞬间的 offset 调整)

TSC 读取顺序:
    1) rdtscp 指令(ctypes + mmap, 无需 root)
    2) /dev/cpu/0/msr 的 MSR_IA32_TSC(0x10), 需要 root + msr 模块
"""
import argparse
import ctypes
import mmap
import os
import struct
import subprocess
import sys
import time

# rdtscp; shl rdx, 32; or rax, rdx; ret
_RDTSCP_CODE = bytes.fromhex("0f3148c1e2204809d0c3")
_CLOCK_BOOTTIME = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)


class TscReader:
    def __init__(self):
        self._impl = None
        self._mm = None
        self._fn = None
        self._fd = None
        try:
            self._mm = mmap.mmap(
                -1, len(_RDTSCP_CODE),
                prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
            self._mm.write(_RDTSCP_CODE)
            self._fn = ctypes.CFUNCTYPE(ctypes.c_uint64)(
                ctypes.addressof(ctypes.c_char.from_buffer(self._mm)))
            self._impl = "rdtscp"
            return
        except Exception:
            self._mm = None

        # 回退: 读 MSR_IA32_TSC。先尝试加载 msr 模块, 并固定到 CPU0,
        # 避免在 vCPU 之间迁移时读到不同 TSC。
        if not os.path.exists("/dev/cpu/0/msr"):
            subprocess.run(["modprobe", "msr"],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        try:
            os.sched_setaffinity(0, {0})
        except Exception:
            pass
        try:
            self._fd = os.open("/dev/cpu/0/msr", os.O_RDONLY)
        except Exception as e:
            raise SystemExit(
                "无法读取 TSC: rdtscp 不可用, 且 /dev/cpu/0/msr 打不开 "
                f"({e}); 请检查 python3/mmap 或执行 modprobe msr")
        self._impl = "msr:0x10"

    def read(self):
        if self._impl == "rdtscp":
            return self._fn()
        return struct.unpack("<Q", os.pread(self._fd, 8, 0x10))[0]

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def calibrate(reader, seconds=1.0):
    """用 CLOCK_MONOTONIC 校准 TSC 频率(Hz)。"""
    t0 = reader.read()
    m0 = time.clock_gettime(time.CLOCK_MONOTONIC)
    time.sleep(seconds)
    t1 = reader.read()
    m1 = time.clock_gettime(time.CLOCK_MONOTONIC)
    dm = m1 - m0
    if dm <= 0:
        raise SystemExit("校准失败: CLOCK_MONOTONIC 在 1s 内没有前进")
    return (t1 - t0) / dm


def fmt_real(ns):
    sec = ns / 1e9
    frac = int(ns % 1_000_000_000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(sec)) + f".{frac:09d}"


def main():
    ap = argparse.ArgumentParser(
        description="在 guest 内定时打印 RDTSC, 观察 pause/resume 是否冻结 TSC")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="打印间隔秒数(默认 1.0)")
    ap.add_argument("--count", type=int, default=0,
                    help="打印次数, 0=一直打印(默认 0)")
    ap.add_argument("--tsc-hz", type=float, default=None,
                    help="直接指定 TSC 频率(Hz), 跳过 1s 校准")
    ap.add_argument("--threshold", type=float, default=0.05,
                    help="判定 JUMP/REWIND 的阈值秒数(默认 0.05)")
    args = ap.parse_args()

    reader = TscReader()
    try:
        hz = args.tsc_hz or calibrate(reader)
        cs = "unknown"
        try:
            with open("/sys/devices/system/clocksource/"
                      "clocksource0/current_clocksource") as f:
                cs = f.read().strip()
        except OSError:
            pass
        print(f"# clocksource: {cs}", flush=True)
        print(f"# tsc source: {reader._impl}", flush=True)
        print(f"# tsc rate: {hz / 1e9:.3f} GHz", flush=True)
        print(f"# interval: {args.interval:.3f}s", flush=True)

        prev = None
        i = 0
        while args.count == 0 or i < args.count:
            tsc = reader.read()
            mono = time.clock_gettime(time.CLOCK_MONOTONIC)
            boot = time.clock_gettime(_CLOCK_BOOTTIME)
            real = time.clock_gettime(time.CLOCK_REALTIME)
            if prev is None:
                print(f"mono={mono:.6f} boot={boot:.6f} "
                      f"real={fmt_real(real * 1e9)} tsc={tsc} "
                      f"({tsc / hz:.6f}s) dTSC=+0.000000 "
                      f"dMONO=+0.000000 jump=+0.000000", flush=True)
            else:
                dtsc = (tsc - prev[0]) / hz
                dmono = mono - prev[1]
                jump = dtsc - dmono
                mark = ""
                if jump > args.threshold:
                    mark = f"  JUMP +{jump:.3f}s (TSC 比 MONOTONIC 多走了)"
                elif jump < -args.threshold:
                    mark = f"  REWIND {jump:+.3f}s (TSC 被回拨)"
                print(f"mono={mono:.6f} boot={boot:.6f} "
                      f"real={fmt_real(real * 1e9)} tsc={tsc} "
                      f"({tsc / hz:.6f}s) dTSC={dtsc:+.6f} "
                      f"dMONO={dmono:+.6f} jump={jump:+.6f}{mark}",
                      flush=True)
            prev = (tsc, mono)
            i += 1
            if args.count == 0 or i < args.count:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        reader.close()


if __name__ == "__main__":
    main()
