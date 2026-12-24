#!/usr/bin/env python3
"""Tests for TCPClientReader (#743), against a local TCP server that plays a
scripted session for each connection it accepts."""

import logging
import socket
import threading
import time
import unittest

from logger.listener.listen import ListenerFromLoggerConfig
from logger.readers.tcp_client_reader import TCPClientReader
from logger.writers.writer import Writer


class ScriptedServer:
    """Listen on a free local port. For each connection accepted, run the
    next session: a callable given the connected socket. When a session
    returns, the connection is closed."""

    def __init__(self, *sessions):
        self.sessions = list(sessions)
        self.accepted = 0
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.port = self.listener.getsockname()[1]
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        # Each connection gets its own thread, as with a real terminal server,
        # so a reconnection is accepted at once even while an earlier session
        # is still holding its connection open.
        self.listener.settimeout(0.1)
        while not self.done.is_set() and self.sessions:
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            self.accepted += 1
            threading.Thread(target=self._run, args=(self.sessions.pop(0), conn),
                             daemon=True).start()

    @staticmethod
    def _run(session, conn):
        try:
            session(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self):
        self.done.set()
        self.thread.join(2)
        self.listener.close()


def send(*chunks, pause=0.0, hold=0.0):
    """A session that sends each chunk, pausing between them, then keeps the
    connection open for hold seconds."""
    def session(conn):
        for chunk in chunks:
            conn.sendall(chunk)
            time.sleep(pause)
        time.sleep(hold)
    return session


class ListWriter(Writer):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.records = []

    def write(self, record):
        self.records.append(record)


