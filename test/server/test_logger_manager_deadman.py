#!/usr/bin/env python3
"""Tests of the data activity and deadman fields of
LoggerManager.get_status() (#765)."""

import os
import tempfile
import time
import unittest
import warnings

from logger.writers.text_file_writer import TextFileWriter  # noqa: E402
from server.in_memory_server_api import InMemoryServerAPI  # noqa: E402
from server.logger_manager import LoggerManager, LoggerState  # noqa: E402
from server.logger_runner import STATUS_INTERVAL  # noqa: E402
from server.sqlite_server_api import SQLiteServerAPI  # noqa: E402


def cruise_definition(loggers=None):
    """A cruise definition with loggers 'gyr1' and 'met', each with an
    unrunnable 'off' config. loggers maps a logger to extra keys for its
    definition, e.g. {'gyr1': {'deadman_seconds': 5}}."""
    loggers = loggers or {}
    return {
        'cruise': {'id': 'TEST'},
        'loggers': {name: {'configs': [f'{name}->off'], **loggers.get(name, {})}
                    for name in ('gyr1', 'met')},
        'modes': {'off': {'gyr1': 'gyr1->off', 'met': 'met->off'}},
        'default_mode': 'off',
        'configs': {'gyr1->off': {}, 'met->off': {}},
    }


class FakeRunner:
    """Stands in for a LoggerRunner: alive, with whatever reader status the
    test gives it."""

    def __init__(self, status=None, started_at=None, alive=True):
        self.status = status
        self.started_at = started_at if started_at is not None else time.time()
        self.alive = alive

    def reader_status(self):
        return self.status

    def is_runnable(self):
        return True

    def is_alive(self):
        return self.alive

    def is_failed(self):
        return False

    def quit(self):
        pass


class RecordingJournal:
    def __init__(self):
        self.entries = []

    def record(self, event, **fields):
        self.entries.append((event, fields))

    def events(self):
        return [event for event, _ in self.entries]


