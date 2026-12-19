#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Xaloqi
"""The DoIP guest's native_sim check over a real TAP, in one command.

    python3 scripts/tap_check.py            # build, boot, check (needs west + a Zephyr SDK)
    python3 scripts/tap_check.py --exe PATH # check an already built zephyr.exe

Builds native_sim with boards/native_sim_doip.conf + boards/native_sim_doip_tap.conf,
then runs the ECU and the tester inside `unshare -rn` (a private network namespace
with a user namespace: no sudo, nothing on the host's network is touched). Needs
`ip` (iproute2), /dev/net/tun, and `pip install xaloqi-tester` for the SecurityAccess key.

Checks, over DoIP: routing activation, 22 F190, 10 03, SecurityAccess (27 01/02, level 1),
DoorLockAll and WindowCalibrate start, then 100+ interleaved 22 F190 reads while polling
the calibration result (31 03 0421) until it reports a learned range of 0..100, then 19 02
and 11 01 (the ECU must answer 51 01 and the process must exit). This is the check that
shows bcm_state_monitor_tick() still runs in the executor's after-pass hook under load
(src/main_doip.c, #77). Exit 0 = all pass. 2 = could not set up.
"""
import argparse
import os
import shutil
import socket
import struct
import subprocess
import sys
import time

SA, TA = 0x0E00, 0xE400
ECU_IP, HOST_IP, PORT = "192.0.2.1", "192.0.2.2", 13400
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# 0x02 = the DoIP protocol version EDS sends by default. A server supports one version only
# (ISO 13400-2 DoIP-195, EDS#777): if the image is built with another, change it here too.
def frame(ptype, payload):
    return struct.pack(">BBHI", 0x02, 0xFD, ptype, len(payload)) + payload


def recv_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise EOFError("connection closed")
        b += c
    return b


def rx(s):
    h = recv_exact(s, 8)
    p = recv_exact(s, struct.unpack(">I", h[4:])[0])
    return struct.unpack(">H", h[2:4])[0], p


def uds(s, req):
    s.sendall(frame(0x8001, struct.pack(">HH", SA, TA) + req))
    while True:
        ptype, p = rx(s)
        if ptype != 0x8001:            # 0x8002 is the DoIP ACK
            continue
        r = p[4:]
        if r[:1] == b"\x7f" and r[2:3] == b"\x78":   # responsePending
            continue
        return r


def run_checks():
    from xaloqi.tester._security import derive_key
    fails = []

    def check(name, ok, detail=""):
        print(("PASS " if ok else "FAIL ") + name, detail, flush=True)
        if not ok:
            fails.append(name)

    s = socket.create_connection((ECU_IP, PORT), timeout=10)
    s.sendall(frame(0x0005, struct.pack(">HB", SA, 0) + b"\0" * 4))
    _, p = rx(s)
    check("routing activation", p[4] == 0x10, "code 0x%02x" % p[4])
    r = uds(s, b"\x22\xf1\x90"); check("22 F190", r[:3] == b"\x62\xf1\x90", r.hex(" "))
    r = uds(s, b"\x10\x03");     check("10 03", r[:2] == b"\x50\x03", r.hex(" "))
    seed = uds(s, b"\x27\x01");  check("27 01 seed", seed[:2] == b"\x67\x01", seed.hex(" "))
    r = uds(s, b"\x27\x02" + derive_key(seed[2:], 1, quiet=True))
    check("27 02 key", r[:2] == b"\x67\x02", r.hex(" "))
    r = uds(s, b"\x31\x01\x04\x20"); check("DoorLockAll start", r[:4] == b"\x71\x01\x04\x20", r.hex(" "))
    r = uds(s, b"\x31\x01\x04\x21"); check("WindowCalibrate start", r[:4] == b"\x71\x01\x04\x21", r.hex(" "))

    t0, reads, bad, res, done = time.time(), 0, 0, b"", False
    while time.time() - t0 < 10 and not done:
        for _ in range(16):
            x = uds(s, b"\x22\xf1\x90")
            reads += 1
            bad += x[:3] != b"\x62\xf1\x90"
        res = uds(s, b"\x31\x03\x04\x21")
        done = len(res) >= 7 and res[-2] == 0 and res[-1] == 100   # learned min 0, max 100
    check("calibration learned 0..100 (%.2f s)" % (time.time() - t0), done, res.hex(" "))
    check("all %d interleaved reads answered" % reads, bad == 0 and reads >= 100)
    r = uds(s, b"\x19\x02\xff"); check("19 02", r[:2] == b"\x59\x02", r.hex(" "))
    r = uds(s, b"\x11\x01");     check("11 01 positive", r[:2] == b"\x51\x01", r.hex(" "))
    return fails


def inside_namespace(exe):
    sh = lambda *a: subprocess.run(a, check=True)
    sh("ip", "link", "set", "lo", "up")
    ecu = subprocess.Popen([exe, "-seed=1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):            # the ECU creates zeth when it starts
            if subprocess.run(["ip", "link", "show", "zeth"], capture_output=True).returncode == 0:
                break
            time.sleep(0.1)
        else:
            print("FAIL: the ECU did not create zeth (no /dev/net/tun, or the build lacks the TAP conf)")
            return 2
        sh("ip", "addr", "add", HOST_IP + "/24", "dev", "zeth")
        sh("ip", "link", "set", "zeth", "up")
        deadline = time.time() + 15
        while True:                    # boot and net init take a moment
            try:
                socket.create_connection((ECU_IP, PORT), timeout=2).close()
                break
            except OSError:
                if time.time() > deadline:
                    print("FAIL: ECU not reachable at %s:%d" % (ECU_IP, PORT))
                    return 1
                time.sleep(0.3)
        fails = run_checks()
        try:
            ecu.wait(timeout=5)        # 11 01 -> sys_arch_reboot -> native_sim exits
            print("PASS ECU process exited after 11 01")
        except subprocess.TimeoutExpired:
            print("FAIL ECU process still running after 11 01")
            fails.append("reset")
        print("TAP CHECK:", "FAIL " + ", ".join(fails) if fails else "PASS")
        return 1 if fails else 0
    finally:
        if ecu.poll() is None:
            ecu.kill()


def build(build_dir):
    cmd = ["west", "build", "-b", "native_sim", "-d", build_dir, REPO, "--", "-DDIAG_DOIP_ONLY_BUILD=ON",
           "-DEXTRA_CONF_FILE=boards/native_sim_doip.conf;boards/native_sim_doip_tap.conf"]
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=REPO)
    return os.path.join(build_dir, "zephyr", "zephyr.exe")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--exe", help="a zephyr.exe built with the TAP conf (skips the build)")
    ap.add_argument("--build-dir", default=os.path.join(REPO, "build-tap"))
    ap.add_argument("--in-namespace", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.in_namespace:
        return inside_namespace(a.exe)
    for tool in ("ip", "unshare"):
        if not shutil.which(tool):
            print("FAIL: %s not found (apt install iproute2 util-linux)" % tool); return 2
    try:
        import xaloqi.tester._security  # noqa: F401
    except ImportError:
        print("FAIL: pip install xaloqi-tester (the SecurityAccess key derivation)"); return 2
    exe = a.exe or build(a.build_dir)
    return subprocess.run(["unshare", "-rn", sys.executable, os.path.abspath(__file__),
                           "--in-namespace", "--exe", os.path.abspath(exe)]).returncode


if __name__ == "__main__":
    sys.exit(main())
