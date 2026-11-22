"""One request per TCP connection or UDP datagram."""
import socket
import struct
import time

MAX_TCP_REQUEST = 2 * 1024 * 1024 + 8192
MAX_TCP_RESPONSE = 16 * 1024 * 1024
MAX_DATAGRAM = 60 * 1024
_FRAME = struct.Struct("!I")


class SocketFailure(Exception):
    def __init__(self, message: str, code: str, *, possibly_sent: bool = False):
        super().__init__(message)
        self.code = code
        self.possibly_sent = possibly_sent


def _set_deadline(sock: socket.socket, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("management request timed out")
    sock.settimeout(remaining)


def _receive(sock: socket.socket, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        _set_deadline(sock, deadline)
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("Apps closed the connection before the complete response frame")
        data.extend(chunk)
    return bytes(data)


def ensure_request_size(data: bytes, protocol: str) -> None:
    limit = MAX_TCP_REQUEST if protocol == "tcp" else MAX_DATAGRAM
    if len(data) > limit:
        raise SocketFailure(f"{protocol.upper()} management request exceeds {limit} bytes", "SDK_REQUEST_SIZE")


def exchange(address: tuple, protocol: str, data: bytes, timeout: float) -> bytes:
    tcp = protocol == "tcp"
    ensure_request_size(data, protocol)
    possibly_sent = False
    deadline = time.monotonic() + timeout
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as sock:
            _set_deadline(sock, deadline)
            sock.connect(address)
            _set_deadline(sock, deadline)
            possibly_sent = True
            if tcp:
                sock.sendall(_FRAME.pack(len(data)) + data)
                size, = _FRAME.unpack(_receive(sock, _FRAME.size, deadline))
                if not 0 < size <= MAX_TCP_RESPONSE:
                    raise SocketFailure("Invalid TCP management response length", "SDK_PROTOCOL", possibly_sent=True)
                return _receive(sock, size, deadline)

            sock.send(data)
            _set_deadline(sock, deadline)
            response = sock.recv(65535)
            if not 0 < len(response) <= MAX_DATAGRAM:
                raise SocketFailure("Invalid UDP management response size", "SDK_PROTOCOL", possibly_sent=True)
            return response
    except OSError as error:
        code = "SDK_TIMEOUT" if isinstance(error, (TimeoutError, socket.timeout)) else "SDK_TRANSPORT"
        raise SocketFailure(str(error), code, possibly_sent=possibly_sent) from error