class TestTCPClientReader(unittest.TestCase):
    def setUp(self):
        self.readers, self.servers = [], []

    def tearDown(self):
        for reader in self.readers:
            reader.close()
        for server in self.servers:
            server.stop()

    def server(self, *sessions):
        server = ScriptedServer(*sessions)
        self.servers.append(server)
        return server

    def reader(self, server, **kwargs):
        kwargs.setdefault('reconnect_delay', 0.1)
        reader = TCPClientReader(host='127.0.0.1', port=server.port, **kwargs)
        self.readers.append(reader)
        return reader

    def read_n(self, reader, n):
        return [reader.read() for _ in range(n)]

    ############################
    def test_records_split_at_eol(self):
        """Including a record, and an eol, split across recv() calls."""
        server = self.server(send(b'one\r\ntw', b'o\r', b'\nthree\r\n', pause=0.05, hold=1))
        reader = self.reader(server, eol='\r\n')
        self.assertEqual(self.read_n(reader, 3), ['one', 'two', 'three'])

    def test_escaped_eol(self):
        """eol as an escaped string, as from single-quoted YAML or the command
        line, works like the characters themselves; so does bytes."""
        for eol in ('\\r\\n', '\r\n', b'\r\n'):
            with self.subTest(eol=eol):
                server = self.server(send(b'a\r\nb\r\n', hold=1))
                reader = self.reader(server, eol=eol)
                self.assertEqual(self.read_n(reader, 2), ['a', 'b'])

    def test_empty_records(self):
        server = self.server(send(b'a\n\nb\n', hold=1))
        self.assertEqual(self.read_n(self.reader(server), 2), ['a', 'b'])
        server = self.server(send(b'a\n\nb\n', hold=1))
        self.assertEqual(self.read_n(self.reader(server, allow_empty=True), 3), ['a', '', 'b'])

    def test_reconnects_after_server_closes(self):
        server = self.server(send(b'first\n'), send(b'second\n', hold=1))
        with self.assertLogs(level=logging.WARNING) as logs:
            records = self.read_n(self.reader(server), 2)
        self.assertEqual(records, ['first', 'second'])
        self.assertEqual(server.accepted, 2)
        self.assertIn('peer closed connection', logs.output[0])

    def test_idle_timeout(self):
        """With idle_timeout, a connection that goes quiet is dropped and
        reopened; without it (the default), it's left alone."""
        server = self.server(send(hold=1), send(b'after reconnect\n', hold=1))
        with self.assertLogs(level=logging.WARNING):
            record = self.reader(server, idle_timeout=0.3).read()
        self.assertEqual(record, 'after reconnect')
        self.assertEqual(server.accepted, 2)

        def quiet_then_send(conn):
            time.sleep(0.6)
            conn.sendall(b'late\n')
            time.sleep(1)
        server = self.server(quiet_then_send)
        self.assertEqual(self.reader(server).read(), 'late')
        self.assertEqual(server.accepted, 1)

    def test_max_record_bytes(self):
        """An over-long record drops the connection; the next one works."""
        server = self.server(send(b'x' * 20 + b'\n', hold=1), send(b'ok\n', hold=1))
        with self.assertLogs(level=logging.WARNING) as logs:
            record = self.reader(server, max_record_bytes=10).read()
        self.assertEqual(record, 'ok')
        self.assertIn('max_record_bytes', logs.output[0])
        # Exactly the maximum is fine
        server = self.server(send(b'y' * 10 + b'\n', hold=1))
        self.assertEqual(self.reader(server, max_record_bytes=10).read(), 'y' * 10)

    def test_close_from_another_thread(self):
        """close() ends a read() that's blocked waiting for data."""
        server = self.server(send(hold=5))
        reader = self.reader(server)
        result = {}
        thread = threading.Thread(target=lambda: result.update(record=reader.read()))
        thread.start()
        time.sleep(0.3)
        start = time.time()
        reader.close()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(result['record'])
        self.assertLess(time.time() - start, 1)

    def test_undecodable_bytes(self):
        bad = b'ok\xff\xfe\n'
        server = self.server(send(bad + b'next\n', hold=1))
        self.assertEqual(self.read_n(self.reader(server), 2), ['ok', 'next'])  # 'ignore'
        server = self.server(send(bad + b'next\n', hold=1))
        with self.assertLogs(level=logging.WARNING) as logs:
            record = self.reader(server, encoding_errors='strict').read()
        self.assertEqual(record, 'next')
        self.assertIn('undecodable', logs.output[0])

    def test_bytes_mode(self):
        server = self.server(send(b'\x01\x02;\x03;', hold=1))
        self.assertEqual(self.read_n(self.reader(server, eol=b';', encoding=None), 2),
                         [b'\x01\x02', b'\x03'])

    def test_keepalive(self):
        server = self.server(send(b'a\n', hold=1))
        reader = self.reader(server)
        reader.read()
        sock = reader._socket
        self.assertTrue(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE))
        if hasattr(socket, 'TCP_KEEPINTVL'):
            self.assertEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL), 10)

    def test_bad_arguments(self):
        for kwargs in ({'host': ''}, {'port': 0}, {'port': 70000}, {'eol': ''},
                       {'connect_timeout': 0}, {'reconnect_delay': -1},
                       {'idle_timeout': float('nan')}, {'max_record_bytes': 0}):
            with self.subTest(kwargs=kwargs):
                args = {'host': '127.0.0.1', 'port': 2101}
                args.update(kwargs)
                with self.assertRaises(ValueError):
                    TCPClientReader(**args)

    def test_from_config_with_mirror_to(self):
        """By bare class name in a config, and with a mirror_to, which sees
        each record and is closed with the reader."""
        server = self.server(send(b'm1\nm2\n', hold=1))
        config = {
            'readers': {'class': 'TCPClientReader',
                        'kwargs': {'host': '127.0.0.1', 'port': server.port},
                        'mirror_to': {'class': 'ListWriter',
                                      'module': 'test.logger.readers.test_tcp_client_reader'}},
            'writers': {'class': 'TextFileWriter', 'kwargs': {'filename': '/dev/null'}},
        }
        listener = ListenerFromLoggerConfig(config=config)
        reader = listener.reader.readers[0]
        self.readers.append(reader)
        self.assertIsInstance(reader, TCPClientReader)
        self.assertEqual(type(reader.mirror_to).__name__, 'ListWriter')
        self.assertEqual(self.read_n(reader, 2), ['m1', 'm2'])
        reader.close()  # delivers what's queued for the mirror (#786)
        self.assertEqual(reader.mirror_to.records, ['m1', 'm2'])


if __name__ == '__main__':
    unittest.main()
