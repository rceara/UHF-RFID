import argparse
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO
from collections import deque

from yrm100 import (
    BANKS,
    ModuleError,
    ReaderError,
    make_frame,
    parse_tag,
    read_bank_frame,
    read_all_user_memory,
    read_bank_with_retry,
    write_user_with_retry,
    inventory_for_user_operation,
    inventory_until_tag,
    select_tag_frame,
    set_region_frame,
    validate_frame,
    copy_tag,
    choose_region,
    write_bank_frame,
    write_epc_frame,
    YRM100,
    Tag,
    make_parser,
    parse_hex,
    parse_password,
)


class ProtocolTests(unittest.TestCase):
    def test_builds_valid_inventory_frame(self):
        frame = make_frame(0x22)
        self.assertEqual(frame, bytes.fromhex("BB 00 22 00 00 22 7E"))
        validate_frame(frame)

    def test_parses_epc_from_inventory_reply(self):
        epc = bytes.fromhex("300833B2DDD9014000000001")
        pc = (len(epc) // 2) << 11
        payload = b"\x00" + pc.to_bytes(2, "big") + epc + bytes.fromhex("ABCD")
        tag = parse_tag(make_frame(0x22, payload))
        self.assertEqual(tag.epc, epc)
        self.assertEqual(tag.pc, pc)
        self.assertEqual(tag.crc, 0xABCD)

    def test_rejects_bad_checksum(self):
        frame = bytearray(make_frame(0x22))
        frame[-2] ^= 0x01
        with self.assertRaisesRegex(ReaderError, "checksum"):
            validate_frame(bytes(frame))

    def test_rejects_malformed_frame_header_and_length(self):
        with self.assertRaisesRegex(ReaderError, "Malformed"):
            validate_frame(b"not a frame")
        frame = bytearray(make_frame(0x22))
        frame[4] = 1
        with self.assertRaisesRegex(ReaderError, "length"):
            validate_frame(bytes(frame))

    def test_parse_tag_rejects_no_tag_and_invalid_epc_length(self):
        with self.assertRaisesRegex(ReaderError, "No tag"):
            parse_tag(make_frame(0xFF, b"\x15"))
        with self.assertRaisesRegex(ReaderError, "invalid EPC length"):
            parse_tag(make_frame(0x22, b"\x00\x00\x00\x00\x00\x00"))

    def test_builds_select_and_read_commands(self):
        epc = bytes.fromhex("300833B2")
        select = select_tag_frame(epc)
        read = read_bank_frame(BANKS["user"], 8, 0)
        validate_frame(select)
        validate_frame(read)
        self.assertEqual(select[2], 0x0C)
        self.assertEqual(select[5:12], bytes.fromhex("01 00 00 00 20 20 00"))
        self.assertEqual(select[12:-2], epc)
        self.assertEqual(read[2], 0x39)
        self.assertEqual(read[5:14], bytes.fromhex("000000000300000008"))

    def test_builds_us_region_frame_from_vendor_guide(self):
        frame = set_region_frame(2)
        self.assertEqual(frame, bytes.fromhex("BB 00 07 00 01 02 0A 7E"))

    def test_select_epc_mask_starts_after_crc_and_pc_words(self):
        epc = bytes.fromhex("E2004705788068201080010C")
        frame = select_tag_frame(epc)
        self.assertEqual(frame[5:10], bytes.fromhex("01 00 00 00 20"))
        self.assertEqual(frame[10], len(epc) * 8)
        self.assertEqual(frame[12:-2], epc)

    def test_select_mask_encodes_current_query_session_and_target(self):
        epc = bytes.fromhex("E2004705788068201080010C")
        self.assertEqual(select_tag_frame(epc, session=2, inventoried_target=1)[5], 0x51)
        with self.assertRaises(ValueError):
            select_tag_frame(epc, session=4)

    def test_user_write_is_word_aligned(self):
        frame = write_bank_frame(BANKS["user"], bytes.fromhex("48656C6C"), 0)
        validate_frame(frame)
        self.assertEqual(frame[2], 0x49)
        with self.assertRaises(ValueError):
            write_bank_frame(BANKS["user"], b"odd", 0)

    def test_tid_bank_write_command_is_supported(self):
        frame = write_bank_frame(BANKS["tid"], bytes.fromhex("E2003412"), 0)
        validate_frame(frame)
        self.assertEqual(frame[9], BANKS["tid"])

    def test_tid_write_error_names_tid_not_epc(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))
        reader = object.__new__(YRM100)
        reader.select = lambda _tag: None

        def reject_write(_request):
            raise ModuleError(0xB3, "Module error 0xB3: tag write rejected")

        reader.exchange = reject_write
        with self.assertRaises(ModuleError) as raised:
            reader.write_bank(tag, BANKS["tid"], bytes.fromhex("E2003412"), 0)
        self.assertIn("Write to TID bank was rejected", str(raised.exception))
        self.assertNotIn("EPC", str(raised.exception))

    def test_epc_write_error_names_epc_bank(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))
        reader = object.__new__(YRM100)
        reader.select = lambda _tag: None
        reader.exchange = lambda _request: (_ for _ in ()).throw(ModuleError(0xB3, "tag write rejected"))
        with self.assertRaises(ModuleError) as raised:
            reader.write_epc(tag, bytes.fromhex("300833B2"), 0)
        self.assertIn("Write to EPC word 2 was rejected", str(raised.exception))

    def test_region_and_tag_selection_require_success_responses(self):
        reader = object.__new__(YRM100)
        reader.exchange = lambda _request: make_frame(0x07, b"\x00")
        reader.set_region(2)
        reader.exchange = lambda _request: make_frame(0x07, b"\x01")
        with self.assertRaisesRegex(ReaderError, "RF region"):
            reader.set_region(2)

        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))
        sent = []

        def successful_selection(request):
            sent.append(request)
            if request[2] == 0x0D:
                return make_frame(0x0D, bytes.fromhex("0000"))
            return make_frame(request[2], b"\x00")

        reader.exchange = successful_selection
        with patch("yrm100.time.sleep") as sleep:
            reader.select(tag)
        self.assertEqual([frame[2] for frame in sent], [0x0D, 0x0C, 0x12])
        self.assertEqual(sent[2][5], 0x02)
        sleep.assert_called_once_with(0.02)

        def rejected_selection(request):
            if request[2] == 0x0D:
                return make_frame(0x0D, bytes.fromhex("0000"))
            return make_frame(request[2], b"\x01")

        reader.exchange = rejected_selection
        with self.assertRaisesRegex(ReaderError, "tag selection"):
            with patch("yrm100.time.sleep"):
                reader.select(tag)

    def test_builds_vendor_user_write_example(self):
        frame = write_bank_frame(BANKS["user"], bytes.fromhex("0102030405060708"), 0)
        self.assertEqual(frame, bytes.fromhex("BB 00 49 00 11 00 00 00 00 03 00 00 00 04 01 02 03 04 05 06 07 08 85 7E"))

    def test_user_write_frame_targets_user_bank_three(self):
        frame = write_bank_frame(BANKS["user"], bytes.fromhex("00000000"), 0)
        self.assertEqual(frame[2], 0x49)
        self.assertEqual(frame[9:14], bytes.fromhex("03 00 00 00 02"))
        self.assertEqual(frame[14:-2], bytes.fromhex("00000000"))

    def test_read_and_write_frames_validate_input_ranges(self):
        with self.assertRaises(ValueError):
            read_bank_frame(BANKS["user"], 0, 0)
        with self.assertRaises(ValueError):
            read_bank_frame(9, 1, 0)
        with self.assertRaises(ValueError):
            read_bank_frame(BANKS["tid"], 1, -1)
        with self.assertRaises(ValueError):
            read_bank_frame(BANKS["user"], 1, 0, address=0x10000)
        with self.assertRaises(ValueError):
            write_bank_frame(BANKS["reserved"], b"\x00\x00", 0)
        with self.assertRaises(ValueError):
            write_bank_frame(BANKS["user"], b"\x00\x00", 0, address=0x10000)
        with self.assertRaises(ValueError):
            write_bank_frame(BANKS["user"], b"", 0)

    def test_epc_write_starts_at_pc_and_does_not_send_tag_crc(self):
        epc = bytes.fromhex("E28068940000403682C91521")
        frame = write_epc_frame(epc, 0x3000)
        self.assertEqual(frame[2], 0x49)
        self.assertEqual(frame[9], BANKS["epc"])
        self.assertEqual(frame[10:12], bytes.fromhex("00 01"))
        self.assertEqual(frame[12:14], bytes.fromhex("00 07"))
        self.assertEqual(frame[14:16], bytes.fromhex("30 00"))
        self.assertEqual(frame[16:28], epc)

    def test_yrm100_epc_write_sends_pc_and_epc_from_word_address_one(self):
        old_epc = bytes.fromhex("E2004705788068201080010C")
        old_tag = Tag(old_epc, 0x3400, 0x7B0E)
        new_epc = bytes.fromhex("E200470578806820107C0111")
        reader = object.__new__(YRM100)
        requests = []
        reader.current_tag = old_tag
        reader.select = lambda selected: setattr(reader, "current_tag", selected)

        def response_for(tag):
            data = bytes((len(tag.epc) + 2,)) + tag.pc.to_bytes(2, "big") + tag.epc + b"\x00"
            return make_frame(0x49, data)

        def exchange(request):
            requests.append(request)
            selected = reader.current_tag
            response = response_for(selected)
            if request[2] == 0x49:
                address = int.from_bytes(request[10:12], "big")
                if address >= 2:
                    offset = (address - 2) * 2
                    updated = bytearray(selected.epc)
                    updated[offset : offset + 2] = request[14:16]
                    reader.current_tag = Tag(bytes(updated), selected.pc, selected.crc)
            return response

        reader.inventory = lambda: reader.current_tag

        reader.exchange = exchange
        with patch("yrm100.time.sleep"):
            reader.write_epc(old_tag, new_epc, 0)
        # The first three EPC words are unchanged; only the last three should be sent.
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(request[2] == 0x49 for request in requests))
        self.assertEqual([int.from_bytes(request[10:12], "big") for request in requests], [6, 7])
        self.assertEqual([request[14:16] for request in requests], [new_epc[index:index + 2] for index in (8, 10)])
        self.assertEqual(reader.current_tag.epc, new_epc)

    def test_epc_write_rejects_odd_or_oversized_epc(self):
        with self.assertRaises(ValueError):
            write_epc_frame(b"\x01", 0x3000)
        with self.assertRaises(ValueError):
            write_epc_frame(bytes(64), 0x3000)

    def test_yrm100_write_bank_sends_selected_bank_and_accepts_success(self):
        # Regression coverage for the full selected-bank write path (select + write).
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))
        reader = object.__new__(YRM100)
        reader.timeout = 1
        reader.connection = None
        reader.select = lambda _tag: None
        requests = []

        def exchange(request):
            requests.append(request)
            epc_len = len(tag.epc)
            pc = ((epc_len // 2) << 11).to_bytes(2, "big")
            return make_frame(0x49, bytes((len(tag.epc) + 2,)) + pc + tag.epc + b"\x00")

        reader.exchange = exchange
        data = bytes.fromhex("00000000")
        reader.write_bank(tag, BANKS["user"], data, 0)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][2], 0x49)
        self.assertEqual(requests[0][9], BANKS["user"])
        self.assertEqual(requests[0][14:18], data)

    def test_write_bank_rejects_unexpected_command_and_nonzero_status(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))
        reader = object.__new__(YRM100)
        reader.select = lambda _tag: None
        reader.exchange = lambda _request: make_frame(0x22)
        with self.assertRaisesRegex(ReaderError, "Unexpected response"):
            reader.write_bank(tag, BANKS["user"], bytes.fromhex("0000"), 0)

        pc = tag.pc.to_bytes(2, "big")
        reader.exchange = lambda _request: make_frame(0x49, bytes((len(tag.epc) + 2,)) + pc + tag.epc + b"\x01")
        with self.assertRaisesRegex(ReaderError, "status 0x01"):
            reader.write_bank(tag, BANKS["tid"], bytes.fromhex("0000"), 0)

    def test_yrm100_read_bank_returns_data_and_checks_response_length(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))
        reader = object.__new__(YRM100)
        reader.select = lambda _tag: None
        data = bytes.fromhex("11223344")
        pc = tag.pc.to_bytes(2, "big")
        reader.exchange = lambda _request: make_frame(0x39, pc + tag.epc + b"\x00" + data)
        self.assertEqual(reader.read_bank(tag, BANKS["user"], 2, 0), data)

        reader.exchange = lambda _request: make_frame(0x39, pc + tag.epc + b"\x00\x11")
        with self.assertRaisesRegex(ReaderError, "returned .* bytes"):
            reader.read_bank(tag, BANKS["user"], 2, 0)

    def test_exchange_ignores_stray_bytes_and_returns_valid_response(self):
        response = make_frame(0x07, b"\x00")

        class FakeConnection:
            def __init__(self):
                self.input = deque(
                    [b"\x00", *[bytes((byte,)) for byte in b"noise"], *[bytes((byte,)) for byte in response]]
                )
                self.written = None

            def reset_input_buffer(self):
                pass

            def write(self, request):
                self.written = request

            def flush(self):
                pass

            def read(self, _size):
                return self.input.popleft() if self.input else b""

        reader = object.__new__(YRM100)
        reader.connection = FakeConnection()
        reader.timeout = 1
        with patch("yrm100.time.monotonic", return_value=1):
            actual = reader.exchange(make_frame(0x07, b"\x02"))
        self.assertEqual(actual, response)
        self.assertEqual(reader.connection.written, make_frame(0x07, b"\x02"))

    def test_exchange_converts_module_error_frame_to_code_and_description(self):
        response = make_frame(0xFF, b"\x16")

        class FakeConnection:
            def __init__(self):
                self.input = deque(bytes((byte,)) for byte in response)

            def reset_input_buffer(self):
                pass

            def write(self, _request):
                pass

            def flush(self):
                pass

            def read(self, _size):
                return self.input.popleft() if self.input else b""

        reader = object.__new__(YRM100)
        reader.connection = FakeConnection()
        reader.timeout = 1
        with patch("yrm100.time.monotonic", return_value=1):
            with self.assertRaises(ModuleError) as raised:
                reader.exchange(make_frame(0x39))
        self.assertEqual(raised.exception.code, 0x16)
        self.assertIn("password is incorrect", str(raised.exception))

    def test_hex_password_and_write_cli_parsing(self):
        self.assertEqual(parse_hex("e2:00 34-12"), bytes.fromhex("E2003412"))
        self.assertEqual(parse_password("0x1234abcd"), 0x1234ABCD)
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_hex("123")
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_password("100000000")
        args = make_parser().parse_args(["write", "--bank", "tid", "--data", "E2003412"])
        self.assertEqual(args.action, "write")
        self.assertEqual(args.bank, "tid")
        self.assertEqual(args.data, bytes.fromhex("E2003412"))

    def test_direct_cli_tid_write_uses_tid_bank_and_closes_reader(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            instance = None

            def __init__(self, _port):
                self.written = None
                self.closed = False
                FakeReader.instance = self

            def set_region(self, _region):
                pass

            def inventory(self):
                return tag

            def write_bank(self, selected_tag, bank, data, password):
                self.written = (selected_tag.epc, bank, data, password)

            def read_bank(self, _tag, _bank, words, _password):
                return bytes.fromhex("E2003412")

            def close(self):
                self.closed = True

        with patch("yrm100.YRM100", FakeReader), \
             patch("yrm100.detect_port", return_value="/dev/fake"), \
             patch("builtins.input", return_value=tag.epc.hex().lower()), \
             redirect_stdout(StringIO()):
            from yrm100 import main
            result = main(["--port", "/dev/fake", "write", "--bank", "tid", "--data", "E2003412", "--region", "us"])
        self.assertEqual(result, 0)
        self.assertEqual(
            FakeReader.instance.written,
            (tag.epc, BANKS["tid"], bytes.fromhex("E2003412"), 0),
        )
        self.assertTrue(FakeReader.instance.closed)

    def test_direct_cli_write_confirmation_mismatch_does_not_write(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            instance = None

            def __init__(self, _port):
                self.write_called = False
                self.closed = False
                FakeReader.instance = self

            def set_region(self, _region):
                pass

            def inventory(self):
                return tag

            def write_bank(self, *_args):
                self.write_called = True

            def close(self):
                self.closed = True

        with patch("yrm100.YRM100", FakeReader), \
             patch("yrm100.detect_port", return_value="/dev/fake"), \
             patch("builtins.input", return_value="wrong-epc"), \
             redirect_stdout(StringIO()):
            from yrm100 import main
            with self.assertRaisesRegex(ReaderError, "Confirmation did not match"):
                main(["--port", "/dev/fake", "write", "--bank", "user", "--data", "00000000", "--region", "us"])
        self.assertFalse(FakeReader.instance.write_called)
        self.assertTrue(FakeReader.instance.closed)

    def test_guided_copy_reads_source_then_writes_user_and_epc_to_target(self):
        source = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28068940000403682C91521") + b"\x01\xDB"))
        target = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            def __init__(self):
                self.tags = iter((source, target))
                self.read_args = None
                self.writes = []
                self.current_epc = target.epc
                self.user_data = b""

            def inventory(self):
                try:
                    return next(self.tags)
                except StopIteration:
                    return Tag(self.current_epc, source.pc, source.crc)

            def read_bank(self, tag, bank, words, password, address=0):
                self.read_args = (tag.epc, bank, words, password, address)
                if address + words > 4:
                    raise ModuleError(0xA3, "range exceeded")
                if tag.epc == target.epc and bank == BANKS["user"] and self.user_data:
                    return self.user_data[address * 2 : (address + words) * 2]
                return bytes(words * 2)

            def write_bank(self, tag, bank, data, password):
                self.writes.append((tag.epc, bank, data, password))
                self.user_data = data

            def write_epc(self, tag, epc, password):
                self.writes.append((tag.epc, BANKS["epc"], epc, password))
                self.current_epc = epc

        fake = FakeReader()
        with patch("builtins.input", return_value="y"), redirect_stdout(StringIO()):
            copy_tag(fake, 0)
        self.assertEqual(fake.read_args[:4], (target.epc, BANKS["user"], 4, 0))
        self.assertEqual(fake.writes, [
            (target.epc, BANKS["user"], bytes(8), 0),
            (target.epc, BANKS["epc"], source.epc, 0),
        ])

    def test_guided_copy_retries_source_read_after_tag_moves_out_of_field(self):
        source = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28068940000403682C91521") + b"\x01\xDB"))
        target = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            def __init__(self):
                self.read_attempts = 0
                self.tags = iter((source, source, target, target))
                self.writes = []
                self.user_data = b""
                self.current_epc = target.epc

            def inventory(self):
                try:
                    return next(self.tags)
                except StopIteration:
                    return Tag(self.current_epc, source.pc, source.crc)

            def read_bank(self, _tag, _bank, words, _password, address=0):
                self.read_attempts += 1
                if self.read_attempts == 1:
                    raise ModuleError(0x09, "tag not found")
                if address + words > 4:
                    raise ModuleError(0xA3, "range exceeded")
                return self.user_data[:words * 2] if self.user_data else bytes(words * 2)

            def write_bank(self, tag, bank, data, password):
                self.writes.append((tag.epc, bank, data, password))
                self.user_data = data

            def write_epc(self, tag, epc, password):
                self.writes.append((tag.epc, BANKS["epc"], epc, password))
                self.current_epc = epc

        fake = FakeReader()
        with patch("builtins.input", return_value="y"), redirect_stdout(StringIO()):
            copy_tag(fake, 0)
        self.assertGreater(fake.read_attempts, 2)
        self.assertGreaterEqual(len(fake.writes), 2)
        self.assertEqual(fake.writes[-1][1], BANKS["epc"])

    def test_guided_copy_handles_source_user_read_timeouts_and_offers_epc_only(self):
        source = Tag(bytes.fromhex("E28068940000403682C91521"), 0x3000, 0)
        target = Tag(bytes.fromhex("E28069950000400D5BE7CDF9"), 0x3000, 0)

        class FakeReader:
            def __init__(self):
                self.inventory_count = 0
                self.read_attempts = 0
                self.writes = []
                self.current_epc = target.epc

            def inventory(self):
                self.inventory_count += 1
                if self.inventory_count == 1:
                    return source
                if self.inventory_count in (2, 3):
                    return source
                return Tag(self.current_epc, target.pc, target.crc)

            def read_bank(self, _tag, _bank, _words, _password, address=0):
                self.read_attempts += 1
                raise ReaderError("Timed out waiting for the reader; check the port, baud rate, and tag position")

            def write_epc(self, _tag, epc, _password):
                self.writes.append((BANKS["epc"], epc))
                self.current_epc = epc

        fake = FakeReader()
        prompts = iter(("", "", "", "y", "", "y", "y"))
        output = StringIO()
        with patch("builtins.input", side_effect=lambda _prompt: next(prompts)), redirect_stdout(output):
            copy_tag(fake, 0)
        self.assertEqual(fake.read_attempts, 3)
        self.assertEqual(fake.writes, [(BANKS["epc"], source.epc)])
        self.assertIn("source EPC E28068940000403682C91521 was read successfully", output.getvalue())
        self.assertIn("separate User-memory read command", output.getvalue())
        self.assertIn("copy will include the EPC only", output.getvalue())

    def test_copy_discovers_user_memory_and_continues_to_destination(self):
        source = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28068940000403682C91521") + b"\x01\xDB"))
        target = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            def __init__(self):
                self.tags = iter((source, target))
                self.writes = []
                self.user_data = b""
                self.current_epc = target.epc

            def inventory(self):
                try:
                    return next(self.tags)
                except StopIteration:
                    return Tag(self.current_epc, source.pc, source.crc)

            def read_bank(self, _tag, _bank, words, _password, address=0):
                if address + words > 2:
                    raise ModuleError(0xA3, "range exceeded")
                if self.user_data:
                    return self.user_data[address * 2 : (address + words) * 2]
                return bytes(words * 2)

            def write_bank(self, tag, bank, data, password):
                self.writes.append((tag.epc, bank, data, password))
                self.user_data = data

            def write_epc(self, tag, epc, password):
                self.writes.append((tag.epc, BANKS["epc"], epc, password))
                self.current_epc = epc

        fake = FakeReader()
        prompts = iter(("", "", "y", "y"))
        with patch("builtins.input", side_effect=lambda _prompt: next(prompts)), redirect_stdout(StringIO()):
            copy_tag(fake, 0)
        self.assertEqual(fake.writes, [
            (target.epc, BANKS["user"], bytes(4), 0),
            (target.epc, BANKS["epc"], source.epc, 0),
        ])

    def test_discovers_all_accessible_user_words(self):
        class FakeReader:
            def read_bank(self, _tag, bank, words, _password, address=0):
                if bank != BANKS["user"]:
                    raise AssertionError("expected User bank")
                if address + words > 3:
                    raise ModuleError(0xA3, "range exceeded")
                return b"".join(bytes((address + index + 1,)) * 2 for index in range(words))

        self.assertEqual(
            read_all_user_memory(FakeReader(), object(), 0, max_words=8),
            bytes.fromhex("010102020303"),
        )

    def test_user_write_retries_transient_tag_loss(self):
        class FakeReader:
            attempts = 0

            def write_bank(self, _tag, _bank, _data, _password):
                self.attempts += 1
                if self.attempts == 1:
                    raise ModuleError(0x09, "tag not found")

        fake = FakeReader()
        with patch("builtins.input", return_value=""), redirect_stdout(StringIO()):
            write_user_with_retry(fake, object(), bytes.fromhex("1234"), 0)
        self.assertEqual(fake.attempts, 2)

    def test_epc_write_retries_only_after_inventory_shows_original_and_verifies_new_epc(self):
        original = Tag(bytes.fromhex("E28069950000400D5BE7CDF9"), 0x3000, 0)
        requested = bytes.fromhex("E28068940000403682C91521")

        class FakeReader:
            def __init__(self):
                self.current_epc = original.epc
                self.write_attempts = 0
                self.inventory_reads = 0

            def write_epc(self, _tag, epc, _password):
                self.write_attempts += 1
                # First write loses its acknowledgement and does not change the tag.
                if self.write_attempts > 1:
                    self.current_epc = epc

            def inventory(self):
                self.inventory_reads += 1
                return Tag(self.current_epc, 0x3000, 0)

        reader = FakeReader()
        with patch("builtins.input", return_value=""), redirect_stdout(StringIO()):
            from yrm100 import write_epc_with_retry
            write_epc_with_retry(reader, original, requested, 0)
        self.assertEqual(reader.write_attempts, 2)
        self.assertEqual(reader.inventory_reads, 2)
        self.assertEqual(reader.current_epc, requested)

    def test_epc_write_ack_error_is_resolved_by_readback_without_duplicate_write(self):
        original = Tag(bytes.fromhex("E28069950000400D5BE7CDF9"), 0x3000, 0)
        requested = bytes.fromhex("E28068940000403682C91521")

        class FakeReader:
            def __init__(self):
                self.current_epc = original.epc
                self.write_attempts = 0

            def write_epc(self, _tag, epc, _password):
                self.write_attempts += 1
                self.current_epc = epc
                raise ReaderError("Reader response did not confirm a successful EPC write")

            def inventory(self):
                return Tag(self.current_epc, 0x3000, 0)

        reader = FakeReader()
        with redirect_stdout(StringIO()):
            from yrm100 import write_epc_with_retry
            write_epc_with_retry(reader, original, requested, 0)
        self.assertEqual(reader.write_attempts, 1)
        self.assertEqual(reader.current_epc, requested)

    def test_epc_write_retries_readback_inventory_without_resending_write(self):
        original = Tag(bytes.fromhex("E28069950000400D5BE7CDF9"), 0x3000, 0)
        requested = bytes.fromhex("E28068940000403682C91521")

        class FakeReader:
            def __init__(self):
                self.current_epc = original.epc
                self.write_attempts = 0
                self.inventory_attempts = 0

            def write_epc(self, _tag, epc, _password):
                self.write_attempts += 1
                self.current_epc = epc

            def inventory(self):
                self.inventory_attempts += 1
                if self.inventory_attempts == 1:
                    raise ModuleError(0x15, "inventory did not read a tag")
                return Tag(self.current_epc, 0x3000, 0)

        reader = FakeReader()
        with patch("builtins.input", return_value=""), redirect_stdout(StringIO()):
            from yrm100 import write_epc_with_retry
            write_epc_with_retry(reader, original, requested, 0)
        self.assertEqual(reader.write_attempts, 1)
        self.assertEqual(reader.inventory_attempts, 2)
        self.assertEqual(reader.current_epc, requested)

    def test_epc_write_verification_keeps_polling_without_prompt_until_detected(self):
        original = Tag(bytes.fromhex("E28069950000400D5BE7CDF9"), 0x3000, 0)
        requested = bytes.fromhex("E28068940000403682C91521")

        class FakeReader:
            def __init__(self):
                self.current_epc = original.epc
                self.write_attempts = 0
                self.inventory_attempts = 0

            def write_epc(self, _tag, epc, _password):
                self.write_attempts += 1
                self.current_epc = epc

            def inventory(self):
                self.inventory_attempts += 1
                if self.inventory_attempts <= 5:
                    raise ModuleError(0x15, "inventory did not read a tag")
                return Tag(self.current_epc, 0x3000, 0)

        fake = FakeReader()
        with patch("yrm100.time.sleep"), redirect_stdout(StringIO()):
            from yrm100 import write_epc_with_retry
            write_epc_with_retry(fake, original, requested, 0)
        self.assertEqual(fake.write_attempts, 1)
        self.assertEqual(fake.inventory_attempts, 6)
        self.assertEqual(fake.current_epc, requested)

    def test_inventory_matching_epc_retries_0x15_until_intermediate_epc_appears(self):
        expected = bytes.fromhex("E200470578806820107C010C")
        tag = Tag(expected, 0x3400, 0)

        class FakeReader(YRM100):
            def __init__(self):
                self.attempts = 0

            def inventory(self):
                self.attempts += 1
                if self.attempts < 4:
                    raise ModuleError(0x15, "inventory did not read a tag")
                return tag

        reader = FakeReader()
        with patch("yrm100.time.sleep"):
            result = reader.inventory_matching_epc(expected)
        self.assertEqual(result.epc, expected)
        self.assertEqual(reader.attempts, 4)

    def test_user_write_readback_mismatch_is_not_reported_as_success(self):
        class FakeReader:
            def write_bank(self, *_args):
                pass

            def read_bank(self, *_args):
                return bytes.fromhex("FFFF")

        with patch("builtins.input", return_value="n"), redirect_stdout(StringIO()):
            from yrm100 import write_bank_with_retry
            with self.assertRaisesRegex(ReaderError, "read-back mismatch"):
                write_bank_with_retry(FakeReader(), object(), BANKS["user"], bytes.fromhex("1234"), 0, "User-memory")

    def test_inventory_read_retries_transient_no_tag_result(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            attempts = 0

            def inventory(self):
                self.attempts += 1
                if self.attempts == 1:
                    raise ModuleError(0x15, "no tag")
                return tag

        fake = FakeReader()
        with patch("builtins.input", return_value=""), redirect_stdout(StringIO()):
            result = inventory_for_user_operation(fake)
        self.assertEqual(result.epc, tag.epc)
        self.assertEqual(fake.attempts, 2)

    def test_inventory_until_tag_reports_repeated_no_tag_and_can_cancel(self):
        class FakeReader:
            attempts = 0

            def inventory(self):
                self.attempts += 1
                raise ModuleError(0x15, "no inventory tag")

        fake = FakeReader()
        output = StringIO()
        with patch("builtins.input", return_value="n"), redirect_stdout(output):
            with self.assertRaisesRegex(ReaderError, "cancelled after 3 unsuccessful"):
                inventory_until_tag(fake, different_from=b"source-tag")
        self.assertEqual(fake.attempts, 3)
        self.assertIn("not returned a valid tag EPC after 3 inventory attempts", output.getvalue())

    def test_inventory_until_tag_reports_epc_before_returning_destination(self):
        tag = Tag(bytes.fromhex("E28069950000400D5BE7CDF9"), 0x3000, 0)

        class FakeReader:
            def inventory(self):
                return tag

        output = StringIO()
        with redirect_stdout(output):
            actual = inventory_until_tag(FakeReader(), different_from=bytes.fromhex("E28068940000403682C91521"))
        self.assertEqual(actual, tag)
        self.assertIn(f"Tag EPC read successfully: {tag.epc.hex().upper()}", output.getvalue())

    def test_inventory_until_tag_can_retry_after_three_no_tag_responses(self):
        tag = Tag(bytes.fromhex("E28069950000400D5BE7CDF9"), 0x3000, 0)

        class FakeReader:
            attempts = 0

            def inventory(self):
                self.attempts += 1
                if self.attempts <= 3:
                    raise ModuleError(0x15, "no inventory tag")
                return tag

        fake = FakeReader()
        prompts = iter(("",))
        output = StringIO()
        with patch("builtins.input", side_effect=lambda _prompt: next(prompts)), redirect_stdout(output):
            actual = inventory_until_tag(fake, different_from=b"different-source")
        self.assertEqual(actual, tag)
        self.assertEqual(fake.attempts, 4)
        self.assertIn("Tag EPC read successfully", output.getvalue())

    def test_memory_read_retries_when_tag_is_temporarily_lost(self):
        class FakeReader:
            attempts = 0

            def read_bank(self, _tag, _bank, _words, _password):
                self.attempts += 1
                if self.attempts == 1:
                    raise ModuleError(0x09, "tag not found")
                return bytes.fromhex("1122334455667788")

        fake = FakeReader()
        with patch("builtins.input", return_value=""), redirect_stdout(StringIO()):
            data = read_bank_with_retry(fake, object(), BANKS["user"], 4, 0)
        self.assertEqual(data, bytes.fromhex("1122334455667788"))
        self.assertEqual(fake.attempts, 2)

    def test_interactive_menu_accepts_simple_yes_for_user_write(self):
        source = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            instance = None

            def __init__(self, _port):
                self.written = None
                FakeReader.instance = self

            def set_region(self, _region):
                pass

            def inventory(self):
                return source

            def write_bank(self, tag, bank, data, password):
                self.written = (tag.epc, bank, data, password)

            def read_bank(self, _tag, _bank, words, _password):
                return bytes.fromhex("1122334455667788")[:words * 2]

            def close(self):
                pass

        answers = iter(("3", "3", "3", "1122334455667788", "y", "2"))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)), \
             patch("yrm100.YRM100", FakeReader), \
             patch("yrm100.detect_port", return_value="/dev/fake"), \
             redirect_stdout(StringIO()):
            from yrm100 import interactive_menu
            interactive_menu("/dev/fake", 0)
        self.assertEqual(FakeReader.instance.written, (source.epc, BANKS["user"], bytes.fromhex("1122334455667788"), 0))

    def test_interactive_option_three_can_write_tid_memory(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            instance = None

            def __init__(self, _port):
                self.written = None
                self.current_epc = tag.epc
                FakeReader.instance = self

            def set_region(self, _region):
                pass

            def inventory(self):
                return Tag(self.current_epc, tag.pc, tag.crc)

            def write_bank(self, selected_tag, bank, data, password):
                self.written = (selected_tag.epc, bank, data, password)

            def read_bank(self, _tag, _bank, words, _password):
                return bytes.fromhex("E2003412")

            def close(self):
                pass

        answers = iter(("3", "3", "2", "E2003412", "y", "2"))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)), \
             patch("yrm100.YRM100", FakeReader), \
             patch("yrm100.detect_port", return_value="/dev/fake"), \
             redirect_stdout(StringIO()):
            from yrm100 import interactive_menu
            interactive_menu("/dev/fake", 0)
        self.assertEqual(
            FakeReader.instance.written,
            (tag.epc, BANKS["tid"], bytes.fromhex("E2003412"), 0),
        )

    def test_interactive_option_three_can_write_epc(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            instance = None

            def __init__(self, _port):
                self.written = None
                self.current_epc = tag.epc
                FakeReader.instance = self

            def set_region(self, _region):
                pass

            def inventory(self):
                return Tag(self.current_epc, tag.pc, tag.crc)

            def write_epc(self, selected_tag, epc, password):
                self.written = (selected_tag.epc, epc, password)
                self.current_epc = epc

            def read_bank(self, _tag, _bank, _words, _password):
                return b""

            def close(self):
                pass

        new_epc = bytes.fromhex("300833B2DDD9014000000001")
        answers = iter(("3", "3", "1", new_epc.hex(), "y", "2"))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)), \
             patch("yrm100.YRM100", FakeReader), \
             patch("yrm100.detect_port", return_value="/dev/fake"), \
             redirect_stdout(StringIO()):
            from yrm100 import interactive_menu
            interactive_menu("/dev/fake", 0)
        self.assertEqual(FakeReader.instance.written, (tag.epc, new_epc, 0))

    def test_interactive_option_three_prompts_immediate_epc_verification(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            instance = None

            def __init__(self, _port):
                self.current_epc = tag.epc
                self.write_called = False
                FakeReader.instance = self

            def set_region(self, _region):
                pass

            def inventory(self):
                return Tag(self.current_epc, tag.pc, tag.crc)

            def write_epc(self, _selected_tag, epc, _password):
                self.write_called = True
                self.current_epc = epc

            def close(self):
                pass

        new_epc = bytes.fromhex("E200470578806820107C0111")
        answers = iter(("3", "3", "1", new_epc.hex(), "y", "2"))
        output = StringIO()
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)), \
             patch("yrm100.YRM100", FakeReader), \
             patch("yrm100.detect_port", return_value="/dev/fake"), \
             redirect_stdout(output):
            from yrm100 import interactive_menu
            interactive_menu("/dev/fake", 0)
        self.assertTrue(FakeReader.instance.write_called)
        self.assertIn("write the EPC, then immediately inventory it again for verification", output.getvalue())
        self.assertIn("EPC read-back verified", output.getvalue())

    def test_interactive_option_one_reads_selected_tid_bank(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            instance = None

            def __init__(self, _port):
                self.read_args = None
                FakeReader.instance = self

            def set_region(self, _region):
                pass

            def inventory(self):
                return tag

            def read_bank(self, selected_tag, bank, words, password):
                self.read_args = (selected_tag.epc, bank, words, password)
                return bytes.fromhex("E200341201234567")

            def close(self):
                pass

        answers = iter(("3", "1", "2", "4", "3"))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)), \
             patch("yrm100.YRM100", FakeReader), \
             patch("yrm100.detect_port", return_value="/dev/fake"), \
             redirect_stdout(StringIO()):
            from yrm100 import interactive_menu
            interactive_menu("/dev/fake", 0)
        self.assertEqual(FakeReader.instance.read_args, (tag.epc, BANKS["tid"], 4, 0))

    def test_interactive_read_can_read_another_tag_then_return_to_main_menu(self):
        tag = parse_tag(make_frame(0x22, b"\x00\x30\x00" + bytes.fromhex("E28069950000400D5BE7CDF9") + b"\x75\xE4"))

        class FakeReader:
            instance = None

            def __init__(self, _port):
                self.inventory_count = 0
                FakeReader.instance = self

            def set_region(self, _region):
                pass

            def inventory(self):
                self.inventory_count += 1
                return tag

            def close(self):
                pass

        answers = iter(("3", "1", "1", "1", "2", "2", "2"))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)), \
             patch("yrm100.YRM100", FakeReader), \
             patch("yrm100.detect_port", return_value="/dev/fake"), \
             patch("yrm100.continuous_scan"), \
             redirect_stdout(StringIO()):
            from yrm100 import interactive_menu
            interactive_menu("/dev/fake", 0)
        self.assertEqual(FakeReader.instance.inventory_count, 2)

    def test_region_prompt_defaults_to_us_and_accepts_region_name(self):
        with patch("builtins.input", return_value=""):
            self.assertEqual(choose_region(None), "us")
        with patch("builtins.input", return_value="europe"):
            self.assertEqual(choose_region(None), "europe")

    def test_inventory_frame_length_and_checksum_cover_epc_mask(self):
        epc = bytes.fromhex("E28068940000403682C91521")
        frame = select_tag_frame(epc)
        self.assertEqual(frame[3:5], bytes.fromhex("00 13"))
        self.assertEqual(frame[-2], sum(frame[1:-2]) & 0xFF)


if __name__ == "__main__":
    unittest.main()
