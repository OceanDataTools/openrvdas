#!/usr/bin/env python3

import json
import logging
import sys
import threading
import time


from logger.readers.composed_reader import ComposedReader  # noqa: E402
from logger.writers.composed_writer import ComposedWriter  # noqa: E402

# Prefix of the status lines a Listener writes to stderr when status_interval
# is set. LoggerRunner recognizes lines that start with it, takes the JSON that
# follows as the logger's reader activity, and keeps them out of the logger's
# stderr file and the data server.
STATUS_PREFIX = '@@STATUS '


################################################################################
class Listener:
    """Listener is a simple, yet relatively self-contained class that
    takes a list of one or more Readers, a list of zero or more
    Transforms, and a list of zero or more Writers. It calls the Readers
    (in parallel) to acquire records, passes those records through the
    Transforms (in series), and sends the resulting records to the Writers
    (in parallel).

    """
    ############################

    def __init__(self, readers=None, transforms=None, writers=None,
                 stderr_writers=None, host_id='', interval=0, name=None,
                 status_interval=None):
        """listener = Listener(readers, transforms=[], writers=[],
                            interval=0)

        readers        A single Reader or a list of Readers.

        transforms     A single Transform or a list of zero or more Transforms

        writers        A single Writer or a list of zero or more Writers

        stderr_writers Accepted for backward compatibility, but not used by
                       Listener itself. (stderr routing is handled by the
                       caller, e.g. listen.py when building from a config.)

        host_id        Accepted for backward compatibility, but not used.

        interval       How long to sleep before reading sequential records

        name           Optional human-readable short name to be used in displays

        status_interval  If set, while run() is running, write a status line
                       to stderr every status_interval seconds:
                       '@@STATUS ' followed by the JSON of
                       ComposedReader.status(). LoggerRunner sets this (via
                       listen.py --status_interval) to learn whether the
                       logger is receiving data.

        Sample use:

        listener = Listener(readers=[NetworkReader(':6221'),
                                     NetworkReader(':6223')],
                            transforms=[TimestampTransform()],
                            writers=[TextFileWriter('/logs/network_recs'),
                                     TextFileWriter(None)],
                            interval=0.2)
        listener.run()

        Calling listener.quit() from another thread will cause the run() loop
        to exit.
        """
        logging.info('Instantiating %s logger', name or 'unnamed')

        # Normalize None -> [] here rather than via mutable default args.
        # (Passing None on to ComposedReader/ComposedWriter would be wrapped
        # as the single-element list [None], so normalize before delegating.)
        readers = readers if readers is not None else []
        transforms = transforms if transforms is not None else []
        writers = writers if writers is not None else []

        ###########
        # Create readers, writers, etc.
        self.reader = ComposedReader(readers=readers)
        self.writer = ComposedWriter(transforms=transforms, writers=writers)
        self.interval = interval
        self.name = name or 'Unnamed listener'
        self.last_read = 0
        self.status_interval = status_interval

        self.quit_signalled = False
        self.run_finished = threading.Event()

    ############################
    def quit(self):
        """
        Signal 'quit' to all the readers.
        """
        self.quit_signalled = True
        logging.info('Shutting down %s', self.name)

    ############################
    def run(self):
        """
        Read/transform/write until either quit() is called in a separate
        thread, or ComposedReader returns None, indicating that all its
        component readers have returned EOF.
        """
        logging.info('Running %s', self.name)

        # If we have neither readers nor writers, there's nothing to do.
        if not self.reader.readers and not self.writer.writers:
            logging.info('No readers or writers defined - exiting.')
            return

        self.run_finished.clear()
        # A negative interval would make the status thread's wait() return
        # at once, so it would spin; treat it, like 0 or None, as off.
        if self.status_interval and self.status_interval > 0:
            threading.Thread(name=self.name + '_status',
                             target=self._write_status_loop,
                             daemon=True).start()

        try:
            while not self.quit_signalled:
                record = self.reader.read()
                self.last_read = time.time()
                logging.debug('ComposedReader read: "%s"', record)

                # ComposedReader returns None once all readers have hit EOF.
                # Exit immediately - don't write, and don't sleep out the
                # interval before noticing we're done.
                if record is None:
                    break

                # An empty record ('') is not EOF: skip the write but still
                # honor the inter-read interval below.
                if record:
                    self.writer.write(record)

                if self.interval:
                    time_to_sleep = self.interval - (time.time() - self.last_read)
                    time.sleep(max(time_to_sleep, 0))

        # Exit in an orderly fashion if someone hits Ctl-C
        except KeyboardInterrupt:
            logging.info('Listener %s received KeyboardInterrupt - exiting.',
                         self.name or '')
        except Exception:
            logging.exception('Listener %s received exception:', self.name)
            raise
        finally:
            self.run_finished.set()

    ############################
    def _write_status_loop(self):
        """Write a status line to stderr every status_interval seconds until
        run() exits. Each line is written with a single write() so it isn't
        interleaved with log messages from other threads."""
        while not self.run_finished.wait(self.status_interval):
            line = STATUS_PREFIX + json.dumps(self.reader.status()) + '\n'
            try:
                sys.stderr.write(line)
                sys.stderr.flush()
            except (OSError, ValueError):
                return  # stderr closed; nobody is listening
