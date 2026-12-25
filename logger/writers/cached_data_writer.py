#!/usr/bin/env python3

import asyncio
import json
import logging
import queue
import ssl
import threading
import time

from typing import Union
try:
    import websockets
    WEBSOCKETS_INSTALLED = True
except ImportError:
    WEBSOCKETS_INSTALLED = False

from logger.writers.writer import Writer  # noqa: E402
from logger.utils.das_record import DASRecord  # noqa: E402


def redact_credentials(address):
    """Return a data server address with any credentials in it hidden, for
    logging: 'ship1:secret@host:443/path' -> 'ship1:***@host:443/path'. With
    no ':' in the part before the '@', all of it is hidden, since it may be a
    token. Log messages reach the logger's stderr file, the CachedDataServer
    and the web UI (#762)."""
    userinfo, at, rest = address.rpartition('@')
    if not at:
        return address
    user, colon, _ = userinfo.partition(':')
    return f'{user}:***@{rest}' if colon else f'***@{rest}'


# The websockets library logs every handshake header at DEBUG, including the
# Authorization header it builds from credentials in the address (base64 of
# 'user:password'). Our connections log through this logger instead, which
# never goes below INFO, whatever the logger's own verbosity.
WEBSOCKETS_LOGGER = logging.getLogger('cached_data_writer.websockets')
WEBSOCKETS_LOGGER.setLevel(logging.INFO)


