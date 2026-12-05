#!/usr/bin/env python3
"""Small command-line reader/writer for YRM100 / M100 UHF RFID modules."""

from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # Keep protocol helpers importable for tests without hardware deps.
    serial = None
    list_ports = None


START = 0xBB
END = 0x7E
BAUD = 115200
BANKS = {"reserved": 0, "epc": 1, "tid": 2, "user": 3}
REGIONS = {"china2": 1, "china1": 4, "us": 2, "europe": 3, "korea": 6}


class ReaderError(Exception):
    """An expected device, protocol, or input error."""


class ModuleError(ReaderError):
    """An error frame returned by the module, including its protocol code."""

    def __init__(self, code: int | None, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(detail)


@dataclass(frozen=True)
class Tag:
    epc: bytes
    pc: int
    crc: int


def checksum(data: bytes) -> int:
    return sum(data) & 0xFF


def make_frame(command: int, payload: bytes = b"") -> bytes:
    if not 0 <= command <= 0xFF or len(payload) > 0xFFFF:
        raise ValueError("command or payload is out of range")
    body = bytes((0x00, command, len(payload) >> 8, len(payload) & 0xFF)) + payload
    return bytes((START,)) + body + bytes((checksum(body), END))


def validate_frame(frame: bytes) -> None:
    if len(frame) < 7 or frame[0] != START or frame[-1] != END:
        raise ReaderError("Malformed response frame")
    payload_len = int.from_bytes(frame[3:5], "big")
    if len(frame) != payload_len + 7:
        raise ReaderError("Response length does not match its header")
    if checksum(frame[1:-2]) != frame[-2]:
        raise ReaderError("Response checksum failed")


def parse_tag(frame: bytes) -> Tag:
    validate_frame(frame)
    # Inventory reply: byte 5 is RSSI; PC starts at byte 6, followed by EPC and CRC.
    payload = frame[6:-2]
    if frame[2] == 0xFF:
        raise ReaderError("No tag responded to inventory")
    if len(payload) < 4:
        raise ReaderError("Inventory response is too short to contain tag data")
    pc = int.from_bytes(payload[:2], "big")
    epc_len = ((pc >> 11) & 0x1F) * 2
    if epc_len < 2 or len(payload) < 4 + epc_len:
        raise ReaderError("Inventory response contains an invalid EPC length")
    epc = payload[2 : 2 + epc_len]
    crc = int.from_bytes(payload[2 + epc_len : 4 + epc_len], "big")
    return Tag(epc=epc, pc=pc, crc=crc)


def select_tag_frame(epc: bytes, *, session: int = 0, inventoried_target: int = 0) -> bytes:
    if not epc or len(epc) > 62:
        raise ValueError("EPC must contain 1–62 bytes")
    if not 0 <= session <= 3 or inventoried_target not in (0, 1):
        raise ValueError("Invalid Gen2 session or inventoried target")
    # Gen2 Select starts an EPC-bank mask after the CRC and PC (bit pointer 0x20).
    # A zero pointer compares against CRC/PC rather than the EPC and may silently
    # leave subsequent tag operations with no matching selected tag.
    # SelParam includes the EPC bank (01); its session and action must match Query.
    action = 0x04 if inventoried_target else 0x00
    sel_param = (session << 5) | (action << 2) | BANKS["epc"]
    payload = bytes((sel_param, 0x00, 0x00, 0x00, 0x20, len(epc) * 8, 0x00)) + epc
    return make_frame(0x0C, payload)


def parse_write_response(response: bytes, label: str) -> tuple[bytes, int]:
    """Parse the M100 tag-operation response's length-prefixed PC/EPC and status."""
    if len(response) < 7 or response[2] != 0x49:
        raise ReaderError(f"Unexpected response to {label} write")
    payload = response[5:-2]
    if not payload:
        raise ReaderError(f"Malformed {label} write response: missing tag-data length")
    tag_data_length = payload[0]
    status_offset = 1 + tag_data_length
    if tag_data_length < 2 or status_offset >= len(payload):
        raise ReaderError(f"Malformed {label} write response: missing tag status")
    epc_length = tag_data_length - 2
    if epc_length < 0 or epc_length % 2 or status_offset + 1 != len(payload):
        raise ReaderError(f"Malformed {label} write response: unexpected trailing data")
    if payload[status_offset] != 0:
        raise ReaderError(f"Reader reported {label} write status 0x{payload[status_offset]:02X}")
    return payload[3 : 3 + epc_length], payload[status_offset]


def set_region_frame(region: int) -> bytes:
    if region not in REGIONS.values():
        raise ValueError("Unsupported RF region")
    return make_frame(0x07, bytes((region,)))


def read_bank_frame(bank: int, word_count: int, access_password: int, address: int = 0) -> bytes:
    if bank not in BANKS.values() or not 1 <= word_count <= 0xFFFF:
        raise ValueError("Invalid memory bank or word count")
    if not 0 <= access_password <= 0xFFFFFFFF:
        raise ValueError("Access password must be a 32-bit value")
    if not 0 <= address <= 0xFFFF:
        raise ValueError("Memory address must fit in 16 bits")
    payload = access_password.to_bytes(4, "big") + bytes((bank,)) + address.to_bytes(2, "big") + word_count.to_bytes(2, "big")
    return make_frame(0x39, payload)


def write_bank_frame(bank: int, data: bytes, access_password: int, address: int = 0) -> bytes:
    if not data or len(data) % 2 or len(data) > 512:
        raise ValueError("Write data must be 2–512 bytes and word-aligned")
    if bank not in (BANKS["epc"], BANKS["tid"], BANKS["user"]):
        raise ValueError("Only EPC, TID, and User memory banks are supported for writing")
    if not 0 <= access_password <= 0xFFFFFFFF:
        raise ValueError("Access password must be a 32-bit value")
    if not 0 <= address <= 0xFFFF:
        raise ValueError("Memory address must fit in 16 bits")
    payload = (
        access_password.to_bytes(4, "big")
        + bytes((bank,))
        + address.to_bytes(2, "big")
        + (len(data) // 2).to_bytes(2, "big")
        + data
    )
    return make_frame(0x49, payload)


def write_epc_frame(epc: bytes, pc: int, access_password: int = 0) -> bytes:
    if not epc or len(epc) > 62 or len(epc) % 2:
        raise ValueError("EPC must be a non-empty even number of bytes, at most 62 bytes")
    epc_words = len(epc) // 2
    pc = (pc & 0x07FF) | (epc_words << 11)
    pc_bytes = pc.to_bytes(2, "big")
    # EPC bank word 0 is the tag-calculated CRC and cannot be written. Start at
    # word address 1 with PC, followed by EPC; the tag recalculates its CRC.
    return write_bank_frame(BANKS["epc"], pc_bytes + epc, access_password, address=1)


class YRM100:
    def __init__(self, port: str, baud: int = BAUD, timeout: float = 2.5):
        if serial is None:
            raise ReaderError("pyserial is missing; install dependencies from requirements.txt")
        try:
            self.connection = serial.Serial(
                port=port,
                baudrate=baud,
                timeout=0.1,
                write_timeout=timeout,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                xonxoff=False,
                rtscts=False,
                dsrdtr=False,
            )
        except (serial.SerialException, OSError) as exc:
            raise ReaderError(f"Could not open {port}: {exc}") from exc
        self.timeout = timeout

    def close(self) -> None:
        self.connection.close()

    def exchange(self, request: bytes) -> bytes:
        self.connection.reset_input_buffer()
        try:
            self.connection.write(request)
            self.connection.flush()
        except (serial.SerialException, OSError) as exc:
            raise ReaderError(f"Serial write failed: {exc}") from exc

        deadline = time.monotonic() + self.timeout
        frame = bytearray()
        # Ignore any stray bytes, then read the header-declared frame length.
        while time.monotonic() < deadline:
            byte = self.connection.read(1)
            if not byte:
                continue
            if not frame:
                if byte[0] != START:
                    continue
                frame.extend(byte)
                continue
            frame.extend(byte)
            if len(frame) == 5:
                payload_len = int.from_bytes(frame[3:5], "big")
                if payload_len > 4096:
                    raise ReaderError("Device announced an unexpectedly large response")
            if len(frame) >= 5 and len(frame) == int.from_bytes(frame[3:5], "big") + 7:
                response = bytes(frame)
                validate_frame(response)
                if response[2] == 0xFF:
                    payload = response[5:-2]
                    code = payload[0] if payload else None
                    # Inventory's no-tag reply is a one-byte error payload; read/write
                    # errors include the error code first, then PC/EPC details.
                    detail = payload[1:].hex(" ").upper() or "no details"
                    descriptions = {
                        0x09: "tag not found (it may have moved out of range)",
                        0x15: "inventory did not read a tag",
                        0x16: "tag access password is incorrect",
                        0xA3: "requested memory range is beyond this tag's read/write range",
                        0xB3: "tag write rejected by the module (the response alone does not identify the memory bank or exact cause)",
                    }
                    code_text = f"0x{code:02X}" if code is not None else "unknown"
                    description = descriptions.get(code, "module-reported error")
                    suffix = f"; details: {detail}" if detail != "no details" else ""
                    raise ModuleError(code, f"Module error {code_text}: {description}{suffix}")
                return response
        raise ReaderError("Timed out waiting for the reader; check the port, baud rate, and tag position")

    def inventory(self) -> Tag:
        return parse_tag(self.exchange(make_frame(0x22)))

    def set_region(self, region: int) -> None:
        response = self.exchange(set_region_frame(region))
        if response[2] != 0x07 or response[5] != 0:
            raise ReaderError("Reader did not confirm the RF region setting")

    def select(self, tag: Tag) -> None:
        query_response = self.exchange(make_frame(0x0D))
        if query_response[2] != 0x0D or len(query_response[5:-2]) < 2:
            raise ReaderError("Reader did not return valid Query parameters needed to select the EPC tag")
        query = int.from_bytes(query_response[5:7], "big")
        session = (query >> 8) & 0x03
        inventoried_target = (query >> 7) & 0x01
        select_response = self.exchange(
            select_tag_frame(tag.epc, session=session, inventoried_target=inventoried_target)
        )
        if select_response[2] != 0x0C or not select_response[5:-2] or select_response[5] != 0:
            raise ReaderError("Reader did not confirm tag selection")
        # M100 firmware needs the stored Select parameter to settle before mode 0x12 is sent.
        # The vendor implementation waits 20 ms here; enabling immediately can leave the
        # reader acknowledging the host command without applying the EPC mask to the tag.
        time.sleep(0.02)
        # M100 applies the stored mask in SELECT_MODE_NON_INVENTORY. Explicitly enabling
        # it is required on firmware that does not activate the mask as a side effect of 0x0C.
        mode_response = self.exchange(make_frame(0x12, b"\x02"))
        if mode_response[2] != 0x12 or not mode_response[5:-2] or mode_response[5] != 0:
            raise ReaderError("Reader did not enable the stored EPC selection filter")

    def read_bank(self, tag: Tag, bank: int, words: int, password: int, address: int = 0) -> bytes:
        self.select(tag)
        response = self.exchange(read_bank_frame(bank, words, password, address))
        if response[2] != 0x39:
            raise ReaderError("Unexpected response to memory-bank read")
        payload = response[5:-2]
        # Read replies include PC, EPC, and one protocol status/length byte before data.
        data_offset = len(tag.epc) + 3
        if len(payload) < data_offset:
            raise ReaderError("Read response is shorter than its tag header")
        data = payload[data_offset:]
        expected = words * 2
        if len(data) != expected:
            raise ReaderError(f"Reader returned {len(data)} bytes for a {expected}-byte memory read")
        return data

    def write_user(self, tag: Tag, data: bytes, password: int) -> None:
        self.write_bank(tag, BANKS["user"], data, password)

    def write_epc(self, tag: Tag, epc: bytes, password: int) -> None:
        if not epc or len(epc) > 62 or len(epc) % 2:
            raise ValueError("EPC must be a non-empty even number of bytes, at most 62 bytes")
        # Gen2 mandates single-word Write, while BlockWrite support varies by tag IC.
        # Keep the existing PC length until EPC words are updated so inventory can identify
        # the progressively updated tag. Re-select using the updated EPC before each word.
        current_tag = tag
        old_words = len(tag.epc) // 2
        new_words = len(epc) // 2
        for epc_word in range(min(old_words, new_words)):
            word = epc[epc_word * 2 : epc_word * 2 + 2]
            if word == tag.epc[epc_word * 2 : epc_word * 2 + 2]:
                continue
            word_address = epc_word + 2  # EPC bank words: CRC=0, PC=1, EPC starts at 2
            self.select(current_tag)
            frame = write_bank_frame(BANKS["epc"], word, password, address=word_address)
            try:
                response = self.exchange(frame)
            except ModuleError as exc:
                if exc.code == 0xB3:
                    raise ModuleError(exc.code, f"Write to EPC word {word_address} was rejected. {exc.detail}") from exc
                raise
            response_epc, _status = parse_write_response(response, f"EPC word {word_address}")
            if response_epc and response_epc != current_tag.epc:
                raise ReaderError(f"EPC write response came from unexpected tag {response_epc.hex().upper()}")
            last_same_length_word = epc_word + 1 == old_words == new_words
            if not last_same_length_word:
                visible_bytes = (epc_word + 1) * 2
                intermediate_epc = epc[:visible_bytes] + tag.epc[visible_bytes:]
                print(f"EPC word {word_address} written; locating updated tag before next word…", flush=True)
                current_tag = self.inventory_matching_epc(intermediate_epc)

        # If length changes, populate words beyond the old advertised length before changing PC.
        for epc_word in range(old_words, new_words):
            word_address = epc_word + 2
            word = epc[epc_word * 2 : epc_word * 2 + 2]
            if word == tag.epc[epc_word * 2 : epc_word * 2 + 2]:
                continue
            self.select(current_tag)
            try:
                response = self.exchange(
                    write_bank_frame(BANKS["epc"], word, password, address=word_address)
                )
            except ModuleError as exc:
                if exc.code == 0xB3:
                    raise ModuleError(exc.code, f"Write to EPC word {word_address} was rejected. {exc.detail}") from exc
                raise
            response_epc, _status = parse_write_response(response, f"EPC word {word_address}")
            if response_epc and response_epc != current_tag.epc:
                raise ReaderError(f"EPC write response came from unexpected tag {response_epc.hex().upper()}")

        if new_words != old_words:
            updated_pc = (tag.pc & 0x07FF) | (new_words << 11)
            self.select(current_tag)
            try:
                response = self.exchange(
                    write_bank_frame(BANKS["epc"], updated_pc.to_bytes(2, "big"), password, address=1)
                )
            except ModuleError as exc:
                if exc.code == 0xB3:
                    raise ModuleError(exc.code, f"Write to EPC PC word was rejected. {exc.detail}") from exc
                raise
            response_epc, _status = parse_write_response(response, "EPC PC")
            if response_epc and response_epc != current_tag.epc:
                raise ReaderError(f"EPC PC response came from unexpected tag {response_epc.hex().upper()}")
        # Final inventory/read-back is performed by write_epc_with_retry.

    def inventory_matching_epc(self, expected_epc: bytes) -> Tag:
        while True:
            try:
                tag = self.inventory()
            except KeyboardInterrupt as interrupt:
                raise ReaderError("EPC update interrupted while waiting for the tag's intermediate EPC") from interrupt
            except (ModuleError, ReaderError) as exc:
                if not is_transient_tag_loss(exc) and not (
                    isinstance(exc, ModuleError) and exc.code in (0x15, 0x17)
                ):
                    raise
                time.sleep(0.2)
                continue
            if tag.epc == expected_epc:
                return tag
            time.sleep(0.1)

    def write_bank(self, tag: Tag, bank: int, data: bytes, password: int) -> None:
        self.select(tag)
        try:
            response = self.exchange(write_bank_frame(bank, data, password))
        except ModuleError as exc:
            if exc.code == 0xB3:
                bank_name = next((name.upper() for name, bank_id in BANKS.items() if bank_id == bank), "UNKNOWN")
                raise ModuleError(exc.code, f"Write to {bank_name} bank was rejected. {exc.detail}") from exc
            raise
        parse_write_response(response, "memory-bank")


def inventory_until_tag(reader: YRM100, *, different_from: bytes | None = None) -> Tag:
    no_tag_attempts = 0
    same_tag_attempts = 0
    response_errors = 0
    while True:
        try:
            tag = reader.inventory()
        except ModuleError as exc:
            if exc.code not in (0x15, 0x17):
                raise
            no_tag_attempts += 1
            if no_tag_attempts >= 3:
                print(
                    "The reader has not returned a valid tag EPC after 3 inventory attempts "
                    f"(last response: {exc}). Check tag position/orientation, remove other tags, "
                    "and confirm the RF region.",
                    flush=True,
                )
                if input("Press Enter to retry this tag scan, or type n to cancel: ").strip().lower() in ("n", "no"):
                    raise ReaderError("Tag inventory cancelled after 3 unsuccessful attempts") from exc
                no_tag_attempts = 0
            continue
        except ReaderError as exc:
            response_errors += 1
            if response_errors >= 3:
                print(
                    "The reader activity was detected, but the software could not parse a valid "
                    f"inventory response ({exc}). Check serial connection/reader state and tag position.",
                    flush=True,
                )
                if input("Press Enter to retry this tag scan, or type n to cancel: ").strip().lower() in ("n", "no"):
                    raise ReaderError("Tag inventory cancelled after invalid reader responses") from exc
                response_errors = 0
            continue
        no_tag_attempts = 0
        response_errors = 0
        if different_from is not None and tag.epc == different_from:
            same_tag_attempts += 1
            if same_tag_attempts >= 3:
                print("The reader still sees the source EPC. Remove it and present only the destination tag.", flush=True)
                if input("Press Enter to retry the destination scan, or type n to cancel: ").strip().lower() in ("n", "no"):
                    raise ReaderError("Destination scan cancelled while source tag was still detected")
                same_tag_attempts = 0
            continue
        if different_from is not None:
            print(f"Tag EPC read successfully: {tag.epc.hex().upper()}", flush=True)
        return tag


def inventory_for_user_operation(reader: YRM100) -> Tag:
    """Retry ordinary no-tag inventory responses for interactive read/write use."""
    while True:
        try:
            return reader.inventory()
        except ModuleError as exc:
            if exc.code not in (0x15, 0x17):
                raise
            print("No tag read yet; position one tag near the antenna.", flush=True)
            if input("Retry inventory? [Y/n]: ").strip().lower() in ("n", "no"):
                raise ReaderError("Tag inventory cancelled") from exc


def write_user_with_retry(reader: YRM100, tag: Tag, data: bytes, password: int) -> None:
    """Retry a User-bank test write if the weak RF link briefly loses the tag."""
    while True:
        try:
            reader.write_bank(tag, BANKS["user"], data, password)
            return
        except ReaderError as exc:
            # The vendor guide calls 0x10 "tag not found" for write operations;
            # some firmware returns 0x09 for the equivalent transient condition.
            transient = (
                isinstance(exc, ModuleError) and exc.code in (0x09, 0x10)
            ) or "timed out waiting for the reader" in str(exc).lower()
            if not transient:
                raise
            print("Reader temporarily lost the selected tag; it has not confirmed the write.", flush=True)
            if input("Keep/reposition the same test tag and retry? [Y/n]: ").strip().lower() in ("n", "no"):
                raise ReaderError("User-memory write cancelled; no successful write was confirmed") from exc


def is_transient_tag_loss(error: Exception) -> bool:
    if isinstance(error, ModuleError):
        return error.code in (0x09, 0x10)
    return isinstance(error, ReaderError) and "timed out waiting for the reader" in str(error).lower()


def wait_and_retry(prompt: str) -> bool:
    return input(f"{prompt} [Y/n]: ").strip().lower() not in ("n", "no")


def read_bank_with_retry(reader: YRM100, tag: Tag, bank: int, words: int, password: int) -> bytes:
    while True:
        try:
            return reader.read_bank(tag, bank, words, password)
        except (ModuleError, ReaderError) as exc:
            if not is_transient_tag_loss(exc):
                raise
            print("Reader temporarily lost the selected destination tag during its memory check.", flush=True)
            if not wait_and_retry("Keep/reposition the same destination tag and retry"):
                raise ReaderError("Destination memory check cancelled; no data was written") from exc


def write_bank_with_retry(reader: YRM100, tag: Tag, bank: int, data: bytes, password: int, label: str) -> None:
    for attempt in range(1, 4):
        write_error = None
        try:
            reader.write_bank(tag, bank, data, password)
        except ReaderError as exc:
            if not is_transient_tag_loss(exc) and not (isinstance(exc, ModuleError) and exc.code == 0xB3):
                raise
            write_error = exc

        # A lost acknowledgement does not tell us whether the tag completed a write.
        # Always read the requested words back before considering another write.
        try:
            actual = reader.read_bank(tag, bank, len(data) // 2, password)
        except (ModuleError, ReaderError) as exc:
            if not is_transient_tag_loss(exc):
                raise ReaderError(
                    f"{label} write was sent, but read-back verification failed: {exc}. "
                    "Check the tag before retrying."
                ) from exc
            print(f"Could not read back the {label} data yet; the tag may be out of range.", flush=True)
            if not wait_and_retry(f"Keep/reposition the same destination tag and retry read-back verification for {label}"):
                raise ReaderError(f"{label} write outcome is unverified; inspect the tag before another write") from exc
            continue

        if actual == data:
            print(f"{label} write verified by read-back.", flush=True)
            return

        if write_error is not None and isinstance(write_error, ModuleError) and write_error.code == 0xB3:
            raise ReaderError(f"{label} write was rejected and read-back does not match the requested data: {write_error}") from write_error
        print(f"{label} read-back does not match the requested data; the write was not verified.", flush=True)
        if attempt == 3:
            raise ReaderError(f"{label} write was not verified after 3 attempts; inspect the tag before proceeding") from write_error
        if not wait_and_retry(f"Keep/reposition the same destination tag and retry {label} write"):
            raise ReaderError(f"{label} write cancelled after read-back mismatch; inspect the tag") from write_error


def write_epc_with_retry(reader: YRM100, tag: Tag, epc: bytes, password: int) -> None:
    for attempt in range(1, 4):
        write_error = None
        print(f"Selecting the tag with EPC {tag.epc.hex().upper()} and sending EPC write command…", flush=True)
        try:
            reader.write_epc(tag, epc, password)
        except (ModuleError, ReaderError) as exc:
            # A module rejection is definitive. Timeouts and malformed/unconfirmed
            # acknowledgements are ambiguous, so check the EPC before retrying.
            if isinstance(exc, ModuleError) and exc.code not in (0x09, 0x10):
                raise
            if not is_transient_tag_loss(exc) and "did not confirm" not in str(exc).lower():
                raise
            write_error = exc

        # Do not send another write while verification inventory is failing: the
        # previous write may already have succeeded and changed the EPC.
        print("EPC write command returned; immediately scanning for the tag to verify the new EPC…", flush=True)
        observed = None
        verification_attempt = 0
        last_status_at = time.monotonic()
        while observed is None:
            try:
                observed = reader.inventory()
            except KeyboardInterrupt as interrupt:
                raise ReaderError(
                    "EPC write may have succeeded, but verification was interrupted. "
                    "Read the tag before attempting another write."
                ) from interrupt
            except (ModuleError, ReaderError) as exc:
                no_tag_reply = isinstance(exc, ModuleError) and exc.code in (0x09, 0x10, 0x15, 0x17)
                if not no_tag_reply and not is_transient_tag_loss(exc):
                    raise ReaderError(f"EPC write outcome is uncertain; could not inventory the tag: {exc}") from exc
                verification_attempt += 1
                now = time.monotonic()
                if verification_attempt == 1 or now - last_status_at >= 5:
                    print(
                        f"Waiting for EPC read-back; the reader has not detected a tag yet "
                        f"({exc}). Keep or place the tag on the antenna. The write will not be repeated.",
                        flush=True,
                    )
                    last_status_at = now
                time.sleep(0.2)
        if observed is None:
            raise ReaderError("EPC write may have succeeded, but read-back verification did not complete") from write_error

        if observed.epc == epc:
            print(f"EPC read-back verified: {epc.hex().upper()}.", flush=True)
            return
        if observed.epc != tag.epc:
            raise ReaderError(
                f"EPC read-back found unexpected tag {observed.epc.hex().upper()} instead of "
                f"the requested {epc.hex().upper()}; remove other tags and inspect the destination."
            ) from write_error

        print("EPC read-back still shows the destination's original EPC; the requested EPC was not verified.", flush=True)
        if attempt == 3:
            raise ReaderError("EPC write was not verified after 3 attempts; inspect the tag before proceeding") from write_error
        tag = observed
        if not wait_and_retry("Keep/reposition the same destination tag and retry EPC write"):
            raise ReaderError("EPC write cancelled after read-back mismatch; inspect the tag") from write_error
    raise ReaderError("EPC write was not verified; inspect the destination tag before proceeding")


def read_all_user_memory(reader: YRM100, tag: Tag, password: int, max_words: int = 128) -> bytes:
    """Discover and read accessible User-bank words in chunks without asking the user."""
    result = bytearray()
    address = 0
    while address < max_words:
        low = 1
        high = min(128, max_words - address)
        best_data = b""
        best_words = 0
        while low <= high:
            words = (low + high) // 2
            try:
                data = reader.read_bank(tag, BANKS["user"], words, password, address)
            except ModuleError as exc:
                if exc.code == 0xA3:
                    high = words - 1
                    continue
                raise
            best_words = words
            best_data = data
            low = words + 1
        if not best_words:
            break
        result.extend(best_data)
        address += best_words
    return bytes(result)


def copy_tag(reader: YRM100, password: int) -> None:
    print("\nCOPY / CLONE A TAG")
    print("This copies the source EPC onto a different destination tag.")
    print("The destination's current EPC will be replaced. TID is factory-set and cannot be copied.")
    print("The app will automatically copy all readable User memory; access passwords and lock settings are not included.")

    print("\nSTEP 1/3 — READ SOURCE")
    input("Place ONLY the source tag near the reader, then press Enter… ")
    source = inventory_until_tag(reader)
    source_epc = source.epc.hex().upper()
    print(f"Source tag found. EPC to copy: {source_epc}")

    print("\nReading all accessible User memory automatically; keep the source tag steady near the antenna.", flush=True)
    source_memory_retries = 0
    while True:
        try:
            user_data = read_all_user_memory(reader, source, password)
            break
        except (ModuleError, ReaderError) as exc:
            if not is_transient_tag_loss(exc):
                raise ReaderError(f"Could not read source User memory: {exc}. No destination data was written.") from exc
            source_memory_retries += 1
            print(
                f"The source EPC {source_epc} was read successfully, but the reader did not "
                "return a response to the separate User-memory read command (tag may have moved, "
                "RF communication may be weak, or the reader may have timed out). "
                "No destination data has been written.",
                flush=True,
            )
            if source_memory_retries >= 3:
                print("User memory could not be read reliably after 3 attempts.")
                if input("Continue with EPC-only copy? [Y/n]: ").strip().lower() in ("n", "no"):
                    raise ReaderError("Source User-memory read cancelled; no destination data was written") from exc
                user_data = b""
                break
            if input("Reposition the same source tag, then press Enter to scan it again (or type n to cancel): ").strip().lower() in ("n", "no"):
                raise ReaderError("Source memory read cancelled; no destination data was written") from exc
            detected = inventory_until_tag(reader)
            if detected.epc != source.epc:
                print(
                    f"Detected EPC {detected.epc.hex().upper()}, but the source is "
                    f"{source_epc}. Remove the other tag and present the original source again.",
                    flush=True,
                )
                continue
            source = detected
    if user_data:
        print(f"Read all accessible User memory: {len(user_data)} bytes ({len(user_data) // 2} words).")
    else:
        print("No readable User memory was reported; the copy will include the EPC only.")

    print("\nSTEP 2/3 — CHOOSE DESTINATION")
    print("Remove the source tag before presenting ONLY the destination tag.")
    input("When ready, press Enter… ")
    if input("Confirm the source tag is removed from the reader area [y/N]: ").strip().lower() not in ("y", "yes"):
        raise ReaderError("Copy cancelled before destination scan; no data was written")
    target = inventory_until_tag(reader, different_from=source.epc)
    target_epc = target.epc.hex().upper()
    print(f"Destination tag found. Its current EPC: {target_epc}")
    if len(target.epc) != len(source.epc):
        raise ReaderError(
            f"Source EPC is {len(source.epc)} bytes but destination EPC is {len(target.epc)} bytes. "
            "This safe copy flow requires matching EPC lengths. No destination data was written."
        )

    if user_data:
        target_words = len(user_data) // 2
        print(f"Checking that destination supports {target_words} User-memory words before writing…", flush=True)
        try:
            read_bank_with_retry(reader, target, BANKS["user"], target_words, password)
        except ModuleError as exc:
            raise ReaderError(
                f"Destination does not support the source's {target_words} User-memory words ({exc}). "
                "Nothing has been written. Use tags with compatible User-memory capacity."
            ) from exc

    print("\nSTEP 3/3 — CONFIRM COPY")
    print(f"Source EPC      : {source_epc}")
    print(f"Destination EPC : {target_epc}")
    print(f"After copying, the destination EPC will become: {source_epc}")
    print("Destination User memory will be overwritten with the source data if readable User memory was found.")
    if input("Write the selected data to the destination? [y/N]: ").strip().lower() not in ("y", "yes"):
        raise ReaderError("Copy cancelled; destination tag was not written")

    if user_data:
        print("Writing User memory to destination…", flush=True)
        write_bank_with_retry(reader, target, BANKS["user"], user_data, password, "User-memory")
        print("User memory read-back verified.")
    print("Writing source EPC to destination…", flush=True)
    write_epc_with_retry(reader, target, source.epc, password)
    print(f"Copy complete; destination EPC was verified as {source_epc}.")


def choose_region(requested: str | None) -> str:
    """Ask for a region before RF use, or validate the explicitly selected one."""
    if requested is not None:
        return requested
    labels = (
        ("1", "china2", "China 2 (920–925 MHz)"),
        ("2", "china1", "China 1 (840–845 MHz)"),
        ("3", "us", "United States (902.25–927.75 MHz)"),
        ("4", "europe", "Europe (865–868 MHz)"),
        ("5", "korea", "Korea (917–923 MHz)"),
    )
    print("Select the reader region for your location:")
    for number, _key, label in labels:
        print(f"  {number}. {label}")
    while True:
        choice = input("Region [3=US]: ").strip() or "3"
        for number, key, _label in labels:
            if choice.lower() in (number, key):
                return key
        print("Choose 1–5 or enter a region name such as 'us'.")


def choose_menu_option(prompt: str, options: dict[str, str], default: str) -> str:
    for key, label in options.items():
        print(f"  {key}. {label}")
    while True:
        choice = input(f"{prompt} [{default}]: ").strip() or default
        if choice in options:
            return choice
        print(f"Choose one of: {', '.join(options)}")


def continuous_scan(reader: YRM100, interval: float = 0.2) -> None:
    if not 0 <= interval <= 10:
        raise ReaderError("--interval must be between 0 and 10 seconds")
    seen: dict[str, int] = {}
    waiting_shown = False
    print("Scanning continuously; move the tag near the antenna. Press Ctrl-C to stop.", flush=True)
    try:
        while True:
            try:
                tag = reader.inventory()
            except ModuleError as exc:
                if exc.code not in (0x15, 0x17):
                    raise
                if not waiting_shown:
                    if exc.code == 0x15:
                        print("No tag read yet; keep adjusting the tag position/orientation.", flush=True)
                    else:
                        print("Reader returned inventory error 0x17; retrying (meaning not specified in the quick-use guide).", flush=True)
                    waiting_shown = True
            else:
                epc = tag.epc.hex().upper()
                seen[epc] = seen.get(epc, 0) + 1
                waiting_shown = False
                print(f"EPC: {epc}  PC: {tag.pc:04X}  CRC: {tag.crc:04X}  reads: {seen[epc]}", flush=True)
            if interval:
                time.sleep(interval)
    except KeyboardInterrupt:
        print("\nScan stopped.", flush=True)
        if seen:
            print("Successful reads:", flush=True)
            for epc, count in seen.items():
                print(f"  {epc}: {count}", flush=True)
        else:
            print("No successful reads during this scan.", flush=True)


def interactive_menu(port: str, password: int) -> int:
    region = choose_region(None)
    reader = YRM100(detect_port(port))
    try:
        reader.set_region(REGIONS[region])
        print(f"RF region set to {region}.\n", flush=True)
        while True:
            print("\nYRM100 RFID — choose what to do")
            operation = choose_menu_option(
                "Operation",
                {
                    "1": "Read a tag's EPC, TID, or User memory",
                    "2": "Continuously scan tags",
                    "3": "Write/change EPC, TID, or User memory",
                    "4": "Copy/clone one tag onto another",
                },
                "1",
            )

            if operation == "1":
                read_bank_choice = choose_menu_option(
                    "Memory bank", {"1": "EPC", "2": "TID", "3": "User"}, "3"
                )
                read_words = None
                if read_bank_choice != "1":
                    words_text = input("Number of 16-bit words to read [1]: ").strip() or "1"
                    try:
                        read_words = int(words_text)
                    except ValueError as exc:
                        raise ReaderError("Word count must be a number") from exc
                    if not 1 <= read_words <= 128:
                        raise ReaderError("Word count must be between 1 and 128")

                while True:
                    tag = inventory_for_user_operation(reader)
                    print(f"Tag EPC: {tag.epc.hex().upper()}")
                    if read_bank_choice == "1":
                        data = tag.epc
                        label = "EPC"
                    else:
                        bank_id = BANKS["tid"] if read_bank_choice == "2" else BANKS["user"]
                        data = read_bank_with_retry(reader, tag, bank_id, read_words, password)
                        label = "TID" if read_bank_choice == "2" else "User"
                    print(f"{label} memory ({len(data)} bytes): {data.hex().upper()}")
                    next_step = choose_menu_option(
                        "Next",
                        {"1": "Read another tag", "2": "Return to main menu", "3": "Exit"},
                        "2",
                    )
                    if next_step == "1":
                        continue
                    if next_step == "3":
                        return 0
                    break
                continue

            if operation == "2":
                continuous_scan(reader)
            elif operation == "3":
                write_bank_choice = choose_menu_option(
                    "Memory bank to write", {"1": "EPC", "2": "TID", "3": "User"}, "3"
                )
                write_data = parse_hex(input("New memory data (hex bytes): ").strip())
                tag = inventory_for_user_operation(reader)
                epc = tag.epc.hex().upper()
                print(f"Tag EPC: {epc}")
                bank_name = {"1": "EPC", "2": "TID", "3": "User"}[write_bank_choice]
                print(f"New {bank_name} data: {write_data.hex().upper()}")
                if write_bank_choice == "1":
                    if len(write_data) > 62 or len(write_data) % 2:
                        raise ReaderError("EPC data must be an even number of bytes, at most 62 bytes")
                elif len(write_data) > 512 or len(write_data) % 2:
                    raise ReaderError(f"{bank_name} data must be word-aligned and no more than 512 bytes")
                if write_bank_choice == "2":
                    print("TID writes only work on tags with writable TID memory.")
                if write_bank_choice == "1":
                    print(
                        "Keep this one tag flat and motionless on the antenna. "
                        "The reader will select it, write the EPC, then immediately inventory it again for verification.",
                        flush=True,
                    )
                else:
                    print("Keep this one tag flat and motionless on the antenna during the write and read-back.", flush=True)
                confirm_prompt = (
                    "Write this EPC, then immediately read it back to verify? [y/N]: "
                    if write_bank_choice == "1"
                    else "Write this data to this tag and verify it by reading back? [y/N]: "
                )
                if input(confirm_prompt).strip().lower() not in ("y", "yes"):
                    raise ReaderError("Confirmation did not match; tag was not written")
                if write_bank_choice == "1":
                    write_epc_with_retry(reader, tag, write_data, password)
                else:
                    bank_id = BANKS["tid"] if write_bank_choice == "2" else BANKS["user"]
                    write_bank_with_retry(reader, tag, bank_id, write_data, password, f"{bank_name}-memory")
                if write_bank_choice != "1":
                    print(f"{bank_name} memory write and read-back verified.")
            elif operation == "4":
                copy_tag(reader, password)

            next_step = choose_menu_option("Next", {"1": "Return to main menu", "2": "Exit"}, "1")
            if next_step == "2":
                return 0
    finally:
        reader.close()


def parse_hex(value: str, *, byte_aligned: bool = True) -> bytes:
    cleaned = re.sub(r"[\s:,-]", "", value)
    if not cleaned or not re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        raise argparse.ArgumentTypeError("enter hexadecimal bytes, e.g. 300833B2DDD9014000000001")
    if byte_aligned and len(cleaned) % 2:
        raise argparse.ArgumentTypeError("hex input must contain complete bytes")
    return bytes.fromhex(cleaned)


def parse_password(value: str) -> int:
    try:
        result = int(value.lower().removeprefix("0x"), 16)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("password must be eight hexadecimal digits") from exc
    if not 0 <= result <= 0xFFFFFFFF:
        raise argparse.ArgumentTypeError("password must fit in 32 bits")
    return result


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read and write owned UHF test tags with a YRM100.")
    parser.add_argument("--port", help="serial port, e.g. /dev/ttyUSB0 (auto-detected if omitted)")
    parser.add_argument("--password", type=parse_password, default=0, help="tag access password in hex (default: 00000000)")
    subparsers = parser.add_subparsers(dest="action", required=False)
    subparsers.add_parser("menu", help="interactive menu: choose region and operation before using the reader")
    subparsers.add_parser("ports", help="list serial devices")
    scan_parser = subparsers.add_parser("scan", help="inventory nearby tags and show EPCs")
    scan_parser.add_argument("--region", choices=tuple(REGIONS), help="RF region; prompted if omitted")
    scan_parser.add_argument("--continuous", action="store_true", help="keep polling until Ctrl-C")
    scan_parser.add_argument("--interval", type=float, default=0.2, help="pause between polls in continuous mode (default: 0.2 seconds)")
    copy_parser = subparsers.add_parser("copy", help="guided copy: read a source tag, then copy EPC and optional User memory to a target")
    copy_parser.add_argument("--region", choices=tuple(REGIONS), help="RF region; prompted if omitted")
    region_parser = subparsers.add_parser("set-region", help="set the module's RF region")
    region_parser.add_argument("region", choices=tuple(REGIONS), help="region to configure (use the one matching your location)")
    read_parser = subparsers.add_parser("read", help="read a selected tag's EPC, TID, or User bank")
    read_parser.add_argument("--region", choices=tuple(REGIONS), help="RF region; prompted if omitted")
    read_parser.add_argument("--bank", choices=("epc", "tid", "user"), default="user")
    read_parser.add_argument("--words", type=int, default=8, help="number of 16-bit words to read (default: 8)")
    write_parser = subparsers.add_parser("write", help="write hex data to one selected tag's EPC, TID, or User bank")
    write_parser.add_argument("--region", choices=tuple(REGIONS), help="RF region; prompted if omitted")
    write_parser.add_argument("--bank", choices=("epc", "tid", "user"), default="user", help="memory bank to write")
    write_parser.add_argument("--data", required=True, type=parse_hex, help="even-length hex data, e.g. 48656C6C6F202020")
    return parser


def detect_port(explicit: str | None) -> str:
    if explicit:
        return explicit
    if list_ports is None:
        raise ReaderError("pyserial is missing; install dependencies from requirements.txt")
    ports = list(list_ports.comports())
    usb_ports = [p.device for p in ports if p.vid is not None]
    if len(usb_ports) == 1:
        return usb_ports[0]
    if usb_ports:
        raise ReaderError("Multiple USB serial devices found: " + ", ".join(usb_ports) + "; choose one with --port")
    raise ReaderError("No USB serial device found; connect the reader and check /dev/ttyUSB* or /dev/ttyACM*")


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    if args.action in (None, "menu"):
        try:
            return interactive_menu(args.port, args.password)
        except (ReaderError, OSError, ValueError, argparse.ArgumentTypeError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    if args.action == "ports":
        if list_ports is None:
            print("Install pyserial to list ports", file=sys.stderr)
            return 1
        ports = list(list_ports.comports())
        if not ports:
            print("No serial ports found")
        for port in ports:
            usb_id = f"{port.vid:04x}:{port.pid:04x}" if port.vid is not None and port.pid is not None else "non-USB"
            print(f"{port.device}\t{usb_id}\t{port.description}")
        return 0

    reader = YRM100(detect_port(args.port))
    try:
        if args.action == "set-region":
            region = REGIONS[args.region]
            reader.set_region(region)
            print(f"RF region set to {args.region} (module code {region}).")
            return 0
        region_name = choose_region(args.region)
        reader.set_region(REGIONS[region_name])
        print(f"RF region set to {region_name}.", flush=True)
        if args.action == "scan" and args.continuous:
            continuous_scan(reader, args.interval)
            return 0
        if args.action == "copy":
            copy_tag(reader, args.password)
            return 0
        tag = inventory_for_user_operation(reader) if args.action == "read" else reader.inventory()
        print(f"EPC: {tag.epc.hex().upper()}  PC: {tag.pc:04X}  CRC: {tag.crc:04X}")
        if args.action == "read":
            if not 1 <= args.words <= 128:
                raise ReaderError("--words must be between 1 and 128")
            if args.bank == "epc":
                data = tag.epc
            else:
                data = read_bank_with_retry(reader, tag, BANKS[args.bank], args.words, args.password)
            print(f"{args.bank.upper()} ({len(data)} bytes): {data.hex().upper()}")
        elif args.action == "write":
            if args.bank == "epc":
                if len(args.data) > 62 or len(args.data) % 2:
                    raise ReaderError("EPC data must be an even number of bytes, at most 62 bytes")
            elif len(args.data) > 512 or len(args.data) % 2:
                raise ReaderError(f"{args.bank.upper()} data must be word-aligned and no more than 512 bytes")
            if args.bank == "tid":
                print("TID writes only work on tags with writable TID memory.")
            confirmation = input(f"Write {len(args.data)} bytes to {args.bank.upper()} memory on EPC {tag.epc.hex().upper()}? Type the EPC exactly to continue: ").strip()
            if confirmation.lower() != tag.epc.hex().lower():
                raise ReaderError("Confirmation did not match; tag was not written")
            if args.bank == "epc":
                write_epc_with_retry(reader, tag, args.data, args.password)
            else:
                write_bank_with_retry(reader, tag, BANKS[args.bank], args.data, args.password, f"{args.bank.upper()}-memory")
            print(f"{args.bank.upper()} write verified by read-back.")
    finally:
        reader.close()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ReaderError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
