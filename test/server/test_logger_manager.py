#!/usr/bin/env python3

import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
import warnings

from logger.utils.stderr_logging import DEFAULT_LOGGING_FORMAT  # noqa: E402
from logger.writers.text_file_writer import TextFileWriter  # noqa: E402
from server.in_memory_server_api import InMemoryServerAPI  # noqa: E402
from server.logger_manager import LoggerManager, mark_stderr_line  # noqa: E402

SAMPLE_DATA = """Permission is hereby granted, free of charge, to any person
obtaining a copy of this software and associated documentation files
(the "Software"), to deal in the Software without restriction,
including without limitation the rights to use, copy, modify, merge,
publish, distribute, sublicense, and/or sell...""".split('\n')


############################
def make_cruise_definition(source_file, dest_file, tail=True):
    """Assemble a minimal one-logger cruise definition whose 'on' config
    reads source_file and writes dest_file. If tail is False, the logger
    process will exit as soon as it has read the source file - useful for
    testing the restart-on-death logic.
    """
    return {
        'cruise': {'id': 'TEST'},
        'loggers': {
            'test': {'configs': ['test-off', 'test-on']}
        },
        'modes': {
            'off': {'test': 'test-off'},
            'on': {'test': 'test-on'},
        },
        'default_mode': 'off',
        'configs': {
            'test-off': {},
            'test-on': {
                'readers': {
                    'class': 'TextFileReader',
                    'kwargs': {'file_spec': source_file,
                               'interval': 0.01,
                               'tail': tail}
                },
                'writers': {
                    'class': 'TextFileWriter',
                    'kwargs': {'filename': dest_file}
                }
            }
        }
    }


############################
class RecordingWriter:
    """Stand-in for the manager's CachedDataWriter; just records what it's
    given."""

    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)

    def close(self):
        pass


################################################################################
class TestLoggerManager(unittest.TestCase):
    ############################
    def setUp(self):
        # To suppress resource warnings about unclosed files
        warnings.simplefilter('ignore', ResourceWarning)

        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_dir_name = self.temp_dir.name

        self.source_name = self.temp_dir_name + '/source.txt'
        self.dest_name = self.temp_dir_name + '/dest.txt'
        self.stderr_file_pattern = self.temp_dir_name + '/{logger}.stderr'

        # Create the source file
        writer = TextFileWriter(self.source_name)
        for line in SAMPLE_DATA:
            writer.write(line)

    ############################
    def _make_manager(self, cruise_definition, **kwargs):
        api = InMemoryServerAPI()
        api.load_configuration(cruise_definition)
        manager = LoggerManager(api=api,
                                stderr_file_pattern=self.stderr_file_pattern,
                                interval=0.1, **kwargs)
        return api, manager

    ############################
    def _wait_for(self, condition, timeout=10):
        """Wait until condition() returns True, or fail."""
        end_time = time.time() + timeout
        while time.time() < end_time:
            if condition():
                return
            time.sleep(0.1)
        self.fail('Timed out waiting for condition')

    ############################
    def test_start_stop_via_modes(self):
        """Loggers should start/stop to track the active mode."""
        cruise_definition = make_cruise_definition(self.source_name,
                                                   self.dest_name)
        api, manager = self._make_manager(cruise_definition)

        # Default mode is 'off'; its config is unrunnable, so EXITED.
        manager.update_configs()
        status = manager.get_status()
        self.assertEqual(status['test']['config'], 'test-off')
        self.assertEqual(status['test']['status'], 'EXITED')

        # Switch to 'on'; logger should start running and write output.
        api.set_active_mode('on')
        manager.update_configs()
        self._wait_for(
            lambda: manager.get_status()['test']['status'] == 'RUNNING')
        self._wait_for(lambda: os.path.exists(self.dest_name))

        # Switch back to 'off'; logger should be shut down.
        api.set_active_mode('off')
        manager.update_configs()
        status = manager.get_status()
        self.assertEqual(status['test']['config'], 'test-off')
        self.assertEqual(status['test']['status'], 'EXITED')

        manager.quit()
        self.assertEqual(manager.get_status(), {})

    ############################
    def test_restart_and_fail(self):
        """A logger that dies repeatedly should be restarted - driven by the
        stderr pipe-EOF death signal, with no polling - up to max_tries
        times, then declared FAILED."""
        # tail=False, so the logger process exits once it's read the file.
        cruise_definition = make_cruise_definition(self.source_name,
                                                   self.dest_name, tail=False)
        api, manager = self._make_manager(cruise_definition,
                                          max_tries=2, min_uptime=1000)
        api.set_active_mode('on')
        manager.update_configs()

        # Each death should trigger a restart via the death callback; after
        # max_tries rapid deaths the logger should be declared FAILED. Note
        # that we never call _check_loggers() - there is no polling here.
        self._wait_for(
            lambda: manager.get_status()['test']['status'] == 'FAILED',
            timeout=30)

        state = manager.logger_states['test']
        self.assertEqual(state.restart_count, 2)
        self.assertTrue(state.runner.is_failed())

        # Once failed, the polling check should leave it failed too.
        manager._check_loggers()
        self.assertTrue(state.runner.is_failed())

        manager.quit()

    ############################
    def test_stderr_forwarded_to_data_server(self):
        """The stderr of a logger that crashes on startup should still reach
        the data server writer, via the runner's relay and the manager's
        callback."""
        cruise_definition = make_cruise_definition(self.source_name,
                                                   self.dest_name)
        api, manager = self._make_manager(cruise_definition)
        manager.data_server_writer = RecordingWriter()

        bad_config = {
            'name': 'test-bad',
            'readers': {'class': 'NoSuchReaderClass', 'kwargs': {}},
            'writers': {'class': 'TextFileWriter',
                        'kwargs': {'filename': self.dest_name}}
        }
        manager._apply_configs({'test': bad_config})

        def stderr_arrived():
            return any('NoSuchReaderClass' in str(record.fields)
                       for record in manager.data_server_writer.records)
        self._wait_for(stderr_arrived)

        # Check the record is labeled the way the console expects
        for record in manager.data_server_writer.records:
            self.assertIn('stderr:logger:test', record.fields)

        manager.quit()

    ############################
    def test_max_tries_zero_retries_forever(self):
        """With max_tries=0, a dying logger should never be declared FAILED."""
        cruise_definition = make_cruise_definition(self.source_name,
                                                   self.dest_name, tail=False)
        api, manager = self._make_manager(cruise_definition,
                                          max_tries=0, min_uptime=1000)
        api.set_active_mode('on')
        manager.update_configs()

        # Death-callback-driven restarts should just keep coming.
        state = manager.logger_states['test']
        self._wait_for(lambda: state.restart_count >= 3, timeout=30)

        self.assertFalse(state.runner.is_failed())
        self.assertNotEqual(manager.get_status()['test']['status'], 'FAILED')
        manager.quit()


