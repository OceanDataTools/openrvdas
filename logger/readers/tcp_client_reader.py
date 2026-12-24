#!/usr/bin/env python3
"""Read records from a TCP server that OpenRVDAS connects out to.

Serial-to-Ethernet terminal servers (Moxa NPort, Digi and the like) are often
set up as TCP servers: an instrument's data is available to any client allowed
to connect to host:port. TCPReader listens for incoming connections instead,
so it can't read from them; TCPClientReader connects out, splits the stream
into records at eol, and reconnects indefinitely when the connection fails
(#743).

Written by Jon C. Meyer (HPWREN), who contributed it to OpenRVDAS; adapted to
match the other readers' eol and encoding handling.
"""

import logging
import math
import socket
import threading

from logger.readers.reader import Reader  # noqa: E402

# TCP keepalive timers: probe a connection after this many seconds without
# traffic, every KEEPALIVE_INTERVAL seconds, and give up after KEEPALIVE_COUNT
# unanswered probes. The peer's network stack answers the probes whether or
# not the instrument is sending, so a quiet but healthy connection survives,
# while a terminal server that went away without closing the connection is
# noticed in about KEEPALIVE_IDLE + KEEPALIVE_INTERVAL * KEEPALIVE_COUNT
# seconds rather than the system default of two hours or more.
KEEPALIVE_IDLE = 60
KEEPALIVE_INTERVAL = 10
KEEPALIVE_COUNT = 3


class TCPClientReader(Reader):
    """Connect out to a TCP server and read the records it sends.

    Sample config, for an instrument behind a Moxa NPort in TCP server mode:
    ```
      readers:
        class: TCPClientReader
        kwargs:
          host: 172.16.160.147
          port: 2101
          eol: '\\r\\n'
    ```
    read() blocks through outages, reconnecting every reconnect_delay seconds,
    and returns None only once close() has been called. close() may be called
    from another thread. One thread should call read() on a given instance.
    """

    def __init__(self, host, port, eol='\n', connect_timeout=10,
                 idle_timeout=None, reconnect_delay=5, max_record_bytes=65536,
                 encoding='utf-8', encoding_errors='ignore', allow_empty=False,
                 **kwargs):
        """
        ```
        host              Name or address of the TCP server to connect to.

        port              Its port.

        eol               What separates records, e.g. '\\r\\n'. Either the
                          characters themselves or an escaped string such as
                          '\\r\\n' in single quotes in YAML, or on the command
                          line, as for SerialReader, TCPReader and UDPReader.
                          May also be bytes.

        connect_timeout   Seconds to wait for a connection to be accepted.
                          (Looking up a host name may take longer on some
                          systems.)

        idle_timeout      If set, drop the connection and reconnect after this
                          many seconds without receiving any bytes, for devices
                          that only resume sending on a new connection. Off by
                          default: TCP keepalive already notices a server that
                          has gone away, without disturbing a slow but healthy
                          instrument.

        reconnect_delay   Seconds to wait before reconnecting after a failure.

        max_record_bytes  The largest record to accept, not counting eol. A
                          longer one is treated as a failure: the connection
                          is dropped and reopened, discarding what was
                          buffered.

        encoding          Encoding to decode records with, or None to return
                          them as bytes.

        encoding_errors   How to handle bytes that don't decode: 'ignore' (the
                          default, as for the other readers), or 'strict', in
                          which case an undecodable record is logged and
                          dropped.

        allow_empty       If True, return empty records (two eols in a row);
                          by default they're skipped.
        ```
        """
        super().__init__(encoding=encoding, encoding_errors=encoding_errors, **kwargs)
        if not isinstance(host, str) or not host:
            raise ValueError('TCPClientReader host must be a nonempty string')
        self.host, self.port = host, int(port)
        if not 1 <= self.port <= 65535:
            raise ValueError('TCPClientReader port must be between 1 and 65535')

        # eol is matched against the raw bytes from recv(), so it has to be
        # bytes whatever the encoding
        if isinstance(eol, str):
            eol = self._unescape_str(eol).encode(self.encoding or 'utf-8')
        if not isinstance(eol, bytes) or not eol:
            raise ValueError('TCPClientReader eol must be nonempty text or bytes')
        self.eol = eol

        for name, value in (('connect_timeout', connect_timeout),
                            ('reconnect_delay', reconnect_delay),
                            ('idle_timeout', idle_timeout)):
            if name == 'idle_timeout' and value is None:
                continue
            if not math.isfinite(float(value)) or float(value) <= 0:
                raise ValueError(f'TCPClientReader {name} must be finite and positive')
        self.connect_timeout = float(connect_timeout)
        self.idle_timeout = None if idle_timeout is None else float(idle_timeout)
        self.reconnect_delay = float(reconnect_delay)
        self.max_record_bytes = int(max_record_bytes)
        if self.max_record_bytes <= 0:
            raise ValueError('TCPClientReader max_record_bytes must be positive')
        self.allow_empty = allow_empty

        self._socket = None
        self._buffer = bytearray()
        self._closed = threading.Event()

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
        """Permanently stop this reader and release its connection. A read()
        blocked in another thread returns None."""
        self._closed.set()
        self._disconnect()
        super().close()  # our mirror_to writer, if any (#786)

    ############################
    def read(self):
        """Return the next record, or None once close() has been called."""
        try:
            return self._read_record()
        except BaseException:
            # Includes Ctrl-C: never leave the device connection open on exit
            self.close()
            raise

    ############################
    def _read_record(self):
        # The work is here rather than in read(), which mirror_to wraps: see
        # BaseModule.
        while not self._closed.is_set():
            try:
                if self._socket is None:
                    self._buffer.clear()
                    sock = socket.create_connection(
                        (self.host, self.port), timeout=self.connect_timeout)
                    self._socket = sock
                    if self._closed.is_set():
                        self._disconnect()
                        break
                    sock.settimeout(self.idle_timeout)
                    self._set_keepalive(sock)
                    logging.info('TCPClientReader connected to %s:%s', self.host, self.port)

                end = self._buffer.find(self.eol)
                if end >= 0:
                    if end > self.max_record_bytes:
                        raise OSError('record exceeds max_record_bytes')
                    record = bytes(self._buffer[:end])
                    del self._buffer[:end + len(self.eol)]
                    if not record and not self.allow_empty:
                        continue
                    if not self.encoding:
                        return record
                    try:
                        return record.decode(self.encoding, self.encoding_errors)
                    except UnicodeDecodeError:
                        logging.warning('TCPClientReader %s:%s dropped undecodable record',
                                        self.host, self.port)
                        continue

                # Leave room for a partial eol right after a maximum-size record
                capacity = self.max_record_bytes + len(self.eol) - len(self._buffer)
                if capacity <= 0:
                    raise OSError('record exceeds max_record_bytes')
                sock = self._socket
                if sock is None:  # close() from another thread
                    break
                chunk = sock.recv(min(4096, capacity))
                if not chunk:
                    raise OSError('peer closed connection')
                self._buffer.extend(chunk)
            except OSError as exc:
                self._disconnect()
                self._buffer.clear()
                if self._closed.is_set():
                    break
                logging.warning('TCPClientReader %s:%s: %s; retrying in %ss',
                                self.host, self.port, exc, self.reconnect_delay)
                self._closed.wait(self.reconnect_delay)
        return None
