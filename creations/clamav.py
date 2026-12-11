import ipaddress
import socket
import struct

from django.conf import settings


class ClamAVError(Exception):
    pass


class ClamAVScanner:
    def __init__(self):
        self.host = settings.CLAMD_HOST
        self.port = settings.CLAMD_PORT
        self.unix_socket = settings.CLAMD_UNIX_SOCKET
        self.timeout = settings.CLAMD_TIMEOUT

    def scan(self, file_object):
        if self.unix_socket:
            if not hasattr(socket, 'AF_UNIX'):
                raise ClamAVError('Unix-domain sockets are unavailable on this platform.')
            family = socket.AF_UNIX
            address = self.unix_socket
        else:
            try:
                address_ip = ipaddress.ip_address(self.host)
            except ValueError as exc:
                raise ClamAVError('ClamAV TCP connections must use a loopback IP address.') from exc
            if not address_ip.is_loopback:
                raise ClamAVError('ClamAV TCP connections must use a loopback IP address.')
            family = socket.AF_INET
            address = (self.host, self.port)

        try:
            with socket.socket(family, socket.SOCK_STREAM) as connection:
                connection.settimeout(self.timeout)
                connection.connect(address)
                connection.sendall(b'zINSTREAM\x00')
                file_object.seek(0)
                while True:
                    chunk = file_object.read(64 * 1024)
                    if not chunk:
                        break
                    connection.sendall(struct.pack('!I', len(chunk)))
                    connection.sendall(chunk)
                connection.sendall(struct.pack('!I', 0))
                response = self._read_response(connection)
        except (OSError, socket.timeout) as exc:
            raise ClamAVError('ClamAV could not complete the scan.') from exc
        finally:
            if hasattr(file_object, 'seek'):
                file_object.seek(0)

        if response.endswith(' OK'):
            return True
        if response.endswith(' FOUND'):
            return False
        raise ClamAVError('ClamAV returned an unsuccessful scan response.')

    @staticmethod
    def _read_response(connection):
        response = bytearray()
        while len(response) <= 4096:
            chunk = connection.recv(1024)
            if not chunk:
                break
            response.extend(chunk)
            if b'\x00' in chunk or b'\n' in chunk:
                break
        if not response or len(response) > 4096:
            raise ClamAVError('ClamAV returned an invalid response.')
        try:
            return bytes(response).rstrip(b'\x00\r\n').decode('ascii')
        except UnicodeDecodeError as exc:
            raise ClamAVError('ClamAV returned an invalid response.') from exc