################################################################################
# How the React console's backend reads a log line (fastapi-template's
# app/api/updates.py, _LOG_RE); the Django console colours a line by
# whether it contains ' 40 ERROR ', ' 50 CRITICAL ' and so on.
REACT_LOG_RE = re.compile(r"^(\S+Z)\s+(\d+)\s+(\w+)\s+(\S+)\s+(.*)$", re.DOTALL)


def stderr_of(*program):
    """The stderr lines a small Python program writes, run as a process, as
    a logger's are (LOGGING_FORMAT is the logger's log line format)."""
    source = 'LOGGING_FORMAT = %r\n' % DEFAULT_LOGGING_FORMAT + '\n'.join(program)
    result = subprocess.run([sys.executable, '-c', source],
                            capture_output=True, text=True, timeout=30)
    return result.stderr.splitlines()


class TestMarkStderrLine(unittest.TestCase):
    """A logger's traceback is published as CRITICAL, not as INFO (#855,
    #867)."""

    def run_lines(self, lines):
        """Feed lines through mark_stderr_line as one logger would; return
        each published line's level as the React backend reads it (None for
        a line it would take as INFO, being unprefixed) and the lines."""
        state, levels, published = None, [], []
        for line in lines:
            out, state = mark_stderr_line(line, state)
            match = REACT_LOG_RE.match(out)
            levels.append(match.group(3) if match else None)
            published.append(out)
        return levels, published

    def test_traceback_on_its_own_is_critical(self):
        """A logger dies of an exception it never logs."""
        levels, published = self.run_lines([
            'Traceback (most recent call last):',
            '  File ".../udp_reader.py", line 165, in _open_socket',
            'OSError: [Errno 48] Address already in use'])
        self.assertEqual(levels, ['CRITICAL', 'CRITICAL', 'CRITICAL'])
        self.assertTrue(all(' 50 CRITICAL (stderr) ' in line for line in published))
        self.assertTrue(published[2].endswith('OSError: [Errno 48] Address already in use'))

    def test_traceback_after_a_critical_line_takes_its_level(self):
        """The missing_port case."""
        levels, _ = self.run_lines([
            '2026-12-28T10:00:01Z 50 CRITICAL serial_reader.py:90 Failed to open port',
            'Traceback (most recent call last):',
            'serial.serialutil.SerialException: could not open port'])
        self.assertEqual(levels, ['CRITICAL', 'CRITICAL', 'CRITICAL'])

    def test_a_log_line_ends_the_block(self):
        levels, published = self.run_lines([
            'Traceback (most recent call last):',
            'ValueError: bad',
            '2026-12-28T10:00:02Z 20 INFO listener.py:57 Instantiating logger',
            'a stray print() line'])
        self.assertEqual(levels, ['CRITICAL', 'CRITICAL', 'INFO', None])
        self.assertEqual(published[3], 'a stray print() line')

    def test_continuation_of_an_error_log_message(self):
        """The rest of a multi-line ERROR message, with no traceback, stays
        at ERROR."""
        levels, _ = self.run_lines([
            '2026-12-28T10:00:01Z 40 ERROR listener.py:120 Listener received exception:',
            '  File "listener.py", line 99, in run',
            'KeyError: x'])
        self.assertEqual(levels, ['ERROR', 'ERROR', 'ERROR'])

    def test_traceback_after_an_error_line_is_critical(self):
        """The port_clash_b case: Listener.run() logs the exception with
        logging.exception, at ERROR, and raises it again, so Python prints
        the traceback a second time. Both copies are CRITICAL, like
        missing_port's."""
        levels, _ = self.run_lines(stderr_of(
            'import logging, sys',
            'logging.basicConfig(stream=sys.stderr, format=LOGGING_FORMAT,',
            '                    datefmt="%Y-%m-%dT%H:%M:%S")',
            'try:',
            '    raise OSError(48, "Address already in use")',
            'except OSError:',
            '    logging.exception("Listener port_clash_b-on received exception:")',
            '    raise'))
        self.assertEqual(levels[0], 'ERROR')
        self.assertEqual(len(levels), 7)
        self.assertEqual(set(levels[1:]), {'CRITICAL'})

    def test_thread_exception_is_critical_from_its_first_line(self):
        """Python names the thread on a line of its own, before the
        traceback; it's marked with the traceback, since it says which thread
        stopped while the logger carries on."""
        lines = stderr_of(
            'import threading',
            'def _run_reader():',
            '    raise OSError(48, "Address already in use")',
            'thread = threading.Thread(target=_run_reader)',
            'thread.start()',
            'thread.join()')
        self.assertTrue(lines[0].startswith('Exception in thread '))
        levels, published = self.run_lines(lines)
        self.assertEqual(set(levels), {'CRITICAL'})
        self.assertTrue(published[0].endswith(lines[0]))

    def test_ordinary_lines_unchanged(self):
        lines = ['2026-12-28T10:00:00Z 20 INFO listener.py:91 Running',
                 '2026-12-28T10:00:00Z 30 WARNING parse.py:12 No formats matched',
                 'plain output', '']
        self.assertEqual(self.run_lines(lines)[1], lines)

    def test_blank_line_inside_a_traceback_passes_through(self):
        """Chained exceptions have blank lines; they stay blank, and the
        block carries on."""
        levels, published = self.run_lines([
            'Traceback (most recent call last):', 'KeyError: x', '',
            'During handling of the above exception, another exception occurred:'])
        self.assertEqual(published[2], '')
        self.assertEqual(levels[3], 'CRITICAL')

    def test_forward_logger_stderr_keeps_state_per_logger(self):
        """Each logger's lines are marked by its own history."""
        writer = RecordingWriter()
        manager = types.SimpleNamespace(data_server_writer=writer, stderr_error_levels={})
        forward = LoggerManager._forward_logger_stderr
        forward(manager, 'gyr1', 'Traceback (most recent call last):')
        forward(manager, 's330', 'plain output from s330')
        forward(manager, 'gyr1', 'OSError: nope')
        lines = [(name, value) for record in writer.records
                 for name, value in record.fields.items()]
        self.assertIn(' 50 CRITICAL (stderr) OSError: nope', lines[2][1])
        self.assertEqual(lines[2][0], 'stderr:logger:gyr1')
        self.assertEqual(lines[1], ('stderr:logger:s330', 'plain output from s330'))


################################################################################
if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('-v', '--verbosity', dest='verbosity',
                        default=0, action='count',
                        help='Increase output verbosity')
    args = parser.parse_args()

    LOGGING_FORMAT = '%(asctime)-15s %(message)s'
    logging.basicConfig(format=LOGGING_FORMAT)

    LOG_LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}
    args.verbosity = min(args.verbosity, max(LOG_LEVELS))
    logging.getLogger().setLevel(LOG_LEVELS[args.verbosity])

    unittest.main(warnings='ignore')