################################################################################
class TestDeadman(unittest.TestCase):

    def make_manager(self, loggers=None, **kwargs):
        api = InMemoryServerAPI()
        api.load_configuration(cruise_definition(loggers))
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        manager = LoggerManager(api=api, interval=0.1, state_journal=None,
                                stderr_file_pattern=temp_dir.name + '/{logger}.stderr',
                                **kwargs)
        manager.loggers = api.get_loggers()
        manager.journal = RecordingJournal()
        return manager

    def set_runner(self, manager, logger, runner):
        manager.logger_states[logger] = LoggerState(
            config={'name': f'{logger}->on', 'readers': {}}, runner=runner)

    def status(self, manager, logger='gyr1'):
        return manager.get_status()[logger]

    ############################
    def test_activity_fields(self):
        now = time.time()
        manager = self.make_manager()
        self.set_runner(manager, 'gyr1', FakeRunner({
            'records': [10, 5], 'last_received': [now - 2, now - 0.5],
            'eof': [False, True]}))
        status = self.status(manager)

        self.assertEqual(status['status'], 'RUNNING')
        self.assertEqual(status['records'], 15)
        self.assertAlmostEqual(status['seconds_since_data'], 0.5, delta=0.2)
        self.assertIsNone(status['data_status'])  # no deadman_seconds set
        self.assertEqual([r['records'] for r in status['readers']], [10, 5])
        self.assertAlmostEqual(status['readers'][0]['seconds_since_data'], 2, delta=0.2)
        self.assertEqual([r['eof'] for r in status['readers']], [False, True])

    ############################
    def test_no_report_yet(self):
        manager = self.make_manager()
        self.set_runner(manager, 'gyr1', FakeRunner(None))
        status = self.status(manager)
        self.assertEqual(status['records'], 0)
        self.assertIsNone(status['seconds_since_data'])
        self.assertEqual(status['readers'], [])

    ############################
    def test_not_running_has_no_activity_fields(self):
        manager = self.make_manager(deadman_seconds=5)
        self.set_runner(manager, 'gyr1', FakeRunner(alive=False))
        status = self.status(manager)
        self.assertEqual(status['status'], 'STARTING')
        for field in ('records', 'seconds_since_data', 'data_status', 'readers'):
            self.assertIsNone(status[field], field)

    ############################
    def test_ok_and_stale(self):
        now = time.time()
        manager = self.make_manager(deadman_seconds=5)
        runner = FakeRunner({'records': [3], 'last_received': [now - 1], 'eof': [False]})
        self.set_runner(manager, 'gyr1', runner)
        self.assertEqual(self.status(manager)['data_status'], 'OK')

        runner.status = {'records': [3], 'last_received': [now - 7], 'eof': [False]}
        self.assertEqual(self.status(manager)['data_status'], 'STALE')

    ############################
    def test_allows_for_status_interval(self):
        """A logger reports its reads only every STATUS_INTERVAL seconds, so
        it isn't STALE until that long after deadman_seconds."""
        manager = self.make_manager(deadman_seconds=5)
        age = 5 + STATUS_INTERVAL / 2
        runner = FakeRunner({'records': [3], 'last_received': [time.time() - age],
                             'eof': [False]})
        self.set_runner(manager, 'gyr1', runner)
        self.assertEqual(self.status(manager)['data_status'], 'OK')

    ############################
    def test_stays_stale_until_data_resumes(self):
        """After going STALE, a logger stays STALE when one record arrives,
        and is OK again once another follows within deadman_seconds."""
        manager = self.make_manager(deadman_seconds=5)
        runner = FakeRunner({'records': [3], 'last_received': [time.time() - 10],
                             'eof': [False]})
        self.set_runner(manager, 'gyr1', runner)
        self.assertEqual(self.status(manager)['data_status'], 'STALE')

        runner.status = {'records': [4], 'last_received': [time.time()], 'eof': [False]}
        status = self.status(manager)
        self.assertEqual(status['data_status'], 'STALE')
        self.assertEqual(status['seconds_since_data'], 0)
        self.assertEqual(self.status(manager)['data_status'], 'STALE')  # no new record

        runner.status = {'records': [5], 'last_received': [time.time()], 'eof': [False]}
        self.assertEqual(self.status(manager)['data_status'], 'OK')

    ############################
    def test_borderline_sensor_does_not_flap(self):
        """A sensor whose every gap is longer than the threshold goes STALE
        once and stays STALE, though each record briefly makes it fresh."""
        manager = self.make_manager(deadman_seconds=5)
        runner = FakeRunner({'records': [1], 'last_received': [time.time() - 10],
                             'eof': [False]})
        self.set_runner(manager, 'gyr1', runner)
        self.assertEqual(self.status(manager)['data_status'], 'STALE')
        seen = []
        for records in range(2, 6):
            runner.status = {'records': [records], 'last_received': [time.time()],
                             'eof': [False]}
            seen.append(self.status(manager)['data_status'])
            runner.status['last_received'] = [time.time() - 10]
            seen.append(self.status(manager)['data_status'])
        self.assertEqual(set(seen), {'STALE'})

    ############################
    def test_no_data_until_data_resumes(self):
        manager = self.make_manager(deadman_seconds=5)
        runner = FakeRunner({'records': [0], 'last_received': [None], 'eof': [False]},
                            started_at=time.time() - 10)
        self.set_runner(manager, 'gyr1', runner)
        self.assertEqual(self.status(manager)['data_status'], 'NO_DATA')

        runner.status = {'records': [1], 'last_received': [time.time()], 'eof': [False]}
        self.assertEqual(self.status(manager)['data_status'], 'NO_DATA')
        runner.status = {'records': [2], 'last_received': [time.time()], 'eof': [False]}
        self.assertEqual(self.status(manager)['data_status'], 'OK')

    ############################
    def test_not_running_clears_held_status(self):
        """A logger that stops running doesn't carry STALE into its restart."""
        manager = self.make_manager(deadman_seconds=5)
        runner = FakeRunner({'records': [3], 'last_received': [time.time() - 10],
                             'eof': [False]})
        self.set_runner(manager, 'gyr1', runner)
        self.assertEqual(self.status(manager)['data_status'], 'STALE')

        runner.alive = False
        self.assertIsNone(self.status(manager)['data_status'])
        runner.alive = True
        runner.status = {'records': [0], 'last_received': [None], 'eof': [False]}
        runner.started_at = time.time()
        self.assertEqual(self.status(manager)['data_status'], 'OK')

    ############################
    def test_restart_while_held_counts_from_zero(self):
        """A restart between polls resets the record count; data resumes once
        the new process has read two records."""
        manager = self.make_manager(deadman_seconds=5)
        runner = FakeRunner({'records': [100], 'last_received': [time.time() - 10],
                             'eof': [False]})
        self.set_runner(manager, 'gyr1', runner)
        self.assertEqual(self.status(manager)['data_status'], 'STALE')

        runner.status = {'records': [101], 'last_received': [time.time()], 'eof': [False]}
        self.assertEqual(self.status(manager)['data_status'], 'STALE')
        runner.status = {'records': [1], 'last_received': [time.time()], 'eof': [False]}
        self.assertEqual(self.status(manager)['data_status'], 'STALE')
        runner.status = {'records': [2], 'last_received': [time.time()], 'eof': [False]}
        self.assertEqual(self.status(manager)['data_status'], 'OK')

    ############################
    def test_no_data(self):
        """A logger that has read nothing is OK until deadman_seconds after it
        started, then NO_DATA."""
        manager = self.make_manager(deadman_seconds=5)
        runner = FakeRunner({'records': [0], 'last_received': [None], 'eof': [False]},
                            started_at=time.time() - 1)
        self.set_runner(manager, 'gyr1', runner)
        self.assertEqual(self.status(manager)['data_status'], 'OK')

        runner.started_at = time.time() - 7
        self.assertEqual(self.status(manager)['data_status'], 'NO_DATA')

    ############################
    def test_per_logger_override(self):
        now = time.time()
        manager = self.make_manager(loggers={'gyr1': {'deadman_seconds': 2}},
                                    deadman_seconds=30)
        for logger in ('gyr1', 'met'):
            self.set_runner(manager, logger, FakeRunner(
                {'records': [1], 'last_received': [now - 10], 'eof': [False]}))
        self.assertEqual(self.status(manager, 'gyr1')['data_status'], 'STALE')
        self.assertEqual(self.status(manager, 'met')['data_status'], 'OK')

    ############################
    def test_per_logger_only(self):
        """With no global default, only loggers that set their own are checked."""
        now = time.time()
        manager = self.make_manager(loggers={'gyr1': {'deadman_seconds': 2}})
        for logger in ('gyr1', 'met'):
            self.set_runner(manager, logger, FakeRunner(
                {'records': [1], 'last_received': [now - 10], 'eof': [False]}))
        self.assertEqual(self.status(manager, 'gyr1')['data_status'], 'STALE')
        self.assertIsNone(self.status(manager, 'met')['data_status'])

    ############################
    def test_bad_per_logger_value_falls_back(self):
        for value in (0, -3, 'soon'):
            with self.subTest(value=value):
                manager = self.make_manager(loggers={'gyr1': {'deadman_seconds': value}},
                                            deadman_seconds=30)
                self.assertEqual(manager._deadman_seconds('gyr1'), 30)

    ############################
    def test_string_number_from_a_template(self):
        manager = self.make_manager(loggers={'gyr1': {'deadman_seconds': '7.5'}})
        self.assertEqual(manager._deadman_seconds('gyr1'), 7.5)

    ############################
    def test_transitions_logged_and_journaled_once(self):
        now = time.time()
        manager = self.make_manager(deadman_seconds=5)
        runner = FakeRunner({'records': [3], 'last_received': [now - 1], 'eof': [False]})
        self.set_runner(manager, 'gyr1', runner)

        def send():
            manager._report_data_status(manager.get_status())

        send()
        self.assertEqual(manager.journal.events(), [])

        runner.status = {'records': [3], 'last_received': [now - 10], 'eof': [False]}
        with self.assertLogs(level='WARNING') as logs:
            send()
        self.assertIn('gyr1', logs.output[0])
        send()  # still stale: not recorded again
        self.assertEqual(manager.journal.events(), ['logger_data_stopped'])
        fields = manager.journal.entries[0][1]
        self.assertEqual(fields['logger'], 'gyr1')
        self.assertEqual(fields['data_status'], 'STALE')
        self.assertEqual(fields['deadman_seconds'], 5)

        # One record isn't enough to say the data has resumed...
        runner.status = {'records': [4], 'last_received': [time.time()], 'eof': [False]}
        send()
        self.assertEqual(manager.journal.events(), ['logger_data_stopped'])

        # ...a second one is
        runner.status = {'records': [5], 'last_received': [time.time()], 'eof': [False]}
        with self.assertLogs(level='WARNING'):
            send()
        self.assertEqual(manager.journal.events(),
                         ['logger_data_stopped', 'logger_data_resumed'])
        self.assertEqual(manager.journal.entries[1][1]['data_status_before'], 'STALE')

    ############################
    def test_reset_on_config_change(self):
        """A new config gets a new runner, so its counts start over."""
        manager = self.make_manager(deadman_seconds=5)
        self.set_runner(manager, 'gyr1', FakeRunner(
            {'records': [100], 'last_received': [time.time() - 10], 'eof': [False]}))
        self.assertEqual(self.status(manager)['data_status'], 'STALE')

        self.set_runner(manager, 'gyr1', FakeRunner(None))
        status = self.status(manager)
        self.assertEqual(status['records'], 0)
        self.assertEqual(status['data_status'], 'OK')


