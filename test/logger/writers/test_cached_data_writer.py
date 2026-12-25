#!/usr/bin/env python3
"""Tests for CachedDataWriter's queueing behavior. These deliberately point
the writer at a port where no data server is listening: records stay in the
send queue, letting us verify the thread-safety and close() semantics
without a websocket server.
"""

import asyncio
import base64
import json
import logging
import queue
import threading
import time
import unittest
from unittest import mock

import websockets

from logger.writers.cached_data_writer import (  # noqa: E402
    CachedDataWriter, redact_credentials)

# Nothing should be listening here
NONEXISTENT_SERVER = 'localhost:59999'


def blocking_websocket(send_started, release_send):
    """Return a stand-in for websockets.connect whose send() sets
    send_started, then doesn't return until release_send is set."""
    class FakeWebsocket:
        async def send(self, message):
            send_started.set()
            while not release_send.is_set():
                await asyncio.sleep(0.01)

        async def recv(self):
            return '{"type": "publish", "status": 200}'

    class FakeConnect:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return FakeWebsocket()

        async def __aexit__(self, *exc_info):
            return False

    return FakeConnect


################################################################################
class TestCachedDataWriter(unittest.TestCase):
    ############################
    def test_concurrent_writes_lose_nothing(self):
        """Hammer write() from many threads; every record should end up
        queued exactly once."""
        writer = CachedDataWriter(data_server=NONEXISTENT_SERVER)

        num_threads = 8
        records_per_thread = 200

        def hammer(thread_num):
            for i in range(records_per_thread):
                writer.write({'fields': {'field_%d' % thread_num: i}})

        threads = [threading.Thread(target=hammer, args=(n,))
                   for n in range(num_threads)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(writer.send_queue.qsize(),
                         num_threads * records_per_thread)
        writer.quit_flag = True

    ############################
    def test_full_queue_drops_oldest(self):
        """When the queue is full, the oldest records should be dropped to
        make room for the newest."""
        writer = CachedDataWriter(data_server=NONEXISTENT_SERVER, max_backup=10)

        for i in range(25):
            writer.write({'fields': {'count': i}})

        self.assertEqual(writer.send_queue.qsize(), 10)

        # The queue should hold the *last* 10 records, in order
        counts = []
        while True:
            try:
                record = writer.send_queue.get_nowait()
                counts.append(record['fields']['count'])
            except queue.Empty:
                break
        self.assertEqual(counts, list(range(15, 25)))
        writer.quit_flag = True

    ############################
    def test_close_bounded_and_warns(self):
        """close() should wait at most its timeout for the queue to drain,
        then warn about undelivered records and signal quit."""
        writer = CachedDataWriter(data_server=NONEXISTENT_SERVER)
        for i in range(3):
            writer.write({'fields': {'count': i}})

        start = time.time()
        with self.assertLogs(level=logging.WARNING) as logs:
            writer.close(timeout=0.5)
        elapsed = time.time() - start

        # Bounded: waited for the timeout but not (much) more
        self.assertGreaterEqual(elapsed, 0.5)
        self.assertLess(elapsed, 3)
        self.assertTrue(writer.quit_flag)
        self.assertTrue(any('undelivered' in line for line in logs.output))

    ############################
    def test_close_waits_for_record_in_flight(self):
        """A record the sender has taken off the queue but not yet sent
        still counts: close() waits for it (#789)."""
        send_started, release_send = threading.Event(), threading.Event()
        with mock.patch('logger.writers.cached_data_writer.websockets.connect',
                        blocking_websocket(send_started, release_send)):
            writer = CachedDataWriter(data_server=NONEXISTENT_SERVER)
            writer.write({'fields': {'count': 1}})
            self.assertTrue(send_started.wait(2))
            self.assertTrue(writer.send_queue.empty())  # taken, but not sent

            threading.Timer(0.5, release_send.set).start()
            start = time.time()
            writer.close(timeout=3)
            self.assertGreaterEqual(time.time() - start, 0.4)
            self.assertTrue(release_send.is_set())
            self.assertEqual(writer.send_queue.unfinished_tasks, 0)
            # And the sender thread stopped within the timeout
            self.assertFalse(writer.cached_data_writer_thread.is_alive())

    ############################
    def test_close_counts_record_in_flight_as_undelivered(self):
        """If the record in flight isn't sent within the timeout, close()
        warns about it rather than returning as if all were delivered."""
        send_started, release_send = threading.Event(), threading.Event()
        with mock.patch('logger.writers.cached_data_writer.websockets.connect',
                        blocking_websocket(send_started, release_send)):
            writer = CachedDataWriter(data_server=NONEXISTENT_SERVER)
            writer.write({'fields': {'count': 1}})
            self.assertTrue(send_started.wait(2))

            with self.assertLogs(level=logging.WARNING) as logs:
                writer.close(timeout=0.5)
            self.assertTrue(any('1 records undelivered' in line for line in logs.output))
            release_send.set()

    ############################
    def test_close_fast_when_empty(self):
        """close() with nothing queued shouldn't wait around."""
        writer = CachedDataWriter(data_server=NONEXISTENT_SERVER)
        start = time.time()
        writer.close(timeout=5)
        self.assertLess(time.time() - start, 1)
        self.assertTrue(writer.quit_flag)

    ############################
    def test_close_fast_while_waiting_to_reconnect(self):
        """close() shouldn't wait out the sender's retry delay either. With
        the data server unreachable, the sender fails to connect and sleeps
        5 s before trying again; close() used to join it for its whole
        timeout. (test_close_fast_when_empty only catches this when the
        sender thread wins the race to its first connect attempt.)"""
        writer = CachedDataWriter(data_server=NONEXISTENT_SERVER)
        time.sleep(1)  # let the sender fail to connect and start its retry sleep
        start = time.time()
        writer.close(timeout=5)
        self.assertLess(time.time() - start, 1)
        self.assertFalse(writer.cached_data_writer_thread.is_alive())


################################################################################
class CapturedLogs(logging.Handler):
    """Every message logged anywhere while installed, at any level."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append((record.name, record.getMessage()))

    def __enter__(self):
        root = logging.getLogger()
        self.saved_level = root.level
        root.addHandler(self)
        root.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc_info):
        root = logging.getLogger()
        root.removeHandler(self)
        root.setLevel(self.saved_level)


class TestCredentialsNotLogged(unittest.TestCase):
    """A data server address may carry credentials, e.g. for a shore CDS
    behind nginx with HTTP Basic auth (#762). Log messages reach the
    logger's stderr file, the CDS and the web UI, so they must not."""

    PASSWORD = 's3cret-pw'
    ENCODED = base64.b64encode(b'ship1:s3cret-pw').decode()

    def leaked(self, messages):
        return [m for name, m in messages if self.PASSWORD in m or self.ENCODED in m]

    def test_redact_credentials(self):
        cases = {
            'ship1:s3cret@shore.example.org:443/cds-publish':
                'ship1:***@shore.example.org:443/cds-publish',
            'token123@shore.example.org:443': '***@shore.example.org:443',
            'p@ss:w@rd@host:8766': 'p@ss:***@host:8766',  # the last @ ends the credentials
            'localhost:8766': 'localhost:8766',
            'shore.example.org:443/cds-publish': 'shore.example.org:443/cds-publish',
        }
        for address, expected in cases.items():
            with self.subTest(address=address):
                self.assertEqual(redact_credentials(address), expected)

    def test_connected(self):
        """Nothing logged while connecting and sending, including by the
        websockets library's own handshake logging, holds the password; the
        server still receives the Authorization header."""
        received = {}
        server_ready = threading.Event()
        stop = threading.Event()

        async def handler(ws):
            received['auth'] = ws.request.headers.get('Authorization')
            async for message in ws:
                received.setdefault('records', 0)
                received['records'] += 1
                await ws.send(json.dumps({'type': 'publish', 'status': 200}))

        async def serve():
            # The test server's own logging isn't the writer's concern
            quiet = logging.getLogger('test_cached_data_writer.server')
            quiet.setLevel(logging.CRITICAL)
            async with websockets.serve(handler, 'localhost', 0, logger=quiet) as server:
                received['port'] = server.sockets[0].getsockname()[1]
                server_ready.set()
                while not stop.is_set():
                    await asyncio.sleep(0.05)

        thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
        thread.start()
        self.assertTrue(server_ready.wait(5))
        try:
            with CapturedLogs() as logs:
                writer = CachedDataWriter(
                    data_server=f'ship1:{self.PASSWORD}@localhost:{received["port"]}/cds-publish')
                writer.write({'fields': {'count': 1}})
                writer.close(timeout=5)
        finally:
            stop.set()
            thread.join(5)

        self.assertEqual(received.get('records'), 1)
        self.assertEqual(received.get('auth'), f'Basic {self.ENCODED}')
        self.assertTrue(logs.messages)  # we did capture the debug logging
        self.assertEqual(self.leaked(logs.messages), [])

    def test_connection_failure_warning(self):
        """The warning logged each time a connection fails shows the address
        with the password hidden."""
        with CapturedLogs() as logs:
            writer = CachedDataWriter(data_server=f'ship1:{self.PASSWORD}@{NONEXISTENT_SERVER}')
            deadline = time.time() + 5
            while time.time() < deadline and not any(
                    'connection to' in m and 'failed' in m for name, m in logs.messages):
                time.sleep(0.05)
            writer.quit_flag = True
        warnings = [m for name, m in logs.messages if 'connection to' in m and 'failed' in m]
        self.assertTrue(warnings)
        self.assertIn(f'ship1:***@{NONEXISTENT_SERVER}', warnings[0])
        self.assertEqual(self.leaked(logs.messages), [])


################################################################################
if __name__ == '__main__':
    unittest.main(warnings='ignore')
