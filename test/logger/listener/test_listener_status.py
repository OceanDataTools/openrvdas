#!/usr/bin/env python3
"""Tests of the status lines a Listener writes to stderr when status_interval
is set, and of listen.py's --status_interval flag (#765)."""

import io
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from logger.listener.listen import build_arg_parser, build_listener  # noqa: E402
from logger.listener.listener import Listener, STATUS_PREFIX  # noqa: E402
from logger.readers.reader import Reader  # noqa: E402
from logger.writers.writer import Writer  # noqa: E402


class SlowReader(Reader):
    """Return count records, one every interval seconds, then None."""

    def __init__(self, count, interval):
        super().__init__()
        self.count = count
        self.interval = interval

    def read(self):
        time.sleep(self.interval)
        if self.count <= 0:
            return None
        self.count -= 1
        return 'record'


class NullWriter(Writer):
    def write(self, record):
        pass


def status_lines(text):
    return [json.loads(line[len(STATUS_PREFIX):]) for line in text.splitlines()
            if line.startswith(STATUS_PREFIX)]


################################################################################
class TestListenerStatus(unittest.TestCase):

    def run_listener(self, **kwargs):
        listener = Listener(readers=SlowReader(count=10, interval=0.05),
                            writers=NullWriter(), **kwargs)
        stderr = io.StringIO()
        with mock.patch('sys.stderr', stderr):
            listener.run()
            time.sleep(0.1)  # the status thread has stopped by now
        return stderr.getvalue()

    ############################
    def test_status_lines_written(self):
        lines = status_lines(self.run_listener(status_interval=0.1))
        self.assertGreaterEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(set(line), {'records', 'last_received', 'eof'})
            self.assertEqual(len(line['records']), 1)

        # Counts only go up
        counts = [line['records'][0] for line in lines]
        self.assertEqual(counts, sorted(counts))
        self.assertGreater(counts[-1], 0)

    ############################
    def test_no_status_lines_by_default(self):
        self.assertEqual(status_lines(self.run_listener()), [])

    ############################
    def test_negative_interval_is_off(self):
        """A negative status_interval used to make the status thread spin,
        writing a line on every pass."""
        self.assertEqual(status_lines(self.run_listener(status_interval=-1)), [])


################################################################################
class TestListenStatusInterval(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.config_file = os.path.join(self.temp_dir.name, 'config.yaml')
        with open(self.config_file, 'w') as f:
            json.dump({'readers': {'class': 'TextFileReader'},
                       'writers': {'class': 'TextFileWriter'}}, f)

    def test_allowed_with_config_file(self):
        """--status_interval may be given along with --config_file, which
        otherwise allows no other arguments but -v."""
        for args in (['--status_interval', '1'], ['--status_interval=1']):
            with self.subTest(args=args):
                argv = ['listen.py', '--config_file', self.config_file] + args
                parser = build_arg_parser()
                parsed_args = parser.parse_args(argv[1:])
                self.assertEqual(parsed_args.status_interval, 1.0)
                self.assertIsInstance(build_listener(argv, parser, parsed_args),
                                      Listener)

    def test_other_args_still_refused_with_config_file(self):
        argv = ['listen.py', '--config_file', self.config_file, '--interval', '1']
        parser = build_arg_parser()
        with mock.patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
            build_listener(argv, parser)


################################################################################
if __name__ == '__main__':
    unittest.main(warnings='ignore')
