import argparse
import base64
import hashlib
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse
from uuid import UUID, uuid4

import paho.mqtt.client as mqtt

from . import __version__


FPORT = 67
MESSAGE_TYPE_SEND = 0
MESSAGE_TYPE_MD5 = 1
MESSAGE_TYPE_FWUPDATE = 2
MESSAGE_TYPE_DELETE = 3

RESULT_OK = 0
RESULT_ERROR_DUPLICATE_MESSAGE = 2

MAX_RETRIES = 3


class UpdateError(RuntimeError):
    def __init__(self, message, exit_code=6):
        super().__init__(message)
        self.exit_code = exit_code


class FirmwareUpdate:
    def __init__(self, client, application_id, device, image, args):
        self.client = client
        self.device = device
        self.image = image
        self.image_size = os.fstat(image.fileno()).st_size
        self.region = args.region
        self.chunk_size = args.chunksize
        self.offset = args.offset
        self.timeout = args.timeout
        self.sequence = random.randrange(256)

        topic = f"application/{application_id}/device/{device}"
        self.command_topic = f"{topic}/command/down"
        self.event_topics = {
            f"{topic}/event/up": self.on_uplink,
            f"{topic}/event/ack": self.on_ack,
            f"{topic}/event/log": self.on_log,
        }
        self.subscription_id = None
        self.request = None
        self.queue_item_id = None
        self.retries = 0
        self.acknowledged = False
        self.complete = False
        self.deadline = time.monotonic() + self.timeout

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            raise UpdateError(f"MQTT connection refused: {reason_code}", 3)
        result, self.subscription_id = client.subscribe(
            [(topic, 1) for topic in self.event_topics]
        )
        if result != mqtt.MQTT_ERR_SUCCESS:
            raise UpdateError(f"Cannot subscribe to ChirpStack events: {mqtt.error_string(result)}", 3)

    def on_subscribe(self, client, userdata, mid, reason_codes, properties):
        if mid != self.subscription_id:
            return
        if len(reason_codes) != len(self.event_topics) or any(code.is_failure for code in reason_codes):
            raise UpdateError("MQTT broker refused a ChirpStack event subscription.", 3)
        self.subscription_id = None
        if self.offset:
            self.image.seek(self.offset)
            self.send_next_chunk()
        else:
            self.send(MESSAGE_TYPE_DELETE)

    def on_message(self, client, userdata, message):
        handler = self.event_topics.get(message.topic)
        if self.complete or self.request is None or message.retain or handler is None:
            return
        try:
            event = json.loads(message.payload)
        except ValueError:
            return
        if isinstance(event, dict):
            handler(event)

    def publish(self):
        self.queue_item_id = str(uuid4())
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=self.timeout)
        command = {
            "id": self.queue_item_id,
            "devEui": self.device,
            "confirmed": True,
            "fPort": FPORT,
            "data": base64.b64encode(self.request).decode("ascii"),
            "expiresAt": expires_at.isoformat().replace("+00:00", "Z"),
        }
        result = self.client.publish(self.command_topic, json.dumps(command), qos=1)
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            raise UpdateError(f"Cannot publish downlink: {mqtt.error_string(result.rc)}", 3)
        self.acknowledged = False
        self.deadline = time.monotonic() + self.timeout

    def send(self, command, payload=b""):
        self.request = bytes((command, self.sequence, self.region)) + payload
        self.retries = 0
        self.publish()

    def retry(self, reason):
        if self.retries >= MAX_RETRIES:
            raise UpdateError(f"{reason} (retry limit reached).")
        self.retries += 1
        print(f"{reason} Retrying ({self.retries}/{MAX_RETRIES}).")
        self.publish()

    def check_timeout(self):
        if time.monotonic() < self.deadline:
            return
        if self.request is None:
            raise UpdateError("Timed out waiting for MQTT subscriptions.", 3)
        if self.acknowledged:
            self.retry("Timed out waiting for the device's FUOTA response.")
        else:
            raise UpdateError(f"Timed out waiting for downlink {self.queue_item_id}.")

    def send_next_chunk(self):
        offset = self.image.tell()
        data = self.image.read(min(self.chunk_size, self.image_size - offset))
        if data:
            print(f"Sending {len(data)} bytes from offset {offset}/{self.image_size}.")
            self.send(MESSAGE_TYPE_SEND, offset.to_bytes(3, "little") + data)
        else:
            self.send(MESSAGE_TYPE_MD5)

    def on_ack(self, event):
        if event.get("queueItemId") != self.queue_item_id or self.acknowledged:
            return
        if event.get("acknowledged") is False:
            self.retry("Device did not acknowledge the downlink.")
        elif event.get("acknowledged") is True:
            if self.request[0] == MESSAGE_TYPE_FWUPDATE:
                print("Device acknowledged the firmware update request.")
                self.complete = True
            else:
                self.acknowledged = True
                self.deadline = time.monotonic() + self.timeout

    def on_log(self, event):
        context = event.get("context")
        if not isinstance(context, dict) or context.get("queue_item_id") != self.queue_item_id:
            return
        if event.get("code") == "EXPIRED":
            raise UpdateError(f"Downlink {self.queue_item_id} expired.")
        if event.get("code") != "DOWNLINK_PAYLOAD_SIZE":
            return
        if self.request[0] != MESSAGE_TYPE_SEND:
            raise UpdateError("The FUOTA command exceeds the downlink payload limit.", 5)
        try:
            max_payload_size = int(context["max_payload_size"])
        except (KeyError, TypeError, ValueError):
            max_payload_size = len(self.request) - 1
        header_size = 6
        self.chunk_size = min(max_payload_size, len(self.request) - 1) - header_size
        if self.chunk_size <= 0:
            raise UpdateError("The downlink payload limit is too small for a firmware chunk.", 5)
        print(f"Reducing firmware chunk size to {self.chunk_size} bytes.")
        self.image.seek(int.from_bytes(self.request[3:header_size], "little"))
        self.send_next_chunk()

    def on_uplink(self, event):
        if event.get("fPort") != FPORT or not isinstance(event.get("data"), str):
            return
        try:
            raw = base64.b64decode(event["data"], validate=True)
        except ValueError:
            return
        if len(raw) < 4 or raw[:3] != self.request[:3]:
            return
        command, _, _, result = raw[:4]
        if command == MESSAGE_TYPE_MD5 and result == RESULT_OK and len(raw) != 20:
            return

        self.sequence = (self.sequence + 1) & 0xFF
        if command == MESSAGE_TYPE_SEND:
            if result in (RESULT_OK, RESULT_ERROR_DUPLICATE_MESSAGE):
                self.send_next_chunk()
            else:
                self.request = bytes((command, self.sequence, self.region)) + self.request[3:]
                self.retry(f"Device could not write the firmware chunk (result {result}).")
        elif command == MESSAGE_TYPE_DELETE:
            if result != RESULT_OK:
                raise UpdateError(f"Device could not delete the existing firmware (result {result}).", 2)
            self.send_next_chunk()
        elif command == MESSAGE_TYPE_MD5:
            if result != RESULT_OK:
                raise UpdateError(f"Device could not compute the firmware MD5 (result {result}).")
            self.image.seek(0)
            digest = hashlib.md5()
            for chunk in iter(lambda: self.image.read(8192), b""):
                digest.update(chunk)
            expected = digest.digest()
            if expected != raw[4:]:
                raise UpdateError(f"Firmware MD5 mismatch: expected {expected.hex()}, received {raw[4:].hex()}.")
            print(f"Firmware MD5 matched: {expected.hex()}.")
            self.send(MESSAGE_TYPE_FWUPDATE)
        elif command == MESSAGE_TYPE_FWUPDATE:
            if result != RESULT_OK:
                raise UpdateError(f"Device rejected the firmware update (result {result}).")
            print("Device accepted the firmware update request.")
            self.complete = True


