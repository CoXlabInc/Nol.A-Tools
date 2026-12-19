import sys
import serial
import binascii
import argparse
import json
import getpass
import base64
import time
import hashlib

if __package__:
    from . import __version__
else:
    try:
        from _version import version as __version__
    except ImportError:
        __version__ = "dev"

def receiveMessage():
    if format != 'bootloader':
        return None
    
    garbage = bytearray(b'')
    while True:
        r = ser.read(1)
        if len(r) == 0:
            print(f"No start delimeter: {garbage}", file=sys.stderr)
            return None
        elif r[0] == 0x80: # start message delimeter
            break
        garbage.append(r[0])
            

    r = ser.read(2)
    if len(r) != 2:
        if ser.in_waiting > 0:
            r += ser.read(ser.in_waiting)
        print(f"Invalid length field: {r}", file=sys.stderr)
        return None

    length = (r[0] << 0) + (r[1] << 8)
    message = ser.read(length)
    if len(message) != length:
        if ser.in_waiting > 0:
            r += ser.read(ser.in_waiting)
        print(f"Invalid length: {length} byte expected, but {len(message)} byte received. [{r}]", file=sys.stderr)
        return None

    r = ser.read(2)
    if len(r) != 2:
        if ser.in_waiting > 0:
            r += ser.read(ser.in_waiting)
        print(f"No CRC: {r}", file=sys.stderr)
        return None

    crc_received = r[0] + (r[1] << 8)
    crc_calculated = binascii.crc_hqx(message, 0xffff)

    if crc_calculated != crc_received:
        print(f"CRC error: 0x{crc_calculated:x} expected but 0x{crc_received}", file=sys.stderr)
        return None
    else:
        return message

def sendMessage(data, waitTime):
    if format == 'bootloader':
        msg = bytearray(b'\x80')
        msg.append((len(data) >> 0) & 0xFF)
        msg.append((len(data) >> 8) & 0xFF)
        msg += data
        crc = binascii.crc_hqx(data, 0xffff)
        msg.append((crc >> 0) & 0xFF)
        msg.append((crc >> 8) & 0xFF)
        ser.reset_input_buffer()
        ser.timeout = waitTime
        ser.write(msg)
        ser.flush()
        r = ser.read(1)
        if len(r) > 0 and r[0] == 0x00:  #ack
            return receiveMessage()
        else:
            print(f"No ack: {r}", file=sys.stderr)
            return None
    elif format == 'json':
        global password
        if len(password) > 0:
            data = f"{password} {data}"
        ser.reset_input_buffer()
        ser.timeout = waitTime
        ser.write(data.encode('ascii'))
        ser.flush()
        while True:
            r = ser.readline()
            if len(r) > 0:
                try:
                    message = json.loads(r)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(message, dict):
                    break
            else:
                return None

        result = message.get('result')
        if result == 'OK':
            return message
        elif result == 'not authorized' and len(password) == 0:
            password = getpass.getpass()
            return message
        else:
            return message
    return None
        
def sendGetEui64():
    if format == 'bootloader':
        msg = bytearray(b'\x1c')
        resp = sendMessage(msg, 1)
        if resp is not None and len(resp) == 9 and resp[0] == 0x3A:
            return resp[1:]
        else:
            return None
    elif format == 'json':
        msg = 'get deveui\r\n'
        resp = sendMessage(msg, 1)

        try:
            return bytes.fromhex(resp.get('deveui'))
        except:
            return None
        
def sendMassErase(name=None):
    if format == 'bootloader':
        msg = bytearray(b'\x15')
        resp = sendMessage(msg, 1)
        if resp == b'\x3B\x00':
            return True
        else:
            return False
    elif format == 'json' and name is not None:
        msg = f'delfile fw/{name}\r\n'
        resp = sendMessage(msg, 2)
        if resp is not None and resp.get('command') == msg[:-2] and resp.get('result') == 'OK':
            return True
        else:
            print(f"* resp:{resp}")
            return False
    return False

