#!/usr/bin/env python3

import logging
import math
import threading
import time

from logger.writers.writer import Writer  # noqa: E402
from logger.writers.cached_data_writer import CachedDataWriter  # noqa: E402


################################################################################
class _Tally:
    """The shared state behind every ActivityWriter for one logger in this
    process: a record count, when the last record arrived, and the thread
    that reports them.
    """

    def __init__(self, logger, writer, deadman_seconds, interval):
        self.logger = logger
        self.writer = writer
        self.deadman_seconds = deadman_seconds
        self.interval = interval

        self.lock = threading.Lock()
        self.records = 0
        self.start_time = time.time()
        self.last_record = None   # time.time() of the last record, if any
        self.stale = False
        self.members = 0          # number of ActivityWriters sharing this tally

        self.quit_event = threading.Event()
        self.thread = threading.Thread(target=self._report_loop,
                                       name=f'activity_writer:{logger}',
                                       daemon=True)

    ############################
    def count(self):
        """Note that a record has arrived."""
        with self.lock:
            self.records += 1
            self.last_record = time.time()

    ############################
    def report(self):
        """Write one activity record to our client writer, and log a warning
        if the logger has just gone stale or come back.
        """
        now = time.time()
        with self.lock:
            records = self.records
            last_record = self.last_record
            was_stale = self.stale

            if last_record is None:
                seconds_since_data = None
                quiet_for = now - self.start_time  # no data since we started
            else:
                seconds_since_data = now - last_record
                quiet_for = seconds_since_data

            stale = bool(self.deadman_seconds) and quiet_for > self.deadman_seconds
            self.stale = stale

        if stale and not was_stale:
            if last_record is None:
                logging.warning('%s: no data received in %g seconds',
                                self.logger, self.deadman_seconds)
            else:
                logging.warning('%s: no data received in %g seconds; data is stale',
                                self.logger, self.deadman_seconds)
        elif was_stale and not stale:
            logging.warning('%s: data resumed', self.logger)

        record = {
            'timestamp': now,
            'fields': {
                f'status:activity:{self.logger}': {
                    'records': records,
                    'seconds_since_data': seconds_since_data,
                    'deadman_seconds': self.deadman_seconds,
                    'stale': stale,
                }
            }
        }
        try:
            self.writer.write(record)
        except Exception as e:
            logging.warning('ActivityWriter for %s failed to write: %s', self.logger, e)

    ############################
    def _report_loop(self):
        while not self.quit_event.wait(self.interval):
            self.report()


################################################################################
class ActivityWriter(Writer):
    """Report whether a logger is receiving data. Usually fed from a reader's
    mirror_to, so it sees every record the device sends before any
    transform can drop it.

    Every `interval` seconds it writes a record with the field
    `status:activity:<logger>` to a CachedDataServer, for the web UI's
    data activity indicator. Its value is a dict:
    ```
      records             records received since the logger started
      seconds_since_data  seconds since the last record, or None if none yet
      deadman_seconds     the deadman threshold, or None if not set
      stale               True if deadman_seconds is set and no record has
                          arrived in that many seconds
    ```
    When the logger goes stale, and when data resumes, it also logs a
    warning, which goes to the logger's stderr log.

    All ActivityWriters in a process with the same `logger` share one
    count and report together, so a logger with several readers can give
    each reader its own mirror_to and still publish a single record.

    Sample config:
    ```
      readers:
      - class: UDPReader
        kwargs:
          port: 6224
        mirror_to:
          class: ActivityWriter
          kwargs:
            logger: gyr1
            data_server: localhost:8766
            deadman_seconds: 10
    ```
    """

    # One _Tally per logger name, shared by every ActivityWriter for it.
    _tallies = {}
    _tallies_lock = threading.Lock()

    def __init__(self, logger, data_server=None, deadman_seconds=None,
                 interval=1, writer=None, **kwargs):
        """
        ```
        logger           Name of the logger whose activity we report. Used in
                         the field name status:activity:<logger>.

        data_server      [host:]port of the CachedDataServer to report to.

        deadman_seconds  Optional. If set, report the logger as stale when no
                         record has arrived in this many seconds. If None
                         (the default), report activity only and never stale.

        interval         Seconds between reports. Default 1.

        writer           Optional. A Writer to report to instead of a
                         CachedDataServer. Give exactly one of data_server
                         and writer.
        ```
        """
        super().__init__(**kwargs)  # processes 'quiet' and type hints

        if not logger:
            raise ValueError('ActivityWriter requires a logger name')
        if (data_server is None) == (writer is None):
            raise ValueError('ActivityWriter requires exactly one of '
                             'data_server and writer')
        deadman_seconds = self._check_seconds('deadman_seconds', deadman_seconds,
                                              allow_none=True)
        interval = self._check_seconds('interval', interval)

        self.logger = logger
        self.closed = False

        with ActivityWriter._tallies_lock:
            tally = ActivityWriter._tallies.get(logger)
            if tally is None:
                if writer is None:
                    writer = CachedDataWriter(data_server=data_server)
                tally = _Tally(logger, writer, deadman_seconds, interval)
                ActivityWriter._tallies[logger] = tally
                tally.thread.start()
            elif deadman_seconds != tally.deadman_seconds:
                logging.warning('ActivityWriter for %s: deadman_seconds %s differs '
                                'from the %s already in use; using %s',
                                logger, deadman_seconds, tally.deadman_seconds,
                                tally.deadman_seconds)
            tally.members += 1
        self.tally = tally

    ############################
    @staticmethod
    def _check_seconds(name, value, allow_none=False):
        """Return value as a positive float, or None if allowed."""
        if value is None and allow_none:
            return None
        try:
            if isinstance(value, bool):
                raise TypeError
            seconds = float(value)
        except (TypeError, ValueError):
            raise ValueError(f'ActivityWriter {name} must be a number, not {value!r}')
        if math.isnan(seconds) or seconds <= 0 or math.isinf(seconds):
            raise ValueError(f'ActivityWriter {name} must be greater than zero, '
                             f'not {value!r}')
        return seconds

    ############################
    def write(self, record):
        """Count the record. Its content is ignored."""
        if record is None or self.closed:
            return
        self.tally.count()

    ############################
    def quit(self):
        """Stop counting. When the last ActivityWriter for this logger
        quits, stop reporting.
        """
        with ActivityWriter._tallies_lock:
            if self.closed:
                return
            self.closed = True
            self.tally.members -= 1
            if self.tally.members > 0:
                return
            if ActivityWriter._tallies.get(self.logger) is self.tally:
                del ActivityWriter._tallies[self.logger]
        self.tally.quit_event.set()

    ############################
    def close(self):
        self.quit()