class CachedDataWriter(Writer):
    def __init__(self, data_server, start_server=False, back_seconds=480,
                 cleanup_interval=6, update_interval=1,
                 max_backup=60 * 60 * 24, use_wss=False, check_cert=False, **kwargs):
        """Feed passed records to a CachedDataServer via a websocket. Expects
        records in DASRecord or dict formats.
        ```
        data_server    [host:]port on which to look for data server

        back_seconds   Number of seconds of back data to hold in cache

        cleanup_interval   Remove old data every N seconds

        update_interval    Serve updates to websocket clients every N seconds

        max_backup    If the writer isn't able to connect to the data server,
                      it will locally cache records until it can. To avoid
                      unbounded memory usage, if max_backup is nonzero, it will
                      cache at most max_backup records before dropping the
                      oldest records. By default, cache one day's worth of
                      records at 1 Hz (86,400 records). If max_backup is zero,
                      cache size is unbounded.

        use_wss -     If True, use secure websockets

        check_cert  - If True and use_wss is True, check the server's TLS certificate
                      for validity; if a str, use as local filepath location of .pem
                      file to check against.

        ```
        """
        if not WEBSOCKETS_INSTALLED:
            raise ImportError('CachedDataWriter requires Python "websockets" module; '
                              'please run "pip install websockets"')

        super().__init__(**kwargs)  # processes 'quiet' and type hints

        host_port = data_server.split(':')
        if len(host_port) == 1:
            self.data_server = 'localhost:' + data_server  # they gave us '8766'
        elif not len(host_port[0]):
            self.data_server = 'localhost' + data_server   # they gave us ':8766'
        else:
            self.data_server = data_server                 # they gave us 'host:8766'
        # What log messages show: the address without any credentials in it
        self.data_server_for_logs = redact_credentials(self.data_server)

        self.websocket = None
        self.back_seconds = back_seconds
        self.cleanup_interval = cleanup_interval
        self.use_wss = use_wss
        self.check_cert = check_cert
        self.event_loop = asyncio.new_event_loop()

        # Records are queued by write() - called from arbitrary threads -
        # and drained by the sender thread, so this must be a thread-safe
        # queue.Queue, NOT an asyncio.Queue (which is only safe within a
        # single event loop).
        self.send_queue = queue.Queue(maxsize=max_backup)

        # Set by close() to tell the sender thread to finish up.
        self.quit_flag = False

        # Start the thread that will asynchronously pull stuff from the
        # queue and send to the websocket. Also will, if we've got our oue
        # data server, run cleanup from time to time.
        self.cached_data_writer_thread = threading.Thread(
            name='cached_data_writer_thread',
            target=self._cached_data_writer_loop, daemon=True)
        self.cached_data_writer_thread.start()

    ############################
    def _cached_data_writer_loop(self):
        """Use an inner async function to pull stuff from the queue and send
        to the websocket. Also, if we've got our oue data server, run
        cleanup from time to time.
        """

        ############################
        async def _sleep_unless_quit(self, seconds):
            """Sleep, but wake as soon as close() asks us to quit, so a
            logger whose data server is down stops at once rather than
            after the retry delay."""
            end_time = time.time() + seconds
            while not self.quit_flag and time.time() < end_time:
                await asyncio.sleep(min(0.2, end_time - time.time()))

        ############################
        async def _async_send_records_loop(self):
            """Inner async function that actually does websocket writes
            and cleanups.
            """
            while not self.quit_flag:
                logging.debug('CachedDataWriter trying to connect to '
                              + self.data_server_for_logs)
                try:
                    if self.use_wss:
                        # If check_cert is a str, take it as the location of the
                        # .pem file we'll check for validity. Otherwise, if not
                        # False, take as a bool to verify by own means.
                        ws_data_server = 'wss://' + self.data_server
                        ws_data_server_for_logs = 'wss://' + self.data_server_for_logs
                        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS)
                        if self.check_cert:
                            if isinstance(self.check_cert, str):
                                ssl_context.load_verify_locations(self.check_cert)
                            else:
                                ssl_context.verify_mode = ssl.CERT_REQUIRED
                        else:
                            ssl_context.verify_mode = ssl.CERT_NONE

                    else:  # not using wss
                        ws_data_server = 'ws://' + self.data_server
                        ws_data_server_for_logs = 'ws://' + self.data_server_for_logs
                        ssl_context = None

                    logging.debug(f'CachedDataWriter connecting to {ws_data_server_for_logs}')
                    async with websockets.connect(ws_data_server, ssl=ssl_context,
                                                  logger=WEBSOCKETS_LOGGER) as ws:
                        logging.debug(f'Connected to data server {ws_data_server_for_logs}')
                        while True:
                            try:
                                record = self.send_queue.get_nowait()
                            except queue.Empty:
                                if self.quit_flag:
                                    return
                                await asyncio.sleep(.2)
                                continue

                            # Mark the record done only once it's sent and
                            # acknowledged (or has failed), so close() waits
                            # for a record in flight, not just for the queue.
                            try:
                                logging.debug('sending record: %s', record)
                                record = {'type': 'publish', 'data': record}
                                await ws.send(json.dumps(record))
                                response = await ws.recv()
                                logging.debug('received response: %s', response)
                            finally:
                                self.send_queue.task_done()

                except BrokenPipeError:
                    pass
                except AttributeError as e:
                    logging.warning('CachedDataWriter websocket loop error: %s', e)
                    await asyncio.sleep(0.1)
                except websockets.exceptions.ConnectionClosed:
                    logging.warning('CachedDataWriter lost websocket connection to '
                                    'data server; trying to reconnect.')
                    await asyncio.sleep(0.2)

                except websockets.exceptions.InvalidStatusCode:
                    logging.warning('CachedDataWriter InvalidStatusCode connecting to '
                                    'data server; trying to reconnect.')
                    await asyncio.sleep(0.2)

                # If the websocket connection failed
                except OSError as e:
                    logging.warning('CachedDataWriter websocket connection to %s '
                                    'failed; sleeping before trying again: %s',
                                    self.data_server_for_logs, str(e))
                    await _sleep_unless_quit(self, 5)

        # Now call the async process in its own event loop
        self.event_loop.run_until_complete(_async_send_records_loop(self))
        self.event_loop.close()

    ############################
    def close(self, timeout=5):
        """Give the sender thread a bounded amount of time to deliver any
        queued records, including one it's in the middle of sending, then
        tell it to quit and wait out what's left of the timeout for it to
        stop. Without this, anything still queued when the process exits is
        silently dropped (the sender is a daemon thread).
        """
        # unfinished_tasks counts records queued or being sent: the sender
        # calls task_done() once a record is acknowledged (or has failed).
        end_time = time.time() + timeout
        while self.send_queue.unfinished_tasks and time.time() < end_time:
            time.sleep(0.1)

        undelivered = self.send_queue.unfinished_tasks
        if undelivered:
            logging.warning('CachedDataWriter closing with %d records '
                            'undelivered', undelivered)
        self.quit_flag = True
        self.cached_data_writer_thread.join(max(end_time - time.time(), 0))

    ############################
    def write(self, record: Union[DASRecord, dict]):
        """Write out record. Expects passed records to be in one of three
        formats:

        1) DASRecord

        2) a list of DASRecords

        3) a dict encoding optionally a source data_id and timestamp and a
           mandatory 'fields' key of field_name: value pairs. This is the format
           emitted by default by ParseTransform:

           {
             'data_id': ...,
             'timestamp': ...,
             'fields': {
               field_name: value,    # use default timestamp of 'now'
               field_name: value,
               ...
             }
           }

        A twist on format (3) THAT WE'RE PROBABLY GOING TO PHASE OUT IN
        FAVOR OF (2) is that the values may either be a singleton (int,
        float, string, etc) or a list. If the value is a singleton, it is
        taken at face value. If it is a list, it is assumed to be a list
        of (value, timestamp) tuples, in which case the top-level
        timestamp, if any, is ignored.

           {
             'data_id': ...,
             'timestamp': ...,
             'fields': {
                field_name: [(timestamp, value), (timestamp, value),...],
                field_name: [(timestamp, value), (timestamp, value),...],
                ...
             }
           }

        """
        # See if it's something we can process, and if not, try digesting
        if not self.can_process_record(record):  # inherited from BaseModule()
            self.digest_record(record)  # inherited from BaseModule()
            return

        # Convert to a dict - inefficient, I know...
        if isinstance(record, DASRecord):
            record = json.loads(record.as_json())
        if isinstance(record, dict):
            # If our local queue is full, throw away the oldest entries
            while self.send_queue.full():
                try:
                    logging.debug('CachedDataWriter queue full - dropping oldest...')
                    self.send_queue.get_nowait()
                    self.send_queue.task_done()  # so close() doesn't wait for it
                except queue.Empty:
                    # Another thread emptied it in the meantime; that's fine
                    break

            # Enqueue our latest record for send
            try:
                self.send_queue.put_nowait(record)
            except queue.Full:
                logging.warning('CachedDataWriter unable to write: write queue full')
        else:
            if not self.quiet:
                logging.warning('CachedDataWriter got non-dict/DASRecord object of '
                                'type %s: %s', type(record), str(record))