def main():
    parser = argparse.ArgumentParser(
        description=f"Nalja firmware update tool for ChirpStack 4.14+ MQTT (Nol.A {__version__})"
    )
    parser.add_argument("broker", help="MQTT URL, e.g. mqtts://user:password@broker.example")
    parser.add_argument("application", help="ChirpStack application UUID")
    parser.add_argument("device", help="Device DevEUI as 16 hexadecimal digits")
    parser.add_argument("image", help="Firmware binary file")
    parser.add_argument("--region", type=int, default=0, help="Firmware slot number (default: 0)")
    parser.add_argument("--chunksize", type=int, default=240, help="Initial firmware chunk size (default: 240)")
    parser.add_argument("--offset", type=int, default=0, help="Resume from this byte offset without deleting firmware")
    parser.add_argument("--timeout", type=int, default=300, help="Wait and queue expiration in seconds (default: 300)")
    parser.add_argument("--cafile", help="CA certificate file for a private MQTT TLS broker")
    args = parser.parse_args()

    try:
        broker = urlparse(args.broker)
        port = broker.port
        application_id = str(UUID(args.application))
    except ValueError as exc:
        parser.error(str(exc))
    if broker.scheme not in ("mqtt", "mqtts") or not broker.hostname:
        parser.error("broker must be an mqtt:// or mqtts:// URL")
    if args.cafile and broker.scheme != "mqtts":
        parser.error("--cafile requires mqtts://")
    if not re.fullmatch(r"[0-9a-fA-F]{16}", args.device):
        parser.error("device must be a 16-digit hexadecimal DevEUI")
    if not 0 <= args.region <= 255 or args.chunksize <= 0 or args.timeout <= 0:
        parser.error("region must be 0–255 and chunksize and timeout must be positive")
    if port is None:
        port = 8883 if broker.scheme == "mqtts" else 1883

    try:
        with open(args.image, "rb") as image:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            update = FirmwareUpdate(client, application_id, args.device.lower(), image, args)
            if not 0 < update.image_size <= 0x1000000:
                parser.error("firmware size must be between 1 byte and 16 MiB")
            if not 0 <= args.offset <= update.image_size:
                parser.error("offset must be within the firmware image")
            if broker.username is not None:
                password = unquote(broker.password) if broker.password is not None else None
                client.username_pw_set(unquote(broker.username), password)
            if broker.scheme == "mqtts":
                client.tls_set(ca_certs=args.cafile)

            client.on_connect = update.on_connect
            client.on_subscribe = update.on_subscribe
            client.on_message = update.on_message
            try:
                result = client.connect(broker.hostname, port)
                while result == mqtt.MQTT_ERR_SUCCESS and not update.complete:
                    result = client.loop(timeout=1.0)
                    if result == mqtt.MQTT_ERR_SUCCESS and not update.complete:
                        update.check_timeout()
                if not update.complete:
                    raise UpdateError(f"MQTT connection failed: {mqtt.error_string(result)}", 3)
            finally:
                client.disconnect()
    except UpdateError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    except (OSError, ValueError, OverflowError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
