#!/usr/bin/env python3
"""Tests for closing readers, transforms and writers at shutdown (#786):
BaseModule.close() delivering what's queued for a mirror_to writer,
close_components(), the composed classes and the Listener passing close()
down, and the file writers flushing what they hold."""

import logging
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from logger.listener.listener import Listener
from logger.readers.composed_reader import ComposedReader
from logger.readers.reader import Reader
from logger.transforms.transform import Transform
from logger.utils import base_module
from logger.utils.base_module import close_components
from logger.writers.composed_writer import ComposedWriter
from logger.writers.file_writer import FileWriter
from logger.writers.logfile_writer import LogfileWriter
from logger.writers.text_file_writer import TextFileWriter
from logger.writers.writer import Writer


class RecordingWriter(Writer):
    """Keep what's written and whether close() was called. Optionally slow
    to write, or blocking in write() until released."""

    def __init__(self, write_delay=0, block=None, **kwargs):
        super().__init__(**kwargs)
        self.records = []
        self.closed = False
        self.write_delay = write_delay
        self.block = block

    def write(self, record):
        if self.block:
            self.block.wait()
        time.sleep(self.write_delay)
        self.records.append(record)

    def close(self):
        self.closed = True


class ListReader(Reader):
    """Return each of a list of records, then None."""

    def __init__(self, records, **kwargs):
        super().__init__(**kwargs)
        self.records = list(records)

    def read(self):
        return self.records.pop(0) if self.records else None


class PassTransform(Transform):
    def transform(self, record):
        return record


################################################################################
class TestBaseModuleClose(unittest.TestCase):
    def test_delivers_queued_mirror_records_then_closes_mirror(self):
        mirror = RecordingWriter(write_delay=0.02)
        reader = ListReader(range(20), mirror_to=mirror)
        while reader.read() is not None:
            pass  # queues 20 records much faster than the mirror writes them
        self.assertLess(len(mirror.records), 20)

        reader.close()
        self.assertEqual(mirror.records, list(range(20)))
        self.assertTrue(mirror.closed)

    def test_no_mirror_is_a_no_op(self):
        ListReader([1]).close()
        PassTransform().close()

    def test_bounded_when_mirror_is_stuck(self):
        """A mirror writer that never finishes doesn't hold up shutdown past
        the timeouts; what's left is reported."""
        stuck = threading.Event()
        mirror = RecordingWriter(block=stuck)
        reader = ListReader([1, 2, 3], mirror_to=mirror)
        while reader.read() is not None:
            pass
        with mock.patch.object(base_module, 'MIRROR_CLOSE_TIMEOUT', 0.2), \
                self.assertLogs(level=logging.WARNING) as logs:
            start = time.time()
            reader.close()
        self.assertLess(time.time() - start, 0.2 + base_module.CLOSE_TIMEOUT + 0.5)
        self.assertIn('records not yet mirrored', logs.output[0])
        stuck.set()


################################################################################
class TestCloseComponents(unittest.TestCase):
    def test_in_parallel(self):
        class SlowToClose:
            def close(self):
                time.sleep(0.5)
        start = time.time()
        close_components([SlowToClose() for _ in range(4)])
        self.assertLess(time.time() - start, 1.5)  # not 4 x 0.5

    def test_errors_logged_and_others_still_closed(self):
        class Broken:
            def close(self):
                raise RuntimeError('boom')
        good = RecordingWriter()
        with self.assertLogs(level=logging.WARNING) as logs:
            close_components([Broken(), good])
        self.assertTrue(good.closed)
        self.assertIn('boom', logs.output[0])

    def test_skips_components_without_close(self):
        good = RecordingWriter()
        close_components([object(), good])
        self.assertTrue(good.closed)

    def test_holds_lock(self):
        """With locks, a component isn't closed while its lock is held, e.g.
        in the middle of a write."""
        lock = threading.Lock()
        writer = RecordingWriter()
        with lock:
            closer = threading.Thread(target=close_components,
                                      args=([writer],), kwargs={'locks': [lock]})
            closer.start()
            time.sleep(0.2)
            self.assertFalse(writer.closed)
        closer.join(2)
        self.assertTrue(writer.closed)


################################################################################
class TestComposedClose(unittest.TestCase):
    def test_composed_writer_closes_its_writers(self):
        writers = [RecordingWriter(), RecordingWriter()]
        ComposedWriter(writers=writers).close()
        self.assertTrue(all(w.closed for w in writers))

    def test_composed_reader_closes_readers_and_transforms(self):
        reader_mirror, transform_mirror = RecordingWriter(), RecordingWriter()
        composed = ComposedReader(
            readers=ListReader([1], mirror_to=reader_mirror),
            transforms=PassTransform(mirror_to=transform_mirror))
        self.assertEqual(composed.read(), 1)
        composed.close()
        self.assertTrue(reader_mirror.closed)
        self.assertTrue(transform_mirror.closed)
        self.assertEqual(transform_mirror.records, [1])

    def test_listener_closes_when_run_ends(self):
        writer, mirror = RecordingWriter(), RecordingWriter()
        listener = Listener(readers=ListReader(['a', 'b'], mirror_to=mirror),
                            writers=writer)
        listener.run()  # ends at EOF
        self.assertEqual(writer.records, ['a', 'b'])
        self.assertTrue(writer.closed)
        self.assertEqual(mirror.records, ['a', 'b'])
        self.assertTrue(mirror.closed)


################################################################################
class TestFileWritersClose(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def test_text_file_writer_flushes(self):
        path = os.path.join(self.temp_dir.name, 'out.txt')
        writer = TextFileWriter(filename=path, flush=False)
        writer.write('a line')
        writer.close()
        self.assertEqual(self.read(path), 'a line\n')

    def test_file_writer_flushes(self):
        path = os.path.join(self.temp_dir.name, 'out.txt')
        writer = FileWriter(filename=path, flush=False)
        writer.write('a line')
        writer.close()
        self.assertEqual(self.read(path), 'a line\n')

    def test_logfile_writer_flushes(self):
        filebase = os.path.join(self.temp_dir.name, 'gyr1')
        writer = LogfileWriter(filebase=filebase, flush=False)
        writer.write('2019-11-28T01:01:38.762221Z $HEHDT,234.76,T*1b')
        writer.close()
        [path] = [os.path.join(self.temp_dir.name, f) for f in os.listdir(self.temp_dir.name)]
        self.assertIn('$HEHDT,234.76,T*1b', self.read(path))

    def test_stdout_is_flushed_not_closed(self):
        writer = TextFileWriter(flush=False)  # stdout
        writer.close()
        self.assertFalse(writer.file.closed)


if __name__ == '__main__':
    unittest.main()