def sendDataBlock(addr, data, name=None):
    if format == 'bootloader':
        msg = bytearray(b'\x10')
        msg.append((addr >> 0) & 0xFF)
        msg.append((addr >> 8) & 0xFF)
        msg.append((addr >> 16) & 0xFF)
        msg += data
        resp = sendMessage(msg, 1)
        #print(f'sendDataBlock {resp} (size:{4+len(data)})')
        if resp == b'\x3B\x00':
            return True
        else:
            return False
    elif format == 'json':
        if name is None:
            return False
        data_encoded = base64.b64encode(data).decode('ascii')
        msg = f"savefile fw/{name} {addr} {data_encoded}\r\n"
        resp = sendMessage(msg, 5)
        if resp is None:
            print(f"\n  Sending data block failed (no response)", file=sys.stderr)
            return False
        elif resp.get('command') != msg[:-2]:
            print(f"\n  Sending data block failed (data mismatch)", file=sys.stderr)
            return False
        elif resp.get('result') != 'OK':
            raise Exception(f"Sending data block failed ({resp.get('result')})")
        return True
    return False

def sendCRCCheck(addr, length):
    msg = bytearray(b'\x16')
    msg.append((addr >> 0) & 0xFF)
    msg.append((addr >> 8) & 0xFF)
    msg.append((addr >> 16) & 0xFF)
    msg.append((length >> 0) & 0xFF)
    msg.append((length >> 8) & 0xFF)
    msg.append((length >> 16) & 0xFF)
    resp = sendMessage(msg, 10)
    #print(f'sendCRCCheck {resp}')
    if resp is not None and len(resp) == 3 and resp[0] == 0x3A:
        return resp[1] + (resp[2] << 8)
    else:
        return None

def sendMD5Check(name):
    msg = f"md5 fw/{name}\r\n"
    resp = sendMessage(msg, 10)
    if resp is None:
        print("* MD5 no response")
        return None
    elif resp.get('result') != 'OK' or resp.get('command') != msg[:-2]:
        print(f"* MD5 response failed: {resp}")
        return None
    else:
        return resp.get('md5')

def sendReset(eui=None, name=None):
    if format == 'bootloader':
        msg = bytearray(b'\x17')
        if eui is not None:
            msg += eui
        resp = sendMessage(msg, 3)
        #print('sendReset<', ' '.join("%02x" % b for b in resp))
        if resp == b'\x3B\x00':
            return True
        else:
            return False
    elif format == 'json':
        if eui is not None:
            msg = f'set deveui {eui.hex()}\r\n'
            resp = sendMessage(msg, 3)
            result = resp.get('result') if resp is not None else 'no response'
            if result != 'OK':
                print(f"  Setting with the New EUI-64 failed ({result})", file=sys.stderr)
                return False

        if name is None:
            msg = f"reboot\r\n"
        else:
            msg = f"fwupdate {name}\r\n"
        resp = sendMessage(msg, 20)
        result = resp.get('result') if resp is not None else 'no response'
        if result != 'OK':
            print(f"  Invoking reboot failed ({result})", file=sys.stderr)
            return False
        return True
    return False

def main():
    parser = argparse.ArgumentParser(description=f"Nol.ja flasher for boards supported by Nol.A version {__version__}")
    parser.add_argument('serial', nargs='?', help='A serial port connected with the board to be flashed (e.g., /dev/ttyUSB0, COM3, ...)')
    parser.add_argument('--flash', nargs=1, help=r'A binary file to flash (e.g., output.bin, ./build/test.bin, C:\Temp\hello.bin)', metavar='file')
    parser.add_argument('--region', nargs=1, help='A region name where the file is flashed on (e.g., main, bootloader, model, ...)', metavar='region')
    parser.add_argument('--eui', nargs=1, help='Set the new EUI-64. The EUI-64 must be a 64-bit hexadecimal string. (e.g., 0011223344556677)', metavar='EUI-64')
    args = parser.parse_args()

    if args.serial is None:
        print('* A serial port must be specified.', file=sys.stderr)
        parser.print_help()
        return 1
    
    new_eui = None
    if args.eui is not None:
        try:
            new_eui = bytes.fromhex(args.eui[0])
        except ValueError:
            print('* Invalid EUI-64.', file=sys.stderr)
            return 1
        if len(new_eui) != 8:
            print('* Invalid EUI-64.', file=sys.stderr)
            return 1

    image = None
    if args.flash is not None:
        try:
            if args.flash[0] == '-':
                image = sys.stdin.buffer.read()
            else:
                with open(args.flash[0], 'rb') as firmware:
                    image = firmware.read()
        except OSError as e:
            print(f'* Cannot read firmware: {e}', file=sys.stderr)
            return 1
        if not image:
            print('* Firmware image is empty.', file=sys.stderr)
            return 1

    global ser
    
    try:
        ser = serial.Serial(port=args.serial,
                            baudrate=115200,
                            parity=serial.PARITY_NONE,
                            stopbits=serial.STOPBITS_ONE,
                            bytesize=serial.EIGHTBITS,
                            timeout=2)
    except serial.SerialException as e:
        print(f'* Cannot open port: {e}', file=sys.stderr)
        parser.print_help()
        return 1

    try:
        return run_session(image, new_eui, args.region)
    finally:
        ser.close()


