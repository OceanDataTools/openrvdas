#!/usr/bin/env python3
"""Tests of how LoggerRunner takes the status lines a logger writes to its
stderr (#765): kept as its reader status, never delivered to the stderr file
or callback."""

import json
import os
import tempfile
import time
import unittest
import warnings

from logger.listener.listener import STATUS_PREFIX  # noqa: E402
from logger.writers.text_file_writer import TextFileWriter  # noqa: E402
from server.logger_runner import LoggerRunner  # noqa: E402


################################################################################
class TestHandleStatusLines(unittest.TestCase):
    """_handle_stderr_line() without a logger process."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.stderr_name = os.path.join(self.temp_dir.name, 'logger.stderr')
        self.callback_lines = []
        self.runner = LoggerRunner(config={'name': 'test'}, name='test',
                                   stderr_filename=self.stderr_name,
                                   stderr_callback=self.callback_lines.append)
        self.addCleanup(self.runner.quit)

    def stderr_file_text(self):
        self.runner.stderr_file_handler.flush()
        if not os.path.exists(self.stderr_name):
            return ''
        with open(self.stderr_name) as f:
            return f.read()

    ############################
    def test_status_line_is_kept_not_delivered(self):
        status = {'records': [5, 0], 'last_received': [1.5, None], 'eof': [False, False]}
        self.assertIsNone(self.runner.reader_status())

        self.runner._handle_stderr_line(STATUS_PREFIX + json.dumps(status))
        self.runner._handle_stderr_line('an ordinary message')

        self.assertEqual(self.runner.reader_status(), status)
        self.assertEqual(self.callback_lines, ['an ordinary message'])
        self.assertNotIn(STATUS_PREFIX.strip(), self.stderr_file_text())
        self.assertIn('an ordinary message', self.stderr_file_text())

    ############################
    def test_latest_status_wins(self):
        for count in (1, 2, 3):
            self.runner._handle_stderr_line(
                STATUS_PREFIX + json.dumps({'records': [count]}))
        self.assertEqual(self.runner.reader_status(), {'records': [3]})

    ############################
    def test_malformed_status_line_is_delivered(self):
        """A line that only looks like a status line is passed on as is."""
        line = STATUS_PREFIX + 'not json'
        self.runner._handle_stderr_line(line)
        self.assertIsNone(self.runner.reader_status())
        self.assertEqual(self.callback_lines, [line])


################################################################################
class TestRunnerReportsStatus(unittest.TestCase):
    """A real logger process reports its readers' activity."""

    def setUp(self):
        warnings.simplefilter('ignore', ResourceWarning)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.source_name = os.path.join(self.temp_dir.name, 'source.txt')
        writer = TextFileWriter(self.source_name)
        for i in range(5):
            writer.write(f'line {i}')

    def _wait_for(self, condition, timeout=15):
        end_time = time.time() + timeout
        while time.time() < end_time:
            if condition():
                return
            time.sleep(0.1)
        self.fail('Timed out waiting for condition')

    def test_status_from_running_logger(self):
        config = {
            'name': 'test->on',
            'readers': {'class': 'TextFileReader',
                        'kwargs': {'file_spec': self.source_name,
                                   'interval': 0.01, 'tail': True}},
            'writers': {'class': 'TextFileWriter',
                        'kwargs': {'filename': os.path.join(self.temp_dir.name,
                                                            'dest.txt')}}
        }
        callback_lines = []
        runner = LoggerRunner(config=config, name='test',
                              stderr_callback=callback_lines.append)
        self.addCleanup(runner.quit)
        before = time.time()
        runner.start()
        self.assertGreaterEqual(runner.started_at, before)

        def read_all():
            status = runner.reader_status()
            return status is not None and status['records'] == [5]
        self._wait_for(read_all)

        status = runner.reader_status()
        self.assertGreaterEqual(status['last_received'][0], before)
        self.assertEqual(status['eof'], [False])  # tailing, so still going
        self.assertFalse(any(line.startswith(STATUS_PREFIX) for line in callback_lines))

        # A restart starts over: no status until the new process reports
        runner.quit()
        runner.start()
        self.assertIsNone(runner.reader_status())


################################################################################
if __name__ == '__main__':
    unittest.main(warnings='ignore')
