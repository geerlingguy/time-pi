#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Show or set a NetTimeLogic PPS Analyzer's IP address, stored in its shield's EEPROM.

UNTESTED on real hardware. It follows the "Write MAC + IP" button on the Calibrate tab of NetTimeLogic's
UniversalPpsAnalyzer app (CalibrateTab/Upa_CalibrateTab.cpp, ConfigTab/Upa_ConfigTab.cpp, LGPL), but
verify it on a spare setup before relying on it. See README.md.

Usage: pps_analyzer_set_ip.py udp:192.168.1.128 [10.0.2.90] [--mac 4e:54:4c:10:00:00]
"""

import argparse
import ipaddress
import sys
import time

from pps_analyzer import LinkError, open_link

I2C_CORE_TYPE = 10001  # in the analyzer's config table at address 0, one 16-byte block per core
EEPROM = 0x50          # I2C address of the shield's EEPROM
REG_CONTROL, REG_CHIP, REG_ADDR, REG_DATA = 0x0, 0x4, 0x8, 0xC
MAC_BYTES, IP_BYTES = range(32, 38), range(40, 44)
DEFAULT_MAC = "4e:54:4c:10:00:00"  # what the analyzer uses with a blank EEPROM


def find_i2c(link):
    for i in range(256):
        kind = link.read(i * 16)
        if kind == 0:
            break
        if kind >> 16 == I2C_CORE_TYPE:
            return link.read(i * 16 + 4)
    raise LinkError("no I2C core in the analyzer's config table")


def eeprom(link, base, addr, data=None):
    """Read (data None) or write one EEPROM byte, polling the I2C core until it's done."""
    write = data is not None
    link.write(base + REG_CHIP, EEPROM)
    link.write(base + REG_ADDR, addr)
    if write:
        link.write(base + REG_DATA, data)
    link.write(base + REG_CONTROL, 1 if write else 2)
    done = 0x10000000 if write else 0x20000000
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        ctrl = link.read(base + REG_CONTROL)
        if ctrl & (done | 3) == done:
            if ctrl & 0x40000000:
                link.write(base + REG_CONTROL, 0)
                raise LinkError(f"EEPROM {'write' if write else 'read'} error at byte {addr}")
            return None if write else link.read(base + REG_DATA) & 0xFF
    link.write(base + REG_CONTROL, 0)
    raise LinkError(f"EEPROM {'write' if write else 'read'} timed out at byte {addr}")


def show(link, base):
    mac = ":".join(f"{eeprom(link, base, a):02x}" for a in MAC_BYTES)
    ip = ".".join(str(eeprom(link, base, a)) for a in IP_BYTES)
    print(f"EEPROM MAC {mac}, IP {ip}")
    return mac, ip


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    p.add_argument("connection", help="udp:<current IP> or serial:<device>")
    p.add_argument("new_ip", nargs="?", type=ipaddress.IPv4Address, help="IP to write (omit to only show it)")
    p.add_argument("--mac", help=f"MAC to write too (default: {DEFAULT_MAC} if the stored one is blank)")
    p.add_argument("--baud", type=int, default=1000000, help="serial baud rate to try first")
    args = p.parse_args()
    link = open_link({"connection": args.connection, "baud": args.baud})
    try:
        link.cmd("CC")
        base = find_i2c(link)
        mac, _ = show(link, base)
        if args.new_ip:
            if not args.mac and mac in ("ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"):
                args.mac = DEFAULT_MAC
            if args.mac:
                mac_bytes = bytes.fromhex(args.mac.replace(":", ""))
                if len(mac_bytes) != 6:
                    raise ValueError(f"{args.mac} isn't a MAC address")
                for a, b in zip(MAC_BYTES, mac_bytes):
                    eeprom(link, base, a, b)
            for a, b in zip(IP_BYTES, args.new_ip.packed):
                eeprom(link, base, a, b)
            if show(link, base) != ((args.mac or mac).lower(), str(args.new_ip)):
                sys.exit("Read-back doesn't match what was written.")
            print("Written. Power-cycle the analyzer to use the new IP.")
    finally:
        link.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, LinkError, ValueError) as e:
        sys.exit(f"Error: {e}")
