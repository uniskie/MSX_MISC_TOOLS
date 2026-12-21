#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MSXCA_SMFC_TOOL.py - Simple Mega Flash Cartridge Reader/Writer
for MSXPLAYer Game Cartridge Adapter (MSXCR)

References:
  - ROMWRT by Takayuki Hara (HRA!)
  - MSXPLAYer Game Cartridge Adapter (MSXCR) by @v9938
"""

import hashlib
import os
import re
import sys
import time
from typing import Optional

import serial
import serial.tools.list_ports

# ============================================================================
# Constants
# ============================================================================

TOOL_VERSION = "1.06"
MIN_RMRD_FW_DATE = 20260531
TIMEOUT_MS = 5000
WRITE_CHUNK_BYTES = 512   # 512 bytes per BSCR batch (max ~16KB script)
SRAM_SIZE = 0x2000        # 8KB SRAM
SPON_STABILIZE_SEC = 0.3  # Wait for cartridge voltage supervisor IC release

# Flash ROM Command Addresses (Simple Mega Flash Cartridge: Page0)
FLASH_CMD_AA = 0x2AAA
FLASH_CMD_55 = 0x3555

# Flash ROM IDs
MID_SST = 0xBF
DID_SST39SF010A = 0xB5
DID_SST39SF020A = 0xB6
DID_SST39SF040 = 0xB7

SST_DEVICE_NAMES = {
    DID_SST39SF010A: "SST39SF010A",
    DID_SST39SF020A: "SST39SF020A",
    DID_SST39SF040: "SST39SF040",
}

# Bank Registers
A8_BANK0_REG = 0x6000
A8_BANK1_REG = 0x6800
A8_BANK2_REG = 0x7000
A8_BANK3_REG = 0x7800

A16_BANK0_REG = 0x6000
A16_BANK1_REG = 0x7000

K8_BANK1_REG = 0x6000
K8_BANK2_REG = 0x8000
K8_BANK3_REG = 0xA000

# ROM Mapper Types (compatible with ROMWRT /T0, /T1, /T2)
ROM_TYPE_NONE = 0xFF
ROM_TYPE_A8 = 0
ROM_TYPE_A16 = 1
ROM_TYPE_K8 = 2

ROM_TYPE_NAMES = {
    ROM_TYPE_A8: "ASCII-8K mapper",
    ROM_TYPE_A16: "ASCII-16K mapper",
    ROM_TYPE_K8: "Konami8 mapper",
}

CAPACITY_NAMES = {
    16: "1Mbits(128KB)",
    32: "2Mbits(256KB)",
    64: "4Mbits(512KB)",
}

MAPPER_ALIASES = {
    "0": ROM_TYPE_A8,
    "A8": ROM_TYPE_A8,
    "ASC8": ROM_TYPE_A8,
    "ASC8K": ROM_TYPE_A8,
    "ASCII8": ROM_TYPE_A8,
    "ASCII8K": ROM_TYPE_A8,
    "ASCII-8": ROM_TYPE_A8,
    "ASCII-8K": ROM_TYPE_A8,
    "1": ROM_TYPE_A16,
    "A16": ROM_TYPE_A16,
    "ASC16": ROM_TYPE_A16,
    "ASC16K": ROM_TYPE_A16,
    "ASCII16": ROM_TYPE_A16,
    "ASCII16K": ROM_TYPE_A16,
    "ASCII-16": ROM_TYPE_A16,
    "ASCII-16K": ROM_TYPE_A16,
    "2": ROM_TYPE_K8,
    "K8": ROM_TYPE_K8,
    "KON8": ROM_TYPE_K8,
    "KON8K": ROM_TYPE_K8,
    "KONAMI8": ROM_TYPE_K8,
    "KONAMI8K": ROM_TYPE_K8,
    "KONAMI-8": ROM_TYPE_K8,
    "KONAMI-8K": ROM_TYPE_K8,
    "KONAMI4": ROM_TYPE_K8,
}

# MSXCR Script Engine Opcodes
SCR_NOP = 0x00
SCR_READ_MEM = 0x01
SCR_WRITE_MEM = 0x02
SCR_WAIT_US = 0x05
SCR_COMPARE = 0x06
SCR_JMP = 0x0A
SCR_ABORT = 0xFE
SCR_END = 0xFF


# ============================================================================
# Utility / Input ROM File Mapper Auto-Detection
# ============================================================================

def print_progress(done: int, total: int, prefix: str = "") -> None:
    width = 8
    filled = int((done * width) // total) if total > 0 else width
    filled = max(0, min(width, filled))
    bar = "=" * filled + "-" * (width - filled)
    sys.stdout.write(f"\r{prefix}[{bar}] {done:02X}/{total:02X}")
    sys.stdout.flush()


def capacity_from_file_size(rom_type: int, file_size: int) -> int:
    if rom_type == ROM_TYPE_K8:
        return 16  # 1Mbit fixed
    if file_size <= 16 * 0x2000:
        return 16  # 1Mbit (128KB)
    if file_size <= 32 * 0x2000:
        return 32  # 2Mbit (256KB)
    return 64      # 4Mbit (512KB)


def _map_db_type_string(type_str: str) -> int:
    t = re.sub(r"[\s_\-]", "", type_str.upper())
    if t.startswith("ASCII8") or t in ("ASC8", "ASCII8K"):
        return ROM_TYPE_A8
    if t.startswith("ASCII16") or t in ("ASC16", "ASCII16K"):
        return ROM_TYPE_A16
    if t in ("KONAMI", "KONAMI4", "KONAMI8", "KONAMI8K", "GAMEMASTER2"):
        return ROM_TYPE_K8
    return ROM_TYPE_NONE


def _lookup_rom_db_mapper(sha1_hex: str) -> tuple[int, str]:
    target = sha1_hex.lower()
    search_dirs = [os.getcwd(), os.path.dirname(os.path.abspath(__file__))]
    candidates = []
    for d in search_dirs:
        for name in ("softwaredb.xml", "msxromdb.xml"):
            path = os.path.join(d, name)
            if os.path.isfile(path) and path not in candidates:
                candidates.append(path)

    for xml_path in candidates:
        try:
            with open(xml_path, "r", encoding="utf-8-sig", errors="ignore") as f:
                text = f.read()
        except Exception:
            continue

        idx = text.lower().find(target)
        if idx == -1:
            continue

        dump_start = text.rfind("<dump", 0, idx)
        dump_end = text.find("</dump>", idx)
        if dump_start != -1 and dump_end != -1:
            block = text[dump_start:dump_end]
        else:
            block = text[max(0, idx - 300) : min(len(text), idx + 300)]

        m = re.search(r"<type>\s*([^<]+?)\s*</type>", block, re.IGNORECASE)
        if not m:
            m = re.search(r'\btype="([^"]+)"', block, re.IGNORECASE)
        if m:
            raw_type = m.group(1).strip()
            mapped = _map_db_type_string(raw_type)
            return mapped, f"DB:{os.path.basename(xml_path)} ({raw_type})"

    return ROM_TYPE_NONE, ""


def detect_rom_file_mapper(rom_data: bytes, debug: bool = False) -> tuple[int, str]:
    """
    Detect mapper type from an input ROM image file.
    1. Check softwaredb.xml / msxromdb.xml by SHA-1 (if available).
    2. Analyze Z80 bank-switch instructions in the ROM binary:
       - LD (nn), A        : 32 lo hi
       - LD HL, nn; LD(HL) : 21 lo hi (77 | 36)
    """
    size = len(rom_data)
    sha1 = hashlib.sha1(rom_data).hexdigest()

    db_type, db_note = _lookup_rom_db_mapper(sha1)
    if db_note:
        if debug:
            print(f"[DEBUG] ROM file DB match: {db_note} -> type={db_type}")
        return db_type, db_note

    if size <= 0xC000:
        return ROM_TYPE_NONE, "Standard ROM (<=48KB, no mapper)"

    score_a8 = 0
    score_a16 = 0
    score_k8 = 0
    a8_only = 0

    def tally_addr(addr: int, weight: int = 1) -> None:
        nonlocal score_a8, score_a16, score_k8, a8_only
        if addr == 0x6000:
            score_a8 += weight
            score_a16 += weight
            score_k8 += weight
        elif addr in (0x6800, 0x7800):
            score_a8 += 2 * weight
            a8_only += weight
        elif addr in (0x7000, 0x77FF):
            score_a8 += weight
            score_a16 += 2 * weight
        elif addr in (0x8000, 0xA000):
            score_k8 += 2 * weight

    pos = 0
    limit = size - 2
    while True:
        idx = rom_data.find(b"\x32", pos, limit)
        if idx == -1:
            break
        addr = rom_data[idx + 1] | (rom_data[idx + 2] << 8)
        tally_addr(addr, weight=1)
        pos = idx + 1

    pos = 0
    limit_hl = size - 3
    while True:
        idx = rom_data.find(b"\x21", pos, limit_hl)
        if idx == -1:
            break
        nxt = rom_data[idx + 3]
        if nxt in (0x77, 0x36):
            addr = rom_data[idx + 1] | (rom_data[idx + 2] << 8)
            tally_addr(addr, weight=1)
        pos = idx + 1

    if debug:
        print(
            f"[DEBUG] ROM file binary analysis: size={size}, "
            f"A8={score_a8} (A8-only={a8_only}), A16={score_a16}, K8={score_k8}"
        )

    if size <= 16 * 0x2000 and score_k8 > score_a8 and score_k8 > score_a16 and a8_only <= 1:
        return ROM_TYPE_K8, "binary analysis"
    if score_a8 > score_a16 and a8_only >= 1:
        return ROM_TYPE_A8, "binary analysis"
    if score_a16 > score_a8:
        return ROM_TYPE_A16, "binary analysis"
    if score_a8 > 0:
        return ROM_TYPE_A8, "binary analysis"

    return ROM_TYPE_NONE, "unknown"


# ============================================================================
# MSXCR Serial Client
# ============================================================================

class MSXCRClient:
    def __init__(self, port: Optional[str] = None, slot: int = 1, debug: bool = False):
        self.port_name = port
        self.slot = slot
        self.debug = debug
        self.ser: Optional[serial.Serial] = None
        self.fw_ver_int: int = 0
        self.fw_ver_str: str = ""
        self.hw_ver_str: str = ""
        self.powered_on: bool = False

    def _open_port(self, dev: str) -> Optional[serial.Serial]:
        try:
            ser = serial.Serial(
                port=dev,
                baudrate=115200,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.5,
                write_timeout=5.0,
            )
            ser.reset_input_buffer()
            ser.reset_output_buffer()
            return ser
        except Exception:
            return None

    def connect(self) -> bool:
        if self.port_name:
            candidates = [self.port_name]
        else:
            ports = list(serial.tools.list_ports.comports())
            candidates = [
                p.device
                for p in ports
                if ("USB" in p.hwid.upper() or "VID" in p.hwid.upper())
            ]
            if not candidates:
                candidates = [p.device for p in ports]

        if not candidates:
            print("ERROR: No serial ports found.")
            return False

        for dev in candidates:
            ser = self._open_port(dev)
            if ser is None:
                continue
            self.ser = ser
            ok, fw_ver, hw_ver = self.get_firmware_version()
            if ok:
                self.port_name = dev
                self.fw_ver_int = fw_ver
                self.hw_ver_str = hw_ver
                return True
            ser.close()
            self.ser = None

        print("ERROR: MSXCR adapter not found.")
        return False

    def close(self) -> None:
        if self.ser is not None:
            try:
                if self.powered_on:
                    self.slot_power_off()
            except Exception:
                pass
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None

    def send_command(self, cmd: str) -> bool:
        if self.ser is None:
            return False
        try:
            self.ser.write(f"{cmd}\r\n".encode("ascii"))
            self.ser.flush()
            return True
        except Exception:
            return False

    def send_binary(self, data: bytes) -> bool:
        if self.ser is None:
            return False
        try:
            chunk_size = 4096
            mv = memoryview(data)
            for offset in range(0, len(data), chunk_size):
                chunk = mv[offset : offset + chunk_size]
                written = self.ser.write(chunk)
                if written != len(chunk):
                    return False
            self.ser.flush()
            return True
        except Exception:
            return False

    def recv_response(self, timeout_ms: int = TIMEOUT_MS) -> tuple[bool, str]:
        if self.ser is None:
            return False, ""

        lines: list[str] = []
        current = bytearray()
        last_rx = time.monotonic()

        while True:
            try:
                ch = self.ser.read(1)
            except Exception:
                return False, "".join(lines)

            if not ch:
                if (time.monotonic() - last_rx) * 1000.0 >= timeout_ms:
                    return False, "".join(lines)
                continue

            last_rx = time.monotonic()
            current.extend(ch)
            if ch == b"\n":
                line = current.decode("ascii", errors="ignore")
                lines.append(line)
                stripped = line.strip()
                current.clear()
                if stripped == "OK":
                    return True, "".join(lines)
                if stripped == "FAIL":
                    return False, "".join(lines)

    def recv_exact(self, length: int, timeout_ms: int = TIMEOUT_MS) -> tuple[bool, bytearray]:
        if self.ser is None:
            return False, bytearray()

        buf = bytearray()
        last_rx = time.monotonic()

        while len(buf) < length:
            remaining = length - len(buf)
            try:
                chunk = self.ser.read(remaining)
            except Exception:
                return False, bytearray()
            if chunk:
                buf.extend(chunk)
                last_rx = time.monotonic()
            else:
                if (time.monotonic() - last_rx) * 1000.0 >= timeout_ms:
                    return False, bytearray()

        return True, buf

    def get_firmware_version(self) -> tuple[bool, int, str]:
        if not self.send_command("HVER"):
            return False, 0, ""
        ok, resp = self.recv_response(timeout_ms=1500)
        if not ok:
            return False, 0, ""

        hw_ver = "UNKNOWN"
        fw_ver_int = 0
        for line in resp.splitlines():
            s = line.strip()
            if s.startswith("HARDWARE VER :"):
                hw_ver = s.split(":", 1)[1].strip()
            elif s.startswith("FIRMWARE VER :"):
                val = s.split(":", 1)[1].strip()
                digits = "".join(c for c in val if c.isdigit())
                if len(digits) >= 8:
                    self.fw_ver_str = digits
                    fw_ver_int = int(digits[:8])

        if fw_ver_int > 0:
            return True, fw_ver_int, hw_ver

        if "FIRMWARE DATE" in resp or "ILF ROM Cassette Reader" in resp:
            self.fw_ver_str = "LEGACY"
            return True, 20260501, hw_ver

        return False, 0, ""

    def get_hw_info(self) -> str:
        if not self.send_command("HINF"):
            return ""
        ok, resp = self.recv_response()
        return resp if ok else ""

    def slot_check(self) -> bool:
        if not self.send_command("SCHK"):
            return False
        ok, resp = self.recv_response()
        if not ok:
            return False
        for line in resp.splitlines():
            s = line.strip()
            if len(s) == 4 and all(c in "01" for c in s):
                bit_index = 3 - self.slot
                return s[bit_index] == "1"
        return False

    def slot_select(self, slot: int) -> bool:
        if not self.send_command(f"SSEL,{slot}"):
            return False
        ok, _ = self.recv_response()
        if ok:
            self.slot = slot
        return ok

    def slot_power_on(self) -> bool:
        if not self.send_command("SPON"):
            return False
        ok, _ = self.recv_response()
        if ok:
            self.powered_on = True
            time.sleep(SPON_STABILIZE_SEC)
        return ok

    def slot_power_off(self) -> bool:
        if not self.send_command("SPOFF"):
            return False
        ok, _ = self.recv_response()
        self.powered_on = False
        return ok

    def slot_reset(self) -> bool:
        if not self.send_command("SRST"):
            return False
        ok, _ = self.recv_response()
        return ok

    def set_wait_settings(self, memwait: int, rdwait: int, wrwait: int) -> None:
        for addr, val in ((0, memwait), (1, rdwait), (2, wrwait)):
            if val is not None:
                if self.send_command(f"HSET,{addr:X},{val:X}"):
                    self.recv_response()

    def set_script_loop(self, max_loop: int = 0xFFFF) -> bool:
        if not self.send_command(f"LSCR,{max_loop:X}"):
            return False
        ok, _ = self.recv_response()
        return ok

    def slot_read(self, address: int) -> tuple[bool, int]:
        if not self.send_command(f"SMRD,{address:04X}"):
            return False, 0
        ok, resp = self.recv_response()
        if not ok:
            return False, 0
        for line in resp.splitlines():
            if ":" in line:
                val_part = line.split(":", 1)[1].strip()
                hex_part = ""
                for ch in val_part:
                    if ch in "0123456789abcdefABCDEF":
                        hex_part += ch
                    else:
                        break
                if hex_part:
                    return True, int(hex_part, 16)
        return False, 0

    def slot_write(self, address: int, data: int) -> bool:
        if not self.send_command(f"SMWR,{address:04X},{data & 0xFF:02X}"):
            return False
        ok, _ = self.recv_response()
        return ok

    def slot_read_block_via_buf(self, address: int, length: int) -> tuple[bool, bytes]:
        if not self.send_command(f"SMTR,{address:04X},{length:04X},0000"):
            return False, b""
        ok, _ = self.recv_response()
        if not ok:
            return False, b""

        if not self.send_command(f"BSND,0000,{length:04X}"):
            return False, b""
        ok, data = self.recv_exact(length)
        if not ok:
            return False, b""
        ok, _ = self.recv_response()
        if not ok:
            return False, b""
        return True, bytes(data)

    def slot_write_block_via_buf(self, address: int, data: bytes) -> bool:
        length = len(data)
        if length == 0:
            return True
        if length > 0x10000:
            return False

        if not self.send_command(f"BRCV,0,{length:X}"):
            return False
        if not self.send_binary(data):
            return False
        ok, _ = self.recv_response(timeout_ms=TIMEOUT_MS)
        if not ok:
            return False

        if not self.send_command(f"SMTW,{address:04X},{length:04X},0000"):
            return False
        ok, _ = self.recv_response(timeout_ms=TIMEOUT_MS)
        return ok

    def rom_mapper_set(self, selector_addr: int, read_addr: int, bank_size: int) -> bool:
        cmd = f"RMSET,{selector_addr:04X},{read_addr:04X},{bank_size:04X}"
        if not self.send_command(cmd):
            return False
        ok, _ = self.recv_response()
        return ok

    def buf_recv_and_exec_script(
        self, script: bytes, timeout_ms: int = 15000
    ) -> tuple[bool, str]:
        length = len(script)
        if length == 0:
            return True, ""
        if length > 0x10000:
            return False, "script exceeds 64KB buffer"

        if not self.send_command(f"BRCV,0,{length:X}"):
            return False, "BRCV command send failed"
        if not self.send_binary(script):
            return False, "BRCV binary send failed"
        ok, resp = self.recv_response(timeout_ms=TIMEOUT_MS)
        if not ok:
            return False, f"BRCV failed ({resp.strip() or 'timeout'})"

        if not self.send_command("BSCR,0"):
            return False, "BSCR command send failed"
        ok, resp = self.recv_response(timeout_ms=timeout_ms)
        if not ok:
            return False, f"BSCR failed ({resp.strip() or 'timeout'})"
        return True, ""


# ============================================================================
# Simple Mega Flash Cartridge Operations
# ============================================================================

class SimpleMegaFlash:
    def __init__(self, client: MSXCRClient):
        self.client = client

    @staticmethod
    def _scr_cmd(op: int, addr: int, data: int) -> bytes:
        return bytes((op & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, data & 0xFF))

    def _dbg(self, msg: str) -> None:
        if self.client.debug:
            print(f"[DEBUG] {msg}")

    def get_flash_id(self) -> tuple[bool, int, int]:
        self.client.slot_write(A8_BANK0_REG, 0x00)

        if not self.client.slot_write(FLASH_CMD_55, 0xAA):
            return False, 0, 0
        if not self.client.slot_write(FLASH_CMD_AA, 0x55):
            return False, 0, 0
        if not self.client.slot_write(FLASH_CMD_55, 0x90):
            return False, 0, 0

        ok1, mid = self.client.slot_read(0x4000)
        ok2, did = self.client.slot_read(0x4001)
        if not (ok1 and ok2) or mid == 0xFF:
            ok1_p0, mid_p0 = self.client.slot_read(0x0000)
            ok2_p0, did_p0 = self.client.slot_read(0x0001)
            if ok1_p0 and ok2_p0 and mid_p0 != 0xFF:
                ok1, mid = ok1_p0, mid_p0
                ok2, did = ok2_p0, did_p0

        self.client.slot_write(FLASH_CMD_55, 0xAA)
        self.client.slot_write(FLASH_CMD_AA, 0x55)
        self.client.slot_write(FLASH_CMD_55, 0xF0)

        if not (ok1 and ok2):
            return False, 0, 0
        return True, mid, did

    def reset_bank_registers(self) -> bool:
        if not self.client.slot_reset():
            return False
        for reg in (
            A8_BANK0_REG,
            A8_BANK1_REG,
            A8_BANK2_REG,
            A8_BANK3_REG,
            K8_BANK2_REG,
            K8_BANK3_REG,
        ):
            if not self.client.slot_write(reg, 0x00):
                return False
        return True

    def check_is_rom(self, addr: int) -> tuple[bool, bool]:
        ok, orig = self.client.slot_read(addr)
        if not ok:
            return False, True

        test_val = orig ^ 0xFF
        if not self.client.slot_write(addr, test_val):
            return False, True

        ok, read_back = self.client.slot_read(addr)
        if not ok:
            return False, True

        is_sram = (read_back == test_val)
        self._dbg(
            f"check_is_rom(0x{addr:04X}): orig=0x{orig:02X}, "
            f"wrote=0x{test_val:02X}, read=0x{read_back:02X} -> "
            f"{'SRAM' if is_sram else 'ROM'}"
        )

        if is_sram:
            if not self.client.slot_write(addr, orig):
                return False, False
            return True, False

        return True, True

    def detect_k8_sram(self) -> tuple[bool, int]:
        self._dbg("--- detect_k8 (SRAM) ---")
        if not self.reset_bank_registers():
            return False, 0

        ok, is_rom = self.check_is_rom(0xB020)
        if not ok or not is_rom:
            return False, 0

        if not self.client.slot_write(K8_BANK3_REG, 0x10):
            return False, 0
        ok, is_rom = self.check_is_rom(0xB020)
        if not ok or is_rom:
            return False, 0

        if not self.client.slot_write(K8_BANK3_REG, 0x30):
            return False, 0
        ok, is_rom = self.check_is_rom(0xB020)
        if not ok or is_rom:
            return False, 0

        return True, 16

    def detect_a8_sram(self) -> tuple[bool, int]:
        self._dbg("--- detect_a8 (SRAM) ---")
        if not self.reset_bank_registers():
            return False, 0

        ok, is_rom = self.check_is_rom(0x8000)
        if not ok or not is_rom:
            return False, 0

        for cap in (16, 32, 64):
            self._dbg(f"A8 test BANK3=0x{cap:02X}")
            if not self.client.slot_write(A8_BANK3_REG, cap):
                return False, 0
            ok, b3_is_rom = self.check_is_rom(0xB020)
            if not ok:
                return False, 0
            if not b3_is_rom:
                ok, b2_is_rom = self.check_is_rom(0x8000)
                if not ok:
                    return False, 0
                if b2_is_rom:
                    return True, cap

        return False, 0

    def detect_a16_sram(self) -> tuple[bool, int]:
        self._dbg("--- detect_a16 (SRAM) ---")
        if not self.reset_bank_registers():
            return False, 0

        ok, is_rom = self.check_is_rom(0xA000)
        if not ok or not is_rom:
            return False, 0

        for cap in (16, 32, 64):
            bank_16k = cap >> 1
            self._dbg(f"A16 test BANK1=0x{bank_16k:02X}")
            if not self.client.slot_write(A16_BANK1_REG, bank_16k):
                return False, 0
            ok, is_rom = self.check_is_rom(0xA000)
            if not ok:
                return False, 0
            if not is_rom:
                return True, cap

        return False, 0

    def detect_cartridge_switch(self) -> tuple[bool, int, int]:
        """Detect cartridge physical switch (SW1/SW2) via SRAM bank position."""
        for rom_type, fn in (
            (ROM_TYPE_K8, self.detect_k8_sram),
            (ROM_TYPE_A8, self.detect_a8_sram),
            (ROM_TYPE_A16, self.detect_a16_sram),
        ):
            matched, cap = fn()
            if matched:
                self.reset_bank_registers()
                return True, rom_type, cap
        self.reset_bank_registers()
        return False, ROM_TYPE_NONE, 0

    def chip_erase(self) -> bool:
        sys.stdout.write("Erase .... ")
        sys.stdout.flush()

        self.client.slot_write(A8_BANK0_REG, 0x00)
        ok_before, val_before = self.client.slot_read(0x4000)
        self._dbg(f"before erase 0x4000: ok={ok_before}, val=0x{val_before:02X}")

        seq = (
            (FLASH_CMD_55, 0xAA),
            (FLASH_CMD_AA, 0x55),
            (FLASH_CMD_55, 0x80),
            (FLASH_CMD_55, 0xAA),
            (FLASH_CMD_AA, 0x55),
            (FLASH_CMD_55, 0x10),
        )
        for addr, data in seq:
            if not self.client.slot_write(addr, data):
                print(f"Failed (SMWR 0x{addr:04X}=0x{data:02X})")
                return False

        time.sleep(0.15)
        deadline = time.monotonic() + 3.0
        ff_streak = 0
        last_ok, last_val = False, 0
        while time.monotonic() < deadline:
            last_ok, last_val = self.client.slot_read(0x4000)
            if last_ok and last_val == 0xFF:
                ff_streak += 1
                if ff_streak >= 2:
                    time.sleep(0.05)
                    print("Ok")
                    return True
            else:
                ff_streak = 0
            time.sleep(0.02)

        print(
            f"Timeout (before=0x{val_before:02X}, "
            f"last=0x{last_val:02X}, ok={last_ok})"
        )
        return False

    def _write_bank_8k(self, rom_type: int, bank_8k: int, data_8k: bytes) -> bool:
        k8_restore = False
        bank_val = bank_8k

        if rom_type == ROM_TYPE_A8:
            if not self.client.slot_write(A8_BANK3_REG, bank_8k):
                print(f"\nERROR: Failed to select A8 bank {bank_8k}")
                return False
            base_addr = 0xA000
        elif rom_type == ROM_TYPE_A16:
            bank_val = bank_8k >> 1
            if not self.client.slot_write(A16_BANK1_REG, bank_val):
                print(f"\nERROR: Failed to select A16 bank {bank_val}")
                return False
            base_addr = 0xA000 if (bank_8k & 1) else 0x8000
        elif rom_type == ROM_TYPE_K8:
            if not self.client.slot_write(K8_BANK3_REG, bank_8k):
                print(f"\nERROR: Failed to select K8 bank {bank_8k}")
                return False
            base_addr = 0xA000
            k8_restore = True
        else:
            return False

        cmd_aa = self._scr_cmd(SCR_WRITE_MEM, FLASH_CMD_55, 0xAA)
        cmd_55 = self._scr_cmd(SCR_WRITE_MEM, FLASH_CMD_AA, 0x55)
        cmd_a0 = self._scr_cmd(SCR_WRITE_MEM, FLASH_CMD_55, 0xA0)
        cmd_k8_restore = self._scr_cmd(SCR_WRITE_MEM, K8_BANK3_REG, bank_val)
        cmd_jmp_m2 = self._scr_cmd(SCR_JMP, 0x0000, 0xFE)
        cmd_end = self._scr_cmd(SCR_END, 0x0000, 0x00)

        for chunk_off in range(0, len(data_8k), WRITE_CHUNK_BYTES):
            chunk = data_8k[chunk_off : chunk_off + WRITE_CHUNK_BYTES]
            script = bytearray()

            for rel, byte_val in enumerate(chunk):
                if byte_val == 0xFF:
                    continue

                addr = base_addr + chunk_off + rel
                hi = (addr >> 8) & 0xFF
                lo = addr & 0xFF

                script += cmd_aa
                script += cmd_55
                script += cmd_a0
                script.extend((SCR_WRITE_MEM, hi, lo, byte_val))
                if k8_restore and (addr < 0xB000):
                    script += cmd_k8_restore
                script.extend((SCR_READ_MEM, hi, lo, 0x00))
                script.extend((SCR_COMPARE, 0x00, 0x00, byte_val))
                script += cmd_jmp_m2

            if script:
                script += cmd_end
                ok, err = self.client.buf_recv_and_exec_script(bytes(script))
                if not ok:
                    print(
                        f"\nERROR: Write failed at bank 0x{bank_8k:02X} "
                        f"offset 0x{chunk_off:04X}: {err}"
                    )
                    return False

        return True

    def write_rom(self, rom_type: int, capacity_8k: int, rom_data: bytes) -> bool:
        max_bytes = capacity_8k * 0x2000
        if len(rom_data) > max_bytes:
            print(
                f"ERROR: ROM file size ({len(rom_data)} bytes) exceeds "
                f"target capacity ({max_bytes} bytes)."
            )
            return False

        if not self.client.set_script_loop(0xFFFF):
            print("ERROR: Failed to configure script loop limit.")
            return False

        if not self.chip_erase():
            return False

        total_banks = capacity_8k
        print_progress(0, total_banks, prefix="Write ")

        for bank in range(total_banks):
            start = bank * 0x2000
            if start < len(rom_data):
                chunk = rom_data[start : start + 0x2000]
                if len(chunk) < 0x2000:
                    chunk = chunk + (b"\xFF" * (0x2000 - len(chunk)))
                if not self._write_bank_8k(rom_type, bank, chunk):
                    return False
            print_progress(bank + 1, total_banks, prefix="Write ")

        print()
        self.reset_bank_registers()
        return True

    def read_rom(
        self, rom_type: int, capacity_8k: int, label: str = "Read  "
    ) -> tuple[bool, bytes]:
        if rom_type == ROM_TYPE_A8:
            sel_reg = A8_BANK2_REG
            read_addr = 0x8000
            bank_size = 0x2000
            bank_count = capacity_8k
        elif rom_type == ROM_TYPE_A16:
            sel_reg = A16_BANK1_REG
            read_addr = 0x8000
            bank_size = 0x4000
            bank_count = capacity_8k >> 1
        elif rom_type == ROM_TYPE_K8:
            sel_reg = K8_BANK2_REG
            read_addr = 0x8000
            bank_size = 0x2000
            bank_count = capacity_8k
        else:
            return False, b""

        self.reset_bank_registers()
        out = bytearray(bank_count * bank_size)
        print_progress(0, bank_count, prefix=label)

        use_rmrd = self.client.fw_ver_int >= MIN_RMRD_FW_DATE
        if use_rmrd and self.client.rom_mapper_set(sel_reg, read_addr, bank_size):
            if self.client.send_command(f"RMRD,0,{bank_count:X}"):
                offset = 0
                ok_all = True
                for bank in range(bank_count):
                    ok, block = self.client.recv_exact(bank_size)
                    if not ok:
                        ok_all = False
                        break
                    out[offset : offset + bank_size] = block
                    offset += bank_size
                    print_progress(bank + 1, bank_count, prefix=label)
                if ok_all:
                    ok_resp, _ = self.client.recv_response()
                    if ok_resp:
                        print()
                        self.reset_bank_registers()
                        return True, bytes(out)
                print()
                return False, b""

        offset = 0
        for bank in range(bank_count):
            if not self.client.slot_write(sel_reg, bank):
                print()
                return False, b""
            ok, block = self.client.slot_read_block_via_buf(read_addr, bank_size)
            if not ok:
                print()
                return False, b""
            out[offset : offset + bank_size] = block
            offset += bank_size
            print_progress(bank + 1, bank_count, prefix=label)

        print()
        self.reset_bank_registers()
        return True, bytes(out)

    # ------------------------------------------------------------------------
    # SRAM Read / Write (8KB)
    # ------------------------------------------------------------------------

    def read_sram(self, rom_type: int) -> tuple[bool, bytes]:
        self.reset_bank_registers()
        try:
            if rom_type == ROM_TYPE_A8:
                if not self.client.slot_write(A8_BANK3_REG, 0x40):
                    return False, b""
                return self.client.slot_read_block_via_buf(0xA000, SRAM_SIZE)

            elif rom_type == ROM_TYPE_A16:
                if not self.client.slot_write(A16_BANK1_REG, 0x20):
                    return False, b""
                return self.client.slot_read_block_via_buf(0xA000, SRAM_SIZE)

            elif rom_type == ROM_TYPE_K8:
                if not self.client.slot_write(K8_BANK3_REG, 0x10):
                    return False, b""
                ok0, part0 = self.client.slot_read_block_via_buf(0xB000, 0x1000)
                if not ok0:
                    return False, b""
                if not self.client.slot_write(K8_BANK3_REG, 0x30):
                    return False, b""
                ok1, part1 = self.client.slot_read_block_via_buf(0xB000, 0x1000)
                if not ok1:
                    return False, b""
                return True, part0 + part1

            return False, b""
        finally:
            self.reset_bank_registers()

    def write_sram(self, rom_type: int, data: bytes) -> bool:
        if len(data) == 0:
            print("ERROR: SRAM input file is empty.")
            return False
        if len(data) > SRAM_SIZE:
            print(
                f"ERROR: SRAM file size ({len(data)} bytes) exceeds "
                f"8KB ({SRAM_SIZE} bytes)."
            )
            return False

        self.reset_bank_registers()
        try:
            if rom_type == ROM_TYPE_A8:
                if not self.client.slot_write(A8_BANK3_REG, 0x40):
                    return False
                return self.client.slot_write_block_via_buf(0xA000, data)

            elif rom_type == ROM_TYPE_A16:
                if not self.client.slot_write(A16_BANK1_REG, 0x20):
                    return False
                return self.client.slot_write_block_via_buf(0xA000, data)

            elif rom_type == ROM_TYPE_K8:
                part0 = data[:0x1000]
                if not self.client.slot_write(K8_BANK3_REG, 0x10):
                    return False
                if not self.client.slot_write_block_via_buf(0xB000, part0):
                    return False
                if len(data) > 0x1000:
                    part1 = data[0x1000:0x2000]
                    if not self.client.slot_write(K8_BANK3_REG, 0x30):
                        return False
                    if not self.client.slot_write_block_via_buf(0xB000, part1):
                        return False
                return True

            return False
        finally:
            self.reset_bank_registers()


# ============================================================================
# Compare Helper
# ============================================================================

def compare_buffers(expected: bytes, actual: bytes, label: str, addr_width: int = 5) -> bool:
    if actual == expected:
        return True
    first_idx = -1
    diff_count = 0
    for idx, (a, b) in enumerate(zip(expected, actual)):
        if a != b:
            if first_idx == -1:
                first_idx = idx
            diff_count += 1
    if first_idx != -1:
        print(
            f"ERROR: {label} mismatch at 0x{first_idx:0{addr_width}X} "
            f"(expected 0x{expected[first_idx]:02X}, got 0x{actual[first_idx]:02X}) "
            f"[{diff_count} byte(s) differ]"
        )
    return False


# ============================================================================
# CLI Argument Parsing (ROMWRT-compatible + Extended)
# ============================================================================

def print_usage() -> None:
    prog = os.path.basename(sys.argv[0])
    print(f"Usage> python {prog} [options] file_name")
    print(" [modes]")
    print("  /W ....... Write ROM file to Flash ROM (default)")
    print("  /R ....... Read Flash ROM to file")
    print("  /V ....... Verify Flash ROM against file only (no write)")
    print("  /SW ...... Write SRAM file (up to 8KB) to cartridge SRAM")
    print("  /SR ...... Read cartridge SRAM (8KB) to file")
    print("  /SV ...... Verify cartridge SRAM against file only (no write)")
    print("  /E ....... Chip erase Flash ROM only (no file required)")
    print("  /I ....... Show cartridge info only (no file required)")
    print(" [options]")
    print("  /Sx ...... Set target slot for SLOT#x (1 or 2, default: 1)")
    print("  /Tt ...... Specify mapper type explicitly")
    print("    default ................ Auto detect (ROM file + cartridge switch)")
    print("    /T0  or /TASCII8 ....... SimpleMegaFlash (ASCII-8K)")
    print("    /T1  or /TASCII16 ...... SimpleMegaFlash (ASCII-16K)")
    print("    /T2  or /TKONAMI8 ...... SimpleMegaFlash (Konami8)")
    print("    (Also accepts /T:ASCII8, /T=ASCII8, /T ASCII8, etc.)")
    print("  /Cm ...... Specify capacity in Mbits (1, 2, or 4; default: auto)")
    print("  /NV ...... Skip verify after write (/W, /SW)")
    print("  /P<port> . Specify serial port (e.g. /PCOM4 or -P/dev/ttyACM0)")
    print("  /WAIT:m,r,w Override HSET MEMWAIT,RDWAIT,WRWAIT (decimal)")
    print("  /D ....... Show debug logs")
    print("  /H, /? ... Show this help")
    print("  (Both '/' and '-' prefixes are accepted, case-insensitive)")


def _strip_sep(val: str) -> str:
    if val.startswith((":", "=")):
        return val[1:]
    return val


def parse_args(argv: list[str]) -> Optional[dict]:
    cfg = {
        "mode": "write",  # write, read, verify, sram_write, sram_read, sram_verify, erase, info
        "slot": 1,
        "rom_type": ROM_TYPE_NONE,
        "capacity_8k": 0,
        "verify": True,
        "port": None,
        "wait": None,
        "debug": False,
        "filename": None,
    }

    cap_map = {"1": 16, "2": 32, "4": 64}

    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1

        is_opt = False
        if arg.startswith("-"):
            is_opt = True
        elif arg.startswith("/"):
            if len(arg) >= 2 and arg[1].upper() == "P" and len(arg) > 2:
                is_opt = True
            elif "/" not in arg[1:] and not os.path.exists(arg):
                is_opt = True

        if not is_opt:
            if cfg["filename"] is not None:
                print(f"ERROR: Multiple file names specified: {arg}")
                return None
            cfg["filename"] = arg
            continue

        body = arg[1:]
        if not body:
            return None
        upper = body.upper()

        if upper in ("H", "?", "-HELP"):
            return None
        elif upper.startswith("WAIT"):
            w_val = _strip_sep(body[4:])
            if not w_val and i < len(argv):
                w_val = argv[i]
                i += 1
            parts = w_val.split(",")
            if len(parts) != 3:
                print("ERROR: Invalid /WAIT format (use /WAIT:mem,rd,wr).")
                return None
            try:
                cfg["wait"] = tuple(int(p, 0) for p in parts)
            except ValueError:
                print("ERROR: Invalid /WAIT numbers.")
                return None
        elif upper == "W":
            cfg["mode"] = "write"
        elif upper == "R":
            cfg["mode"] = "read"
        elif upper == "V":
            cfg["mode"] = "verify"
        elif upper == "SW":
            cfg["mode"] = "sram_write"
        elif upper == "SR":
            cfg["mode"] = "sram_read"
        elif upper == "SV":
            cfg["mode"] = "sram_verify"
        elif upper == "E":
            cfg["mode"] = "erase"
        elif upper == "I":
            cfg["mode"] = "info"
        elif upper == "NV":
            cfg["verify"] = False
        elif upper == "D":
            cfg["debug"] = True
        elif upper.startswith("S"):
            s_val = _strip_sep(body[1:])
            if not s_val and i < len(argv):
                s_val = argv[i]
                i += 1
            primary = s_val.split("-", 1)[0]
            if primary not in ("1", "2"):
                print("ERROR: Invalid SLOT# (MSXCR supports slot 1 or 2).")
                return None
            cfg["slot"] = int(primary)
        elif upper.startswith("T"):
            t_val = _strip_sep(body[1:])
            if not t_val and i < len(argv):
                t_val = argv[i]
                i += 1
            key = t_val.upper()
            if key not in MAPPER_ALIASES:
                print(
                    f"ERROR: Invalid cartridge type '{t_val}' "
                    "(use 0/1/2 or ASCII8/ASCII16/KONAMI8)."
                )
                return None
            cfg["rom_type"] = MAPPER_ALIASES[key]
        elif upper.startswith("C"):
            c_val = _strip_sep(body[1:])
            if not c_val and i < len(argv):
                c_val = argv[i]
                i += 1
            c_key = c_val.upper().rstrip("M")
            if c_key not in cap_map:
                print("ERROR: Invalid capacity (use /C1, /C2, or /C4).")
                return None
            cfg["capacity_8k"] = cap_map[c_key]
        elif upper.startswith("P"):
            p_val = _strip_sep(body[1:])
            if not p_val and i < len(argv):
                p_val = argv[i]
                i += 1
            if not p_val:
                print("ERROR: Missing port name for /P option.")
                return None
            cfg["port"] = p_val
        else:
            print(f"ERROR: Unknown option: {arg}")
            return None

    need_file_modes = ("write", "read", "verify", "sram_write", "sram_read", "sram_verify")
    if cfg["mode"] in need_file_modes and cfg["filename"] is None:
        return None

    return cfg


# ============================================================================
# Main Entry Point
# ============================================================================

def main() -> int:
    print(f"MSXCR SimpleMegaFlashROM Utility v{TOOL_VERSION}")
    print("for MSXPLAYer Game Cartridge Adapter\n")

    cfg = parse_args(sys.argv[1:])
    if cfg is None:
        print_usage()
        return 1

    input_data: Optional[bytes] = None
    file_mapper_type = ROM_TYPE_NONE
    file_mapper_note = ""

    if cfg["mode"] in ("write", "verify", "sram_write", "sram_verify"):
        if not os.path.isfile(cfg["filename"]):
            print(f"ERROR: Cannot open file: {cfg['filename']}")
            return 1
        try:
            with open(cfg["filename"], "rb") as f:
                input_data = f.read()
        except Exception as e:
            print(f"ERROR: Failed to read input file: {e}")
            return 1

        if cfg["mode"] in ("write", "verify"):
            file_mapper_type, file_mapper_note = detect_rom_file_mapper(
                input_data, debug=cfg["debug"]
            )

    client = MSXCRClient(port=cfg["port"], slot=cfg["slot"], debug=cfg["debug"])
    if not client.connect():
        return 1

    try:
        print(
            f"Adapter    : {client.port_name} "
            f"(HW: {client.hw_ver_str}, FW: {client.fw_ver_str})"
        )

        if not client.slot_select(cfg["slot"]):
            print("ERROR: Failed to select slot.")
            return 1

        if not client.slot_check():
            print(f"ERROR: Cartridge is not inserted in SLOT #{cfg['slot']}.")
            return 1

        if not client.slot_power_on():
            print("ERROR: Failed to turn on slot power (overcurrent?).")
            return 1

        if not client.slot_reset():
            print("ERROR: Failed to reset slot.")
            return 1

        if cfg["wait"] is not None:
            client.set_wait_settings(*cfg["wait"])

        if cfg["debug"]:
            print("[DEBUG] HINF:")
            for line in client.get_hw_info().splitlines():
                if line.strip():
                    print(f"  {line.strip()}")

        cart = SimpleMegaFlash(client)

        # 1. Flash ROM ID check
        ok, mid, did = cart.get_flash_id()
        if not ok:
            print("ERROR: Failed to read Flash ID.")
            return 1
        if mid != MID_SST:
            print(f"ERROR: Unknown Manufacture ID (0x{mid:02X}, Device ID: 0x{did:02X})")
            print("  Check cartridge switches: SW1=4Mbit is required for KONAMI8K mode.")
            return 1
        if did not in SST_DEVICE_NAMES:
            print(f"ERROR: Unknown Device ID (0x{did:02X})")
            return 1

        print("Manufacture: SST")
        print(f"Device     : {SST_DEVICE_NAMES[did]}")
        print(f"SLOT       : #{cfg['slot']}")

        if cfg["mode"] == "erase":
            print()
            start_time = time.monotonic()
            if not cart.chip_erase():
                return 1
            print(f"Done ({time.monotonic() - start_time:.2f}s)")
            return 0

        if cfg["mode"] in ("write", "verify") and input_data is not None:
            print(f"File       : {cfg['filename']} ({len(input_data)} bytes)")
            if file_mapper_type != ROM_TYPE_NONE:
                print(
                    f"ROM Mapper : {ROM_TYPE_NAMES[file_mapper_type]} "
                    f"({file_mapper_note})"
                )
            else:
                print(f"ROM Mapper : {file_mapper_note}")

        # 2. Resolve Target Mapper & Capacity
        rom_type = cfg["rom_type"]
        cap_8k = cfg["capacity_8k"]
        type_source = "manual" if rom_type != ROM_TYPE_NONE else ""
        cap_source = "manual" if cap_8k else ""

        if rom_type == ROM_TYPE_NONE:
            sw_ok, sw_type, sw_cap = cart.detect_cartridge_switch()

            if cfg["mode"] in ("write", "verify"):
                if sw_ok and file_mapper_type != ROM_TYPE_NONE:
                    if sw_type != file_mapper_type:
                        print(
                            f"\nERROR: Mapper mismatch! "
                            f"ROM file is {ROM_TYPE_NAMES[file_mapper_type]}, "
                            f"but cartridge switch is {ROM_TYPE_NAMES[sw_type]}."
                        )
                        print(
                            "  Switch SW2 on the cartridge to match the ROM, "
                            "or specify /T explicitly to override."
                        )
                        return 1
                    rom_type = file_mapper_type
                    type_source = "ROM file & cartridge matched"
                    if cap_8k == 0:
                        cap_8k = sw_cap
                        cap_source = "cartridge switch"
                elif file_mapper_type != ROM_TYPE_NONE:
                    rom_type = file_mapper_type
                    type_source = "from ROM file"
                    if cap_8k == 0 and input_data is not None:
                        cap_8k = capacity_from_file_size(rom_type, len(input_data))
                        cap_source = "from file size"
                elif sw_ok:
                    rom_type = sw_type
                    type_source = "cartridge switch"
                    if cap_8k == 0:
                        cap_8k = sw_cap
                        cap_source = "cartridge switch"
                else:
                    print("Mode       : Unknown (could not auto-detect)")
                    print("  Specify mapper explicitly with /TASCII8, /TASCII16, or /TKONAMI8.")
                    return 1
            else:
                if sw_ok:
                    rom_type = sw_type
                    type_source = "cartridge switch"
                    if cap_8k == 0:
                        cap_8k = sw_cap
                        cap_source = "cartridge switch"
                else:
                    print("Mode       : Unknown (cartridge switch not detected)")
                    print("  Specify mapper explicitly with /TASCII8, /TASCII16, or /TKONAMI8.")
                    return 1
        else:
            # Explicit /T specified: prioritize user setting without blocking
            if cap_8k == 0:
                if cfg["mode"] in ("write", "verify") and input_data is not None:
                    cap_8k = capacity_from_file_size(rom_type, len(input_data))
                    cap_source = "from file size"
                elif rom_type == ROM_TYPE_K8:
                    cap_8k = 16
                    cap_source = "default"
                else:
                    cap_8k = 64
                    cap_source = "default"

        if rom_type == ROM_TYPE_K8 and cap_8k != 16:
            print("ERROR: Konami8 mapper only supports 1Mbits(128KB).")
            return 1

        print(f"Mode       : {ROM_TYPE_NAMES[rom_type]} ({type_source})")
        print(f"Capacity   : {CAPACITY_NAMES[cap_8k]} ({cap_source})\n")

        start_time = time.monotonic()

        # 3. Execute requested mode
        if cfg["mode"] == "info":
            return 0

        elif cfg["mode"] == "read":
            ok, data = cart.read_rom(rom_type, cap_8k, label="Read  ")
            if not ok:
                print("ERROR: Failed to read ROM.")
                return 1
            try:
                with open(cfg["filename"], "wb") as f:
                    f.write(data)
            except Exception as e:
                print(f"ERROR: Failed to save file: {e}")
                return 1
            sha1 = hashlib.sha1(data).hexdigest()
            print(f"Saved      : {cfg['filename']} ({len(data)} bytes)")
            print(f"SHA1       : {sha1}")
            print(f"Done ({time.monotonic() - start_time:.2f}s)")
            return 0

        elif cfg["mode"] == "verify":
            assert input_data is not None
            max_bytes = cap_8k * 0x2000
            if len(input_data) > max_bytes:
                print(
                    f"ERROR: ROM file size ({len(input_data)} bytes) exceeds "
                    f"target capacity ({max_bytes} bytes)."
                )
                return 1

            ok, readback = cart.read_rom(rom_type, cap_8k, label="Verify ")
            if not ok:
                print("ERROR: Verify read failed.")
                return 1

            if not compare_buffers(input_data, readback[: len(input_data)], "ROM verify", 5):
                return 1

            if len(readback) > len(input_data):
                trailing = readback[len(input_data) :]
                if not all(b == 0xFF for b in trailing):
                    print(
                        f"Note       : Trailing area (0x{len(input_data):05X}-"
                        f"0x{len(readback)-1:05X}) contains non-0xFF data."
                    )

            print("Verify     : OK")
            print(f"SHA1       : {hashlib.sha1(input_data).hexdigest()}")
            print(f"Done ({time.monotonic() - start_time:.2f}s)")
            return 0

        elif cfg["mode"] == "write":
            assert input_data is not None
            if not cart.write_rom(rom_type, cap_8k, input_data):
                return 1

            if cfg["verify"]:
                ok, readback = cart.read_rom(rom_type, cap_8k, label="Verify ")
                if not ok:
                    print("ERROR: Verify read failed.")
                    return 1
                expected = input_data + b"\xFF" * (len(readback) - len(input_data))
                if not compare_buffers(expected, readback, "ROM verify", 5):
                    return 1
                print("Verify     : OK")

            print(f"Done ({time.monotonic() - start_time:.2f}s)")
            return 0

        elif cfg["mode"] == "sram_read":
            sys.stdout.write("SRAM Read  .... ")
            sys.stdout.flush()
            ok, data = cart.read_sram(rom_type)
            if not ok:
                print("Failed")
                return 1
            print("Ok")
            try:
                with open(cfg["filename"], "wb") as f:
                    f.write(data)
            except Exception as e:
                print(f"ERROR: Failed to save SRAM file: {e}")
                return 1
            sha1 = hashlib.sha1(data).hexdigest()
            print(f"Saved      : {cfg['filename']} ({len(data)} bytes)")
            print(f"SHA1       : {sha1}")
            print(f"Done ({time.monotonic() - start_time:.2f}s)")
            return 0

        elif cfg["mode"] == "sram_verify":
            assert input_data is not None
            if len(input_data) == 0:
                print("ERROR: SRAM input file is empty.")
                return 1
            if len(input_data) > SRAM_SIZE:
                print(
                    f"ERROR: SRAM file size ({len(input_data)} bytes) exceeds "
                    f"8KB ({SRAM_SIZE} bytes)."
                )
                return 1

            print(f"File       : {cfg['filename']} ({len(input_data)} bytes)")
            sys.stdout.write("SRAM Verify ... ")
            sys.stdout.flush()
            ok, readback = cart.read_sram(rom_type)
            if not ok:
                print("Failed (read error)")
                return 1
            if not compare_buffers(input_data, readback[: len(input_data)], "SRAM verify", 4):
                return 1
            print("Ok")
            print(f"SHA1       : {hashlib.sha1(input_data).hexdigest()}")
            print(f"Done ({time.monotonic() - start_time:.2f}s)")
            return 0

        elif cfg["mode"] == "sram_write":
            assert input_data is not None
            print(f"File       : {cfg['filename']} ({len(input_data)} bytes)")
            sys.stdout.write("SRAM Write .... ")
            sys.stdout.flush()
            if not cart.write_sram(rom_type, input_data):
                print("Failed")
                return 1
            print("Ok")

            if cfg["verify"]:
                sys.stdout.write("Verify     .... ")
                sys.stdout.flush()
                ok, readback = cart.read_sram(rom_type)
                if not ok:
                    print("Failed (read error)")
                    return 1
                if not compare_buffers(input_data, readback[: len(input_data)], "SRAM verify", 4):
                    return 1
                print("Ok")

            print(f"Done ({time.monotonic() - start_time:.2f}s)")
            return 0

    except KeyboardInterrupt:
        print("\nAborted by user.")
        return 130
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())