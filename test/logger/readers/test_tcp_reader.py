#!/usr/bin/env python3

import logging
import signal
import socket
import threading
import time
import unittest

from logger.readers.tcp_reader import TCPReader  # noqa E402
from logger.writers.tcp_writer import TCPWriter  # noqa E402
from logger.writers.writer import Writer  # noqa E402
from logger.listener.listen import ListenerFromLoggerConfig  # noqa E402

SAMPLE_DATA = ['f1 line 1',
               'f1 line 2',
               'f1 line 3 is longer']

BINARY_DATA = [b'\xff\xa1',
               b'\xff\xa2\x42',
               b'\xff\xa3']


class ReaderTimeout(StopIteration):
    """A custom exception we can raise when we hit timeout."""
    pass


################################################################################
class TestTCPReader(unittest.TestCase):
    ############################
    def setUp(self):
        self.time_to_die = False

    ############################
    def tearDown(self):
        self.time_to_die = True

    ############################
    def _handler(self, signum, frame):
        """If timeout fires, raise our custom exception"""
        logging.info("Time's up")
        raise ReaderTimeout

    ############################
    def wonky_writer(self, dest, port, line, eol=None, encoding='utf-8', interval=0.2, delay=0):
        logging.debug('starting wonky writer')
        writer = TCPWriter(destination=dest, port=port, eol=eol, encoding=encoding)
        time.sleep(delay)
        while not self.time_to_die:
            # Suppress stochastic complaints about failure to connect
            current_log_level = logging.getLogger().getEffectiveLevel()
            logging.getLogger().setLevel(logging.CRITICAL)
            writer.write(line)
            logging.getLogger().setLevel(current_log_level)

            time.sleep(interval)

    def test_wonky_disconnect(self):
        dest_ip = '127.0.0.1'
        dest_port = 8010
        eol = '\n'
        line = 'hello there'
        encoding = 'utf-8'
        count = 0

        # Set timeout we can catch if things are taking too long
        signal.signal(signal.SIGALRM, self._handler)
        signal.alarm(5)

        # do the whole thing in a try/catch looking for ReaderTimeout
        try:
            # create the reader
            reader = TCPReader(str(socket.INADDR_ANY), dest_port, eol=eol, encoding=encoding)

            # start the wonky_writer thread
            w_thread = threading.Thread(target=self.wonky_writer, name='wonky_writer',
                                        args=(dest_ip, dest_port, line, eol))
            w_thread.start()

            # read a line (a few lines, actually), teardown, start another
            # reader, read a few lines
            time.sleep(1)
            record = reader.read()
            record_bytes = record.encode(encoding)
            line_bytes = line.encode(encoding)
            logging.info('first reader looking for %s, got %s', line_bytes, record_bytes)
            self.assertEqual(line, record)
            count += 1

            logging.info("deleting initial reader")
            del reader
            time.sleep(2)

            logging.info("creating 2nd reader")
            reader = TCPReader(str(socket.INADDR_ANY), dest_port, eol=eol, encoding=encoding)

            while True:
                record = reader.read()
                line_bytes = line.encode(encoding)
                record_bytes = record.encode(encoding)
                logging.info('2nd reader looking for %s, got %s', line_bytes, record_bytes)
                self.assertEqual(line, record)
                count += 1

        except ReaderTimeout:
            passing = 6
            self.assertTrue(count >= passing,
                            'Failed to receive at least %d records (received %d)'
                            % (passing, count))
        signal.alarm(0)

        logging.info('received %d records', count)
        self.time_to_die = True
        w_thread.join()

    ############################
    def do_the_test(self, dest_ip=None, dest_port=None, eol=None,
                    encoding='utf-8', sample_data=SAMPLE_DATA, alarm_timeout=3):
        # Set timeout we can catch if things are taking too long
        signal.signal(signal.SIGALRM, self._handler)
        signal.alarm(alarm_timeout)

        # do the whole thing in a try/catch looking for ReaderTimeout
        try:
            # create the reader
            reader = TCPReader(str(socket.INADDR_ANY), dest_port, eol=eol, encoding=encoding)

            # create the writer and pump all our data into the socket in one big blob
            writer = TCPWriter(dest_ip, dest_port, eol=eol, encoding=encoding)
            for line in sample_data:
                writer.write(line)

            # now make sure our reader can pluck the individual records out of the stream
            for line in sample_data:
                if eol:
                    # if `eol`, the reader can detect individual messages for us
                    record = reader.read()
                else:
                    # otherwise it's up to us to know how much to read out of
                    # the stream
                    record = reader.read(len(line))
                # encode line and record, if needed, so we get nice consistent
                # b'whatever\n' output
                if encoding:
                    line_bytes = line.encode(encoding)
                    record_bytes = record.encode(encoding)
                else:
                    line_bytes = line
                    record_bytes = record
                logging.info('looking for %s, got %s', line_bytes, record_bytes)
                self.assertEqual(line, record)
        except ReaderTimeout:
            self.assertTrue(False, 'NetworkReader timed out in test - is port '
                            '%s open?' % dest_port)
        signal.alarm(0)

    ############################
    def test_text_by_size(self):
        kwargs = {'dest_ip': '127.0.0.1',
                  'dest_port': 8001,
                  'eol': None}
        self.do_the_test(**kwargs)

    ############################
    def test_text_by_eol(self):
        kwargs = {'dest_ip': '127.0.0.1',
                  'dest_port': 8002,
                  'eol': '\r\n'}
        self.do_the_test(**kwargs)

    ############################
    def test_text_with_crazy_eol(self):
        kwargs = {'dest_ip': '127.0.0.1',
                  'dest_port': 8003,
                  'eol': 'FOO\\r\\n'}
        self.do_the_test(**kwargs)

    ############################
    def test_binary(self):
        kwargs = {'dest_ip': '127.0.0.1',
                  'dest_port': 8004,
                  'eol': b'\xffFOO\xff',
                  'encoding': '',
                  'sample_data': BINARY_DATA}
        self.do_the_test(**kwargs)


################################################################################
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


class TestTCPReaderConnecting(unittest.TestCase):
    """Connecting out to a TCP server, e.g. a terminal server (#743)."""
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
        kwargs.setdefault('eol', '\n')
        reader = TCPReader(destination='127.0.0.1', port=server.port, **kwargs)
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
        for kwargs in ({'destination': ''}, {'port': 70000}, {'eol': ''},
                       {'connect_timeout': 0}, {'reconnect_delay': -1},
                       {'idle_timeout': float('nan')}, {'max_record_bytes': 0},
                       # options that belong to the other mode
                       {'interface': '127.0.0.1'}, {'reuseaddr': True},
                       {'reuseport': False}):
            with self.subTest(kwargs=kwargs):
                args = {'destination': '127.0.0.1', 'port': 2101}
                args.update(kwargs)
                with self.assertRaises(ValueError):
                    TCPReader(**args)

    def test_from_config_with_mirror_to(self):
        """By bare class name in a config, and with a mirror_to, which sees
        each record and is closed with the reader."""
        server = self.server(send(b'm1\nm2\n', hold=1))
        config = {
            'readers': {'class': 'TCPReader',
                        'kwargs': {'destination': '127.0.0.1', 'port': server.port,
                                   'eol': '\n'},
                        'mirror_to': {'class': 'ListWriter',
                                      'module': 'test.logger.readers.test_tcp_reader'}},
            'writers': {'class': 'TextFileWriter', 'kwargs': {'filename': '/dev/null'}},
        }
        listener = ListenerFromLoggerConfig(config=config)
        reader = listener.reader.readers[0]
        self.readers.append(reader)
        self.assertIsInstance(reader, TCPReader)
        self.assertEqual(type(reader.mirror_to).__name__, 'ListWriter')
        self.assertEqual(self.read_n(reader, 2), ['m1', 'm2'])
        reader.close()  # delivers what's queued for the mirror (#786)
        self.assertEqual(reader.mirror_to.records, ['m1', 'm2'])


