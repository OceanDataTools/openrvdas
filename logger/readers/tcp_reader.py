#!/usr/bin/env python3
"""Read records from a TCP connection, either by listening for one or by
connecting out to a TCP server.

Connecting out serves instruments behind serial-to-Ethernet terminal servers
(Moxa NPort, Digi and the like) set up as TCP servers, where the data is
available to any client allowed to connect to host:port (#743).

The connection handling and record framing are based on a TCPClientReader
written and contributed by Jon C. Meyer (HPWREN).
"""

import logging
import math
import socket
import threading

from logger.readers.reader import Reader  # noqa: E402

# The most bytes asked of each recv() call
READ_BUFFER_SIZE = 4096

# How often a listening reader checks, while waiting for a connection, whether
# close() has been called
ACCEPT_POLL_SECONDS = 0.5

# TCP keepalive timers: probe a connection after this many seconds without
# traffic, every KEEPALIVE_INTERVAL seconds, and give up after KEEPALIVE_COUNT
# unanswered probes. The peer's network stack answers the probes whether or
# not anything is being sent, so a quiet but healthy connection survives,
# while a peer that went away without closing the connection is noticed in
# about KEEPALIVE_IDLE + KEEPALIVE_INTERVAL * KEEPALIVE_COUNT seconds rather
# than the system default of two hours or more.
KEEPALIVE_IDLE = 60
KEEPALIVE_INTERVAL = 10
KEEPALIVE_COUNT = 3


