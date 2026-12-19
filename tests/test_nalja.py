import base64
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from nola_tools import nalja


class FirmwareUpdateTests(unittest.TestCase):
    device = "0011223344556677"
    application = "00000000-0000-4000-8000-000000000001"
    firmware = b"abcdefghi"

    def setUp(self):
        resources = contextlib.ExitStack()
        self.addCleanup(resources.close)
        self.image = resources.enter_context(tempfile.TemporaryFile())
        resources.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.image.write(self.firmware)
        self.image.seek(0)
        self.client = Mock()
        self.client.subscribe.return_value = (nalja.mqtt.MQTT_ERR_SUCCESS, 7)
        self.client.publish.return_value.rc = nalja.mqtt.MQTT_ERR_SUCCESS
        args = SimpleNamespace(region=2, chunksize=5, offset=0, timeout=30)
        self.update = nalja.FirmwareUpdate(self.client, self.application, self.device, self.image, args)
        self.topic = f"application/{self.application}/device/{self.device}"

    def start(self):
        success = SimpleNamespace(is_failure=False)
        self.update.on_connect(self.client, None, None, success, None)
        self.client.publish.assert_not_called()
        self.update.on_subscribe(self.client, None, 7, [success] * 3, None)

    def event(self, event, payload, retain=False):
        message = SimpleNamespace(
            topic=f"{self.topic}/event/{event}", payload=json.dumps(payload), retain=retain
        )
        self.update.on_message(self.client, None, message)

    def downlink(self):
        (topic, body), options = self.client.publish.call_args
        self.assertEqual(topic, f"{self.topic}/command/down")
        self.assertEqual(options, {"qos": 1})
        command = json.loads(body)
        self.assertEqual(command["devEui"], self.device)
        self.assertEqual(command["fPort"], 67)
        self.assertTrue(command["confirmed"])
        self.assertTrue(command["expiresAt"].endswith("Z"))
        return command["id"], base64.b64decode(command["data"])

    def reply(self, request, data=b"", retain=False):
        payload = base64.b64encode(request[:3] + b"\x00" + data).decode("ascii")
        self.event("up", {"fPort": 67, "data": payload}, retain=retain)

    def test_transfer_waits_for_firmware_replies_and_checks_md5_before_update(self):
        self.start()
        self.assertEqual(
            self.client.subscribe.call_args.args[0],
            [(f"{self.topic}/event/{event}", 1) for event in ("up", "ack", "log")],
        )
        delete_id, delete = self.downlink()
        self.assertEqual(delete[0], nalja.MESSAGE_TYPE_DELETE)
        self.event("ack", {"queueItemId": delete_id, "acknowledged": True})
        self.reply(delete, retain=True)
        self.assertEqual(self.client.publish.call_count, 1)
        self.reply(delete)
        _, first_chunk = self.downlink()
        self.assertEqual(first_chunk[3:], b"\x00\x00\x00abcde")
        self.reply(first_chunk)
        _, second_chunk = self.downlink()
        self.assertEqual(second_chunk[3:], b"\x05\x00\x00fghi")
        self.reply(second_chunk)
        _, verify = self.downlink()
        self.assertEqual(verify[0], nalja.MESSAGE_TYPE_MD5)
        self.reply(verify, hashlib.md5(self.firmware).digest())

        update_id, update = self.downlink()
        self.assertEqual(update[0], nalja.MESSAGE_TYPE_FWUPDATE)
        self.event("ack", {"queueItemId": delete_id, "acknowledged": True})
        self.assertFalse(self.update.complete)
        self.event("ack", {"queueItemId": update_id, "acknowledged": True})
        self.assertTrue(self.update.complete)

    def test_reduces_chunk_size_at_the_same_offset_and_retries_negative_ack(self):
        self.update.offset = 3
        self.start()
        chunk_id, chunk = self.downlink()
        self.assertEqual(chunk[3:], b"\x03\x00\x00defgh")
        self.event("log", {
            "code": "DOWNLINK_PAYLOAD_SIZE",
            "context": {"queue_item_id": chunk_id, "max_payload_size": "8"},
        })
        shorter_id, shorter_chunk = self.downlink()
        self.assertEqual(shorter_chunk[3:], b"\x03\x00\x00de")
        self.event("ack", {"queueItemId": shorter_id, "acknowledged": False})
        retry_id, retry = self.downlink()
        self.assertNotEqual(retry_id, shorter_id)
        self.assertEqual(retry, shorter_chunk)

        self.event("ack", {"queueItemId": shorter_id, "acknowledged": False})
        self.assertEqual(self.downlink()[0], retry_id)
        self.reply(retry)
        self.assertEqual(self.downlink()[1][3:], b"\x05\x00\x00fg")

    def test_bad_firmware_digest_does_not_request_update(self):
        self.update.offset = len(self.firmware)
        self.start()
        _, verify = self.downlink()
        self.assertEqual(verify[0], nalja.MESSAGE_TYPE_MD5)
        with self.assertRaisesRegex(nalja.UpdateError, "MD5 mismatch"):
            self.reply(verify, bytes(16))
        self.assertEqual(self.client.publish.call_count, 1)

    def test_timeout_does_not_duplicate_a_downlink_that_may_still_be_queued(self):
        self.start()
        self.update.deadline = 0
        with self.assertRaisesRegex(nalja.UpdateError, "Timed out waiting for downlink"):
            self.update.check_timeout()
        self.client.publish.assert_called_once()
