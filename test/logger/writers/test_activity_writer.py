#!/usr/bin/env python3

import logging
import os
import tempfile
import time
import unittest
from unittest import mock

from logger.listener.listen import ListenerFromLoggerConfig  # noqa: E402
from logger.utils.read_config import expand_cruise_definition, read_config  # noqa: E402
from logger.writers.activity_writer import ActivityWriter  # noqa: E402
from logger.writers.writer import Writer  # noqa: E402

# Long enough that the report thread never fires during a test that calls
# report() itself.
NEVER = 3600


class ListWriter(Writer):
    """Keep every record written to it."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.records = []
        self.closed = False

    def write(self, record):
        self.records.append(record)

    def close(self):
        self.closed = True


def activity(record, logger):
    return record['fields'][f'status:activity:{logger}']


class TestActivityWriter(unittest.TestCase):
    ############################
    def setUp(self):
        self.writers = []

    ############################
    def tearDown(self):
        for writer in self.writers:
            writer.quit()
        ActivityWriter._tallies.clear()

    ############################
    def make(self, logger='gyr1', **kwargs):
        kwargs.setdefault('interval', NEVER)
        if 'data_server' not in kwargs:
            kwargs.setdefault('writer', ListWriter())
        writer = ActivityWriter(logger=logger, **kwargs)
        self.writers.append(writer)
        return writer

    ############################
    def test_counts_records(self):
        writer = self.make()
        client = writer.tally.writer

        writer.tally.report()
        first = activity(client.records[-1], 'gyr1')
        self.assertEqual(first['records'], 0)
        self.assertIsNone(first['seconds_since_data'])
        self.assertIsNone(first['deadman_seconds'])
        self.assertFalse(first['stale'])

        writer.write('$HEHDT,234.76,T*1b')
        writer.write('$HEHDT,234.77,T*1a')
        writer.write(None)  # not a record
        writer.tally.report()
        second = activity(client.records[-1], 'gyr1')
        self.assertEqual(second['records'], 2)
        self.assertGreaterEqual(second['seconds_since_data'], 0)
        self.assertLess(second['seconds_since_data'], 1)
        self.assertIn('timestamp', client.records[-1])

    ############################
    def test_reports_every_interval(self):
        writer = self.make(interval=0.05)
        writer.write('a record')
        time.sleep(0.3)
        records = writer.tally.writer.records
        self.assertGreaterEqual(len(records), 3)
        self.assertEqual(activity(records[-1], 'gyr1')['records'], 1)

    ############################
    def test_readers_share_one_tally(self):
        first = self.make()
        second = self.make()
        other = self.make(logger='s330')
        self.assertIs(first.tally, second.tally)
        self.assertIsNot(first.tally, other.tally)

        first.write('from reader 1')
        second.write('from reader 2')
        other.write('from another logger')
        first.tally.report()
        self.assertEqual(activity(first.tally.writer.records[-1], 'gyr1')['records'], 2)
        # The second writer's own client writer is never used.
        self.assertEqual(second.tally.writer, first.tally.writer)

    ############################
    def test_stale_and_resumed(self):
        writer = self.make(deadman_seconds=0.1)
        client = writer.tally.writer

        writer.write('a record')
        writer.tally.report()
        self.assertFalse(activity(client.records[-1], 'gyr1')['stale'])

        time.sleep(0.15)
        with self.assertLogs(level=logging.WARNING) as logs:
            writer.tally.report()
        self.assertTrue(activity(client.records[-1], 'gyr1')['stale'])
        self.assertEqual(activity(client.records[-1], 'gyr1')['deadman_seconds'], 0.1)
        self.assertIn('gyr1: no data received in 0.1 seconds', logs.output[0])

        # Still stale: no second warning.
        with self.assertNoLogs(level=logging.WARNING):
            writer.tally.report()
        self.assertTrue(activity(client.records[-1], 'gyr1')['stale'])

        writer.write('another record')
        with self.assertLogs(level=logging.WARNING) as logs:
            writer.tally.report()
        self.assertFalse(activity(client.records[-1], 'gyr1')['stale'])
        self.assertIn('gyr1: data resumed', logs.output[0])

    ############################
    def test_stale_when_no_data_since_start(self):
        writer = self.make(deadman_seconds=0.1)
        time.sleep(0.15)
        with self.assertLogs(level=logging.WARNING):
            writer.tally.report()
        last = activity(writer.tally.writer.records[-1], 'gyr1')
        self.assertTrue(last['stale'])
        self.assertIsNone(last['seconds_since_data'])

    ############################
    def test_no_deadman_is_never_stale(self):
        writer = self.make(deadman_seconds=None)
        writer.write('a record')
        time.sleep(0.15)
        with self.assertNoLogs(level=logging.WARNING):
            writer.tally.report()
        self.assertFalse(activity(writer.tally.writer.records[-1], 'gyr1')['stale'])

    ############################
    def test_bad_values(self):
        for value in [0, -5, 'ten', True, float('nan'), float('inf'), [10]]:
            with self.subTest(deadman_seconds=value):
                with self.assertRaises(ValueError):
                    self.make(deadman_seconds=value)
        for value in [0, None, -1]:
            with self.subTest(interval=value):
                with self.assertRaises(ValueError):
                    self.make(interval=value)
        with self.assertRaises(ValueError):
            self.make(logger='')
        with self.assertRaises(ValueError):
            ActivityWriter(logger='gyr1', interval=NEVER)  # neither destination
        with self.assertRaises(ValueError):
            ActivityWriter(logger='gyr1', interval=NEVER, data_server='localhost:8766',
                           writer=ListWriter())  # both destinations
        self.assertEqual(ActivityWriter._tallies, {})

    ############################
    def test_numeric_string_deadman(self):
        writer = self.make(deadman_seconds='10')
        self.assertEqual(writer.tally.deadman_seconds, 10.0)

    ############################
    def test_differing_deadman_warns(self):
        self.make(deadman_seconds=10)
        with self.assertLogs(level=logging.WARNING) as logs:
            second = self.make(deadman_seconds=20)
        self.assertEqual(second.tally.deadman_seconds, 10)
        self.assertIn('differs', logs.output[0])

    ############################
    def test_differing_interval_warns(self):
        self.make(interval=1)
        with self.assertLogs(level=logging.WARNING) as logs:
            second = self.make(interval=5)
        self.assertEqual(second.tally.interval, 1)
        self.assertIn('interval 5.0 differs', logs.output[0])

    ############################
    def test_matching_settings_dont_warn(self):
        self.make(deadman_seconds=10, interval=2)
        with self.assertNoLogs(level=logging.WARNING):
            self.make(deadman_seconds=10, interval=2)

    ############################
    def test_close_sends_last_report_and_closes_writer(self):
        """At shutdown the last count and a resumed warning still go out."""
        writer = self.make(deadman_seconds=5)
        tally = writer.tally
        tally.report()
        tally.last_record = time.time() - 60   # stale...
        with self.assertLogs(level=logging.WARNING):
            tally.report()
        writer.write('a record')                 # ...then data resumes
        self.assertFalse(tally.writer.closed)

        with self.assertLogs(level=logging.WARNING) as logs:
            writer.close()
        self.assertIn('data resumed', logs.output[0])
        last = activity(tally.writer.records[-1], 'gyr1')
        self.assertEqual(last['records'], 1)
        self.assertFalse(last['stale'])
        self.assertTrue(tally.writer.closed)
        self.assertFalse(tally.thread.is_alive())

    ############################
    def test_close_waits_for_last_member(self):
        first = self.make()
        second = self.make()
        first.close()
        self.assertFalse(first.tally.writer.closed)
        self.assertEqual(first.tally.writer.records, [])
        second.close()
        self.assertTrue(first.tally.writer.closed)
        self.assertEqual(len(first.tally.writer.records), 1)

    ############################
    def test_writer_close_failure_is_logged(self):
        writer = self.make()
        writer.tally.writer.close = mock.Mock(side_effect=RuntimeError('boom'))
        with self.assertLogs(level=logging.WARNING) as logs:
            writer.close()
        self.assertIn('failed to close', logs.output[0])

    ############################
    def test_quit_stops_reporting_after_last_member(self):
        first = self.make(interval=0.05)
        second = self.make(interval=0.05)
        tally = first.tally

        first.quit()
        first.quit()  # a second quit() is harmless
        self.assertIn('gyr1', ActivityWriter._tallies)
        self.assertTrue(tally.thread.is_alive())
        first.write('ignored after quit')

        second.quit()
        self.assertNotIn('gyr1', ActivityWriter._tallies)
        tally.thread.join(1)
        self.assertFalse(tally.thread.is_alive())
        self.assertTrue(all(activity(r, 'gyr1')['records'] == 0 for r in tally.writer.records))

        # A new writer for the same logger starts afresh.
        third = self.make()
        self.assertIsNot(third.tally, tally)

    ############################
    def test_uses_cached_data_writer(self):
        with mock.patch('logger.writers.activity_writer.CachedDataWriter') as cdw:
            writer = self.make(data_server='localhost:8766')
        cdw.assert_called_once_with(data_server='localhost:8766')
        self.assertIs(writer.tally.writer, cdw.return_value)

    ############################
    def test_client_write_failure_is_logged(self):
        writer = self.make()
        writer.tally.writer.write = mock.Mock(side_effect=RuntimeError('boom'))
        with self.assertLogs(level=logging.WARNING) as logs:
            writer.tally.report()
        self.assertIn('boom', logs.output[0])

    ############################
    def test_from_config_as_mirror_to(self):
        with tempfile.NamedTemporaryFile('w', suffix='.txt') as data_file, \
                tempfile.NamedTemporaryFile('r', suffix='.txt') as out_file:
            data_file.write('line 1\nline 2\nline 3\n')
            data_file.flush()

            config = {
                'readers': [{
                    'class': 'TextFileReader',
                    'kwargs': {'file_spec': data_file.name},
                    'mirror_to': {
                        'class': 'ActivityWriter',
                        'kwargs': {
                            'logger': 'gyr1',
                            'interval': NEVER,
                            'deadman_seconds': 10,
                            'writer': {'class': 'TextFileWriter',
                                       'kwargs': {'filename': out_file.name}},
                        },
                    },
                }],
                'writers': [{'class': 'TextFileWriter',
                             'kwargs': {'filename': '/dev/null'}}],
            }
            listener = ListenerFromLoggerConfig(config=config)
            reader = listener.reader.readers[0]
            activity_writer = reader.mirror_to
            self.writers.append(activity_writer)
            self.assertIsInstance(activity_writer, ActivityWriter)

            for _ in range(3):
                reader.read()

            # The mirror thread delivers asynchronously.
            deadline = time.time() + 2
            while activity_writer.tally.records < 3 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(activity_writer.tally.records, 3)
            self.assertEqual(activity_writer.tally.deadman_seconds, 10)

    ############################
    def test_nbp1406_demo(self):
        """The demo cruise definition expands to an ActivityWriter on every
        reader of every logger's 'net' config, with the deadman_seconds
        the demo describes, and nothing in the 'off' configs.
        """
        demo = os.path.join(os.path.dirname(__file__), '../../NBP1406/NBP1406_activity_demo.yaml')
        cruise = expand_cruise_definition(read_config(demo))
        expected = {'gyr1': None, 's330': 5, 'knud': 15, 'pco2': 200,
                    'nav': 5, 'udp_gyr1': 10}
        self.assertEqual(set(cruise['loggers']), set(expected))

        for logger, deadman_seconds in expected.items():
            self.assertEqual(cruise['configs'][f'{logger}-off'], {})
            readers = cruise['configs'][f'{logger}-net']['readers']
            self.assertEqual(len(readers), 2 if logger == 'nav' else 1)
            for reader in readers:
                mirror = reader['mirror_to']
                self.assertEqual(mirror['class'], 'ActivityWriter')
                kwargs = dict(mirror['kwargs'])
                self.assertEqual(kwargs['logger'], logger)
                self.assertEqual(kwargs['deadman_seconds'], deadman_seconds)

                # And the writer accepts those kwargs.
                kwargs.pop('data_server')
                self.writers.append(ActivityWriter(writer=ListWriter(), interval=NEVER,
                                                   **kwargs))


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
