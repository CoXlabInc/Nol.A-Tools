import binascii
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from nola_tools import nolja


class BootloaderSerial:
    def __init__(self, crc_response='match'):
        self.crc_response = crc_response
        self.pending = bytearray()
        self.commands = []
        self.image = bytearray()
        self.closed = False

    @property
    def in_waiting(self):
        return len(self.pending)

    def reset_input_buffer(self):
        self.pending.clear()

    def write(self, frame):
        length = int.from_bytes(frame[1:3], 'little')
        payload = bytes(frame[3:-2])
        assert frame[0] == 0x80 and length == len(payload)
        assert binascii.crc_hqx(payload, 0xFFFF) == int.from_bytes(frame[-2:], 'little')
        self.commands.append(payload)

        command = payload[0]
        if command == 0x1C:
            response = bytes.fromhex('3a 00 11 22 33 44 55 66 77')
        elif command == 0x15:
            self.image.clear()
            response = b'\x3b\x00'
        elif command == 0x10:
            assert int.from_bytes(payload[1:4], 'little') == len(self.image)
            self.image.extend(payload[4:])
            response = b'\x3b\x00'
        elif command == 0x16:
            assert int.from_bytes(payload[1:4], 'little') == 0
            assert int.from_bytes(payload[4:], 'little') == len(self.image)
            if self.crc_response == 'missing':
                self.pending += b'\x00'
                return
            crc = binascii.crc_hqx(self.image, 0xFFFF)
            if self.crc_response == 'mismatch':
                crc ^= 1
            response = b'\x3a' + crc.to_bytes(2, 'little')
        else:
            assert command == 0x17
            response = b'\x3b\x00'

        self.pending += b'\x00\x80' + len(response).to_bytes(2, 'little') + response
        self.pending += binascii.crc_hqx(response, 0xFFFF).to_bytes(2, 'little')

    def flush(self):
        pass

    def read(self, size):
        result = bytes(self.pending[:size])
        del self.pending[:size]
        return result

    def close(self):
        self.closed = True


class NoljaTests(unittest.TestCase):
    def test_help_when_executed_as_script_or_module(self):
        for arguments in ((nolja.__file__,), ('-m', 'nola_tools.nolja')):
            with self.subTest(arguments=arguments):
                completed = subprocess.run(
                    [sys.executable, *arguments, '--help'],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertIn('Nol.ja flasher', completed.stdout)

    def invoke(self, serial_port, *arguments):
        with mock.patch.object(nolja.serial, 'Serial', return_value=serial_port) as open_port:
            with mock.patch('sys.argv', ['nolja', 'test-port', *arguments]):
                with contextlib.redirect_stdout(io.StringIO()) as stdout:
                    with contextlib.redirect_stderr(io.StringIO()) as stderr:
                        result = nolja.main()
        return result, stdout.getvalue(), stderr.getvalue(), open_port

    def test_binary_flash_writes_short_final_block_and_reboots_after_crc(self):
        peer = BootloaderSerial()
        image = bytes(range(256)) + b'abc'
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / 'image.bin'
            filename.write_bytes(image)
            result, output, _, _ = self.invoke(peer, '--flash', str(filename))

        self.assertEqual(result, 0)
        self.assertIn('Flashing:', output)
        self.assertEqual(peer.image, image)
        self.assertEqual([payload[0] for payload in peer.commands], [0x1C, 0x15, 0x10, 0x10, 0x16, 0x17])
        self.assertEqual([len(payload) for payload in peer.commands[2:4]], [260, 7])
        self.assertTrue(peer.closed)

    def test_bad_or_missing_device_crc_skips_reboot_and_closes_port(self):
        for response in ('mismatch', 'missing'):
            with self.subTest(response=response):
                peer = BootloaderSerial(crc_response=response)
                with tempfile.TemporaryDirectory() as directory:
                    filename = Path(directory) / 'image.bin'
                    filename.write_bytes(b'firmware')
                    result, _, errors, _ = self.invoke(peer, '--flash', str(filename))

                self.assertEqual(result, 5)
                self.assertIn('CRC', errors)
                self.assertEqual(peer.commands[-1][0], 0x16)
                self.assertTrue(peer.closed)

    def test_eui_only_does_not_erase_firmware(self):
        peer = BootloaderSerial()
        result, _, _, _ = self.invoke(peer, '--eui', '0011223344556677')
        self.assertEqual(result, 0)
        self.assertEqual(peer.commands, [b'\x1c', bytes.fromhex('17 00 11 22 33 44 55 66 77')])

    def test_empty_image_never_opens_serial_port(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / 'empty.bin'
            filename.touch()
            result, _, errors, open_port = self.invoke(BootloaderSerial(), '--flash', str(filename))

        self.assertEqual(result, 1)
        self.assertIn('image is empty', errors)
        open_port.assert_not_called()

    def test_flash_can_read_standard_input(self):
        peer = BootloaderSerial()
        with mock.patch('sys.stdin') as stdin:
            stdin.buffer = io.BytesIO(b'firmware from stdin')
            result, _, _, _ = self.invoke(peer, '--flash', '-')
        self.assertEqual(result, 0)
        self.assertEqual(peer.image, b'firmware from stdin')


if __name__ == '__main__':
    unittest.main()