def run_session(image, new_eui, region):
    global format
    global password
    format = 'bootloader'
    password = ''
    name = None

    eui = sendGetEui64()
    if eui == None:
        format = 'json'
        prev_password = password
        eui = sendGetEui64()
        if eui == None:
            if prev_password != password:
                eui = sendGetEui64() # try again with password
                if eui == None:
                    print("* Getting EUI-64 failed", file=sys.stderr)
                    return 2
            else:
                print("* Getting EUI-64 failed", file=sys.stderr)
                return 2
        else:
            print("* 'JSON' format detected")
    
    print(f"* EUI-64: {eui[0]:02X}-{eui[1]:02X}-{eui[2]:02X}-{eui[3]:02X}-{eui[4]:02X}-{eui[5]:02X}-{eui[6]:02X}-{eui[7]:02X}")

    if image is not None:
        if format == 'bootloader':
            if len(image) > 0xFFFFFF:
                print('* Firmware image exceeds the bootloader protocol size limit.', file=sys.stderr)
                return 1
            blocksize = 256
            print('* Mass erasing...')
            if sendMassErase() == False:
                print(" Mass erase failed", file=sys.stderr)
                return 3
            print("  Mass erase done")
        elif format == 'json':
            blocksize = 150
            num_fail = 0
            num_continuous_success = 0
            
            if region is not None:
                name = region[0]
            else:
                print(f"* The region name must be specified by using the '--region' option for the target.")
                return 1

            if sendMassErase(name) == False:
                print(" Delete existing file failed", file=sys.stderr)
                return 3

            md5 = hashlib.md5()

        addr = 0
        time_start = time.monotonic()

        while addr < len(image):
            block = image[addr : min(addr+blocksize, len(image))]

            elapsed = time.monotonic() - time_start
            speed = addr / elapsed if elapsed > 0 else 0
            progress = f'\r* Flashing: {addr * 100. / len(image):.2f} % ({addr} / {len(image)}, {speed:.2f} B/s, block size: {blocksize}'
            if format == 'json':
                retry_threshold = 2 ** num_fail
                progress += f', thr:{retry_threshold}, #s:{num_continuous_success}'
            progress += ')'
            print(progress, end='', flush=True)

            if sendDataBlock(addr, block, name) == False:
                if format == 'json':
                    num_fail += 1
                    num_continuous_success = 0
                    if blocksize > 10:
                        blocksize -= 1
                    continue
                else:
                    print('* Communication Error', file=sys.stderr)
                    return 4
            else:
                if format == 'json':
                    md5.update(block)
                    num_continuous_success += 1
                    if retry_threshold < num_continuous_success:
                        blocksize += 1

            addr += len(block)

            print('\r' + ' ' * (len(progress) - 1), end='\r')

        print(f'\n  Flashing done ({time.monotonic() - time_start:.2f} seconds)')

        if format == 'bootloader':
            devCrc = sendCRCCheck(0, len(image))
            myCrc = binascii.crc_hqx(image, 0xFFFF)

            if devCrc is None:
                print('* No valid device CRC response.', file=sys.stderr)
                return 5
            if myCrc != devCrc:
                print('* Integrity check failed.', file=sys.stderr)
                print('  CRC:0x%04x expected, but 0x%04x' % (myCrc, devCrc), file=sys.stderr)
                return 5

            print('* Integrity check passed.')
        elif format == 'json':
            devMD5 = sendMD5Check(name)
            myMD5 = md5.hexdigest()
            if devMD5 != myMD5:
                print('* Integrity check failed.', file=sys.stderr)
                print(f'  MD5:{myMD5} expected, but {devMD5}')
                return 5

            print('* Integrity check passed.')

    if image is not None or new_eui is not None:
        if new_eui == None:
            print('* Resetting...')
        else:
            print(f'* Resetting with new EUI-64 {new_eui[0]:02X}-{new_eui[1]:02X}-{new_eui[2]:02X}-{new_eui[3]:02X}-{new_eui[4]:02X}-{new_eui[5]:02X}-{new_eui[6]:02X}-{new_eui[7]:02X} ...')

        if sendReset(new_eui, name):
            print('  Reset done')
        else:
            print('  Reset error', file=sys.stderr)
            return 6
            
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