def free_port():
    """A local port nothing is listening on, for a listening reader."""
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def connect_and_send(port, *chunks, hold=0.0):
    """Connect to a listening reader, send each chunk, wait, and close."""
    with socket.create_connection(('127.0.0.1', port), timeout=5) as s:
        for chunk in chunks:
            s.sendall(chunk)
        time.sleep(hold)


class TestTCPReaderListening(unittest.TestCase):
    """Listening for a connection: behaviour the shared read loop changed."""

    def setUp(self):
        self.port = free_port()
        self.reader = TCPReader(interface='127.0.0.1', port=self.port, eol='\n')

    def tearDown(self):
        self.reader.close()

    def send_later(self, *chunks, delay=0.1, hold=0.2):
        thread = threading.Thread(
            target=lambda: (time.sleep(delay), connect_and_send(self.port, *chunks, hold=hold)),
            daemon=True)
        thread.start()
        return thread

    def test_survives_a_disconnect(self):
        """A sender closing its connection used to make read() return None,
        which ended the logger; now the reader waits for the next sender."""
        first = self.send_later(b'from the first\n', hold=0)
        self.assertEqual(self.reader.read(), 'from the first')
        first.join(2)
        self.send_later(b'from the second\n')
        self.assertEqual(self.reader.read(), 'from the second')

    def test_empty_records_skipped(self):
        """Two eols in a row used to make read() return None too."""
        self.send_later(b'a\n\nb\n')
        self.assertEqual([self.reader.read(), self.reader.read()], ['a', 'b'])

    def test_max_record_bytes(self):
        self.reader.close()
        self.reader = TCPReader(interface='127.0.0.1', port=self.port, eol='\n',
                                max_record_bytes=10, reconnect_delay=0.1)
        first = self.send_later(b'x' * 20 + b'\n', hold=0.3)
        with self.assertLogs(level=logging.WARNING) as logs:
            second = threading.Thread(
                target=lambda: (first.join(2), connect_and_send(self.port, b'ok\n', hold=0.2)),
                daemon=True)
            second.start()
            self.assertEqual(self.reader.read(), 'ok')
        self.assertIn('max_record_bytes', logs.output[0])

    def test_close_while_waiting_for_a_connection(self):
        result = {}
        thread = threading.Thread(target=lambda: result.update(record=self.reader.read()))
        thread.start()
        time.sleep(0.2)
        start = time.time()
        self.reader.close()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(result['record'])
        self.assertLess(time.time() - start, 2)

    def test_no_eol_returns_what_arrives(self):
        self.reader.close()
        self.reader = TCPReader(interface='127.0.0.1', port=self.port)
        self.send_later(b'no eol here', hold=0.5)
        self.assertEqual(self.reader.read(), 'no eol here')

    def test_bad_arguments(self):
        with self.assertRaises(ValueError):
            TCPReader(port=free_port(), connect_timeout=5)  # applies only with destination
        with self.assertRaises(TypeError):
            TCPReader(interface='127.0.0.1')  # no port


################################################################################
if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('-v', '--verbosity', dest='verbosity',
                        default=0, action='count',
                        help='Increase output verbosity')
    args = parser.parse_args()

    LOGGING_FORMAT = '%(asctime)-15s %(filename)s:%(lineno)d %(message)s'
    logging.basicConfig(format=LOGGING_FORMAT)

    LOG_LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}
    args.verbosity = min(args.verbosity, max(LOG_LEVELS))
    logging.getLogger().setLevel(LOG_LEVELS[args.verbosity])

    unittest.main(warnings='ignore')