class TCPReader(Reader):
    """Read records from a TCP connection.

    Give `destination` to connect out to a TCP server, e.g. a terminal server:
    ```
      readers:
        class: TCPReader
        kwargs:
          destination: 172.16.160.147
          port: 2101
          eol: '\\r\\n'
    ```
    Or leave it out to listen for a connection on `port` (on `interface`, or
    all interfaces):
    ```
      readers:
        class: TCPReader
        kwargs:
          port: 6224
          eol: '\\n'
    ```
    Either way, read() blocks through outages: a connecting reader reconnects
    every reconnect_delay seconds, and a listening one waits for the next
    connection. It returns None only once close() has been called, which may
    be done from another thread. One thread should call read() on a given
    instance.
    """
    # The web UI's Test Connection page may build this reader from a
    # request: see connection_test_allowed() in logger/listener/listen.py
    TEST_CONNECTION_OK = True

    def __init__(self, interface=None, port=None, eol=None,
                 reuseaddr=None, reuseport=None, destination=None,
                 connect_timeout=None, reconnect_delay=5, idle_timeout=None,
                 max_record_bytes=65536, allow_empty=False,
                 encoding='utf-8', encoding_errors='ignore', **kwargs):
        """
        ```
        interface         Listening: IP address, or resolvable name, of the
                          interface to listen on. None or '' listens on all.

        port              The port to listen on, or to connect to. Required.

        eol               What separates records, e.g. '\\r\\n': the characters
                          themselves, an escaped string (single-quoted in
                          YAML, or on the command line), or bytes. If None,
                          each read() returns whatever has arrived.

        reuseaddr         Listening: set SO_REUSEADDR on the socket (default
                          True), so leftover TIME_WAIT sockets don't stop it
                          starting.

        reuseport         Listening: set SO_REUSEPORT on the socket (default
                          False). If you don't know you need it, don't.

        destination       Connecting: name or address of the TCP server to
                          connect out to. Give this or interface, not both.

        connect_timeout   Connecting: seconds to wait for a connection to be
                          accepted (default 10). Looking up a host name may
                          take longer on some systems.

        reconnect_delay   Seconds to wait before trying again after a failure
                          to connect or accept.

        idle_timeout      If set, drop the connection after this many seconds
                          without receiving any bytes, and reconnect (or wait
                          for a new connection): for devices that only resume
                          sending on a new connection. Off by default, since
                          TCP keepalive already notices a peer that has gone
                          away, without disturbing a slow but healthy one.

        max_record_bytes  The largest record to accept, not counting eol. A
                          longer one is treated as a failure: the connection
                          is dropped, discarding what was buffered.

        encoding          Encoding to decode records with, or None to return
                          them as bytes.

        encoding_errors   How to handle bytes that don't decode: 'ignore' (the
                          default), or 'strict', in which case an undecodable
                          record is logged and dropped.

        allow_empty       If True, return empty records (two eols in a row);
                          by default they're skipped.
        ```
        """
        super().__init__(encoding=encoding, encoding_errors=encoding_errors, **kwargs)

        # NOTE: port has a default only so that interface, which is optional,
        #       can come first, as for the other network readers and writers.
        if not port:
            raise TypeError('TCPReader: must specify `port`')
        self.port = int(port)
        if not 1 <= self.port <= 65535:
            raise ValueError('TCPReader port must be between 1 and 65535')

        self.connecting = destination is not None
        if self.connecting:
            if not isinstance(destination, str) or not destination:
                raise ValueError('TCPReader destination must be a nonempty string')
            if interface:
                raise ValueError('TCPReader: give destination (to connect out) or '
                                 'interface (to listen), not both')
            for name, value in (('reuseaddr', reuseaddr), ('reuseport', reuseport)):
                if value is not None:
                    raise ValueError(f'TCPReader: {name} applies only when listening, '
                                     'not with destination')
            self.destination = destination
        else:
            if connect_timeout is not None:
                raise ValueError('TCPReader: connect_timeout applies only with destination')
            # Resolve once, here
            self.interface = socket.gethostbyname(interface) if interface else ''
        self.reuseaddr = True if reuseaddr is None else reuseaddr
        self.reuseport = bool(reuseport)

        # eol is matched against the raw bytes from recv(), so it has to be
        # bytes whatever the encoding
        if isinstance(eol, str):
            eol = self._unescape_str(eol).encode(self.encoding or 'utf-8')
        if eol is not None and (not isinstance(eol, bytes) or not eol):
            raise ValueError('TCPReader eol must be nonempty text or bytes, or None')
        self.eol = eol

        for name, value in (('connect_timeout', connect_timeout),
                            ('reconnect_delay', reconnect_delay),
                            ('idle_timeout', idle_timeout)):
            if value is None and name != 'reconnect_delay':
                continue
            if not math.isfinite(float(value)) or float(value) <= 0:
                raise ValueError(f'TCPReader {name} must be finite and positive')
        self.connect_timeout = 10.0 if connect_timeout is None else float(connect_timeout)
        self.reconnect_delay = float(reconnect_delay)
        self.idle_timeout = None if idle_timeout is None else float(idle_timeout)
        self.max_record_bytes = int(max_record_bytes)
        if self.max_record_bytes <= 0:
            raise ValueError('TCPReader max_record_bytes must be positive')
        self.allow_empty = allow_empty

        self._socket = None      # the connection records come in on
        self._listener = None    # when listening, the socket we accept from
        self._buffer = bytearray()
        self._closed = threading.Event()
        self.client_addr = None  # when listening, who we're connected to

        # Listen from the start, so a sender can connect as soon as we're
        # constructed, and a port that's in use fails here
        if not self.connecting:
            self._listener = self._open_listener()

    ############################
    def _open_listener(self):
        s = socket.socket(family=socket.AF_INET, type=socket.SOCK_STREAM,
                          proto=socket.IPPROTO_TCP)
        if self.reuseaddr:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
        if self.reuseport:
            try:  # Raspbian doesn't recognize SO_REUSEPORT
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, True)
            except AttributeError:
                logging.warning('Unable to set socket REUSEPORT; may be unsupported.')
        s.bind((self.interface, self.port))
        s.listen()
        s.settimeout(ACCEPT_POLL_SECONDS)
        return s

    ############################
    @staticmethod
    def _set_keepalive(sock):
        """Turn on TCP keepalive with the timers above, where the platform
        lets us set them (the idle timer is TCP_KEEPIDLE on Linux and
        TCP_KEEPALIVE on macOS)."""
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        idle_option = getattr(socket, 'TCP_KEEPIDLE', getattr(socket, 'TCP_KEEPALIVE', None))
        for option, value in ((idle_option, KEEPALIVE_IDLE),
                              (getattr(socket, 'TCP_KEEPINTVL', None), KEEPALIVE_INTERVAL),
                              (getattr(socket, 'TCP_KEEPCNT', None), KEEPALIVE_COUNT)):
            if option is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, option, value)
                except OSError:
                    pass  # keepalive still works, with the system's timers

    ############################
    def _connect(self):
        """Get a connection: connect out, or wait for one to arrive. Return
        it, or None if close() was called meanwhile."""
        if self.connecting:
            sock = socket.create_connection((self.destination, self.port),
                                            timeout=self.connect_timeout)
            where = f'{self.destination}:{self.port}'
        else:
            if self._listener is None:
                self._listener = self._open_listener()
            while True:
                if self._closed.is_set():
                    return None
                try:
                    sock, self.client_addr = self._listener.accept()
                    break
                except socket.timeout:
                    continue
            where = f'{self.client_addr[0]}:{self.client_addr[1]}'
        if self._closed.is_set():
            sock.close()
            return None
        sock.settimeout(self.idle_timeout)
        self._set_keepalive(sock)
        logging.info('TCPReader %s %s', 'connected to' if self.connecting else
                     'accepted a connection from', where)
        return sock

    ############################
    def _disconnect(self):
        sock, self._socket = self._socket, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    ############################
    def close(self):
        """Permanently stop this reader and release its sockets. A read()
        blocked in another thread returns None."""
        self._closed.set()
        self._disconnect()
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        super().close()  # our mirror_to writer, if any (#786)

    ############################
    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    ############################
    def read(self, size=None):
        """Return the next record: up to the next eol, or if size is given, up
        to size bytes, ignoring eol. Return None once close() has been
        called."""
        try:
            return self._read_record(size)
        except BaseException:
            # Includes Ctrl-C: never leave the connection open on exit
            self.close()
            raise

    ############################
    def _take(self, end, skip=0):
        """Remove and return the first end bytes of the buffer, and skip more."""
        record = bytes(self._buffer[:end])
        del self._buffer[:end + skip]
        return record

    ############################
    def _decode(self, record):
        """Return record decoded, or as bytes if there's no encoding; or None
        if it can't be decoded under 'strict' and should be dropped."""
        if not self.encoding:
            return record
        try:
            return record.decode(self.encoding, self.encoding_errors)
        except UnicodeDecodeError:
            logging.warning('TCPReader %s dropped an undecodable record', self._peer())
            return None

    ############################
    def _peer(self):
        if self.connecting:
            return f'{self.destination}:{self.port}'
        return f'on port {self.port}'

    ############################
    def _read_record(self, size=None):
        # The work is here rather than in read(), which mirror_to wraps: see
        # BaseModule.
        while not self._closed.is_set():
            try:
                if self._socket is None:
                    self._buffer.clear()
                    self._socket = self._connect()
                    if self._socket is None:
                        break  # closed meanwhile

                # A record from what's buffered, if there's a whole one
                record = None
                if size:
                    if self._buffer:
                        record = self._take(min(size, len(self._buffer)))
                elif self.eol is None:
                    if self._buffer:
                        record = self._take(len(self._buffer))
                else:
                    end = self._buffer.find(self.eol)
                    if end > self.max_record_bytes:
                        raise OSError('record exceeds max_record_bytes')
                    if end >= 0:
                        record = self._take(end, len(self.eol))
                        if not record and not self.allow_empty:
                            continue
                if record is not None:
                    decoded = self._decode(record)
                    if decoded is None:
                        continue
                    return decoded

                # Otherwise more bytes, leaving room for a partial eol right
                # after a maximum-size record
                capacity = self.max_record_bytes + len(self.eol or b'') - len(self._buffer)
                if capacity <= 0:
                    raise OSError('record exceeds max_record_bytes')
                sock = self._socket
                if sock is None:  # close() from another thread
                    break
                chunk = sock.recv(min(READ_BUFFER_SIZE, size or READ_BUFFER_SIZE, capacity))
                if not chunk:
                    raise ConnectionResetError('peer closed connection')
                self._buffer.extend(chunk)

            except OSError as exc:
                self._disconnect()
                self._buffer.clear()
                if self._closed.is_set():
                    break
                if not self.connecting and isinstance(exc, ConnectionResetError):
                    # A sender going away is normal for a listener: wait for
                    # the next one
                    logging.info('TCPReader %s: %s; waiting for a new connection',
                                 self._peer(), exc)
                    continue
                logging.warning('TCPReader %s: %s; retrying in %ss',
                                self._peer(), exc, self.reconnect_delay)
                self._closed.wait(self.reconnect_delay)
        return None