################################################################################
class TestDeadmanSecondsInServerAPIs(unittest.TestCase):
    """A logger's deadman_seconds reaches the manager through get_loggers()."""

    def test_in_memory(self):
        api = InMemoryServerAPI()
        api.load_configuration(cruise_definition({'gyr1': {'deadman_seconds': 10}}))
        self.assertEqual(api.get_loggers()['gyr1'].get('deadman_seconds'), 10)
        self.assertNotIn('deadman_seconds', api.get_loggers()['met'])

    def test_sqlite(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        api = SQLiteServerAPI(database_path=os.path.join(temp_dir.name, 'test.db'))
        api.load_configuration(cruise_definition({'gyr1': {'deadman_seconds': 10}}))
        self.assertEqual(api.get_loggers()['gyr1'].get('deadman_seconds'), 10)


################################################################################
class TestDeadmanWithRealLogger(unittest.TestCase):
    """End to end: a logger process's reads show up in get_status()."""

    def test_records_counted(self):
        warnings.simplefilter('ignore', ResourceWarning)
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        source = os.path.join(temp_dir.name, 'source.txt')
        writer = TextFileWriter(source)
        for i in range(5):
            writer.write(f'line {i}')

        api = InMemoryServerAPI()
        definition = cruise_definition({'gyr1': {'deadman_seconds': 60}})
        definition['loggers']['gyr1']['configs'].append('gyr1->on')
        definition['configs']['gyr1->on'] = {
            'readers': {'class': 'TextFileReader',
                        'kwargs': {'file_spec': source, 'interval': 0.01, 'tail': True}},
            'writers': {'class': 'TextFileWriter',
                        'kwargs': {'filename': os.path.join(temp_dir.name, 'dest.txt')}}}
        definition['modes']['on'] = {'gyr1': 'gyr1->on', 'met': 'met->off'}
        api.load_configuration(definition)
        manager = LoggerManager(api=api, interval=0.1, state_journal=None,
                                stderr_file_pattern=temp_dir.name + '/{logger}.stderr')
        self.addCleanup(manager.quit)
        manager.load_definition_from_api()
        api.set_active_mode('on')
        manager.update_configs()

        end_time = time.time() + 15
        while time.time() < end_time:
            status = manager.get_status()['gyr1']
            if status['records'] == 5:
                break
            time.sleep(0.1)
        self.assertEqual(status['status'], 'RUNNING')
        self.assertEqual(status['records'], 5)
        self.assertEqual(status['data_status'], 'OK')
        self.assertIsNotNone(status['seconds_since_data'])


################################################################################
if __name__ == '__main__':
    unittest.main(warnings='ignore')
