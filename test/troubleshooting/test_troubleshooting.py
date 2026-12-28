#!/usr/bin/env python3
"""The examples in test/troubleshooting/ fail on purpose, each in one
particular way that its comment describes (#843). These tests check that
they still do: a broken example that silently starts working, or fails some
other way, would teach the wrong thing.

Nothing here starts a logger. Each test builds only the part that fails -
the reader, the transform, the Listener's key check - so no test opens a
serial port, binds a port it keeps, or talks to a cached data server.
"""
import errno
import logging
import os
import socket
import unittest

import serial

from logger.listener.listen import ListenerFromLoggerConfig, component_from_config
from logger.utils.read_config import (check_one_logger_per_config,
                                      expand_cruise_definition, read_config)
from logger.utils.timestamp import cruise_date
from logger.utils.validate_config import ConfigValidator

HERE = os.path.dirname(os.path.abspath(__file__))
CRUISE = os.path.join(HERE, 'troubleshooting_cruise.yaml')
RECORDS = os.path.join(HERE, 'unparseable_records.txt')


def load(name):
    """A definition as the web backend's load expands it."""
    return expand_cruise_definition(read_config(os.path.join(HERE, name)))


def errors_from_validate_config(path):
    """validate_config's errors for a file (warnings left out). It also logs
    what it finds; that's expected here, so it's kept out of the output."""
    logging.disable(logging.CRITICAL)
    try:
        _, problems = ConfigValidator().validate_file(path)
    finally:
        logging.disable(logging.NOTSET)
    return [p for p in problems if p.severity == 'error']


class TestTroubleshootingCruise(unittest.TestCase):
    """troubleshooting_cruise.yaml loads; its loggers then fail."""

    @classmethod
    def setUpClass(cls):
        cls.cruise = load('troubleshooting_cruise.yaml')
        cls.configs = cls.cruise['configs']

    def test_loads_and_starts_nothing(self):
        self.assertEqual(check_one_logger_per_config(self.cruise), [])
        self.assertEqual(self.cruise['default_mode'], 'off')
        self.assertEqual(set(self.cruise['modes']), {'off', 'broken'})
        for logger, config in self.cruise['modes']['off'].items():
            self.assertEqual(config, f'{logger}-off')
        for logger, config in self.cruise['modes']['broken'].items():
            self.assertEqual(config, f'{logger}-on')

    def test_validate_config_finds_nothing_wrong(self):
        """The loggers fail when they run; the definition itself is valid."""
        self.assertEqual(errors_from_validate_config(CRUISE), [])

    def test_missing_port(self):
        spec = self.configs['missing_port-on']['readers']
        with self.assertLogs(level=logging.CRITICAL):
            with self.assertRaisesRegex(serial.SerialException,
                                        'could not open port /tmp/tty_does_not_exist'):
                component_from_config(spec)

    def test_unparseable(self):
        config = self.configs['unparseable-on']
        self.assertEqual(config['readers']['kwargs']['file_spec'],
                         'test/troubleshooting/unparseable_records.txt')
        transform = component_from_config(config['transforms'])
        with open(RECORDS) as records_file:
            records = [line.rstrip('\n') for line in records_file if line.strip()]
        self.assertEqual(len(records), 4)
        with self.assertLogs(level=logging.WARNING) as logs:
            parsed = [transform.transform(record) for record in records]
        # Nothing parses, so nothing would reach the cached data server
        self.assertEqual(parsed, [None] * len(records))
        output = '\n'.join(logs.output)
        self.assertIn('No formats matched', output)
        self.assertIn('Unrecognized data id "zzz9"', output)

    def test_port_clash(self):
        first = component_from_config(self.configs['port_clash_a-on']['readers'])
        second = component_from_config(self.configs['port_clash_b-on']['readers'])
        self.assertEqual(first.port, second.port)
        try:
            first_socket = first._open_socket()
        except OSError as e:
            self.skipTest(f'port {first.port} is in use here: {e}')
        try:
            with self.assertRaises(OSError) as raised:
                second._open_socket().close()
            self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        finally:
            first_socket.close()

    @unittest.skipUnless(hasattr(socket, 'SO_REUSEPORT'), 'no SO_REUSEPORT here')
    def test_port_clash_fixed_by_reuseport(self):
        """The fix the comment gives: reuseport on both readers."""
        sockets = []
        try:
            for name in ['port_clash_a-on', 'port_clash_b-on']:
                spec = self.configs[name]['readers']
                spec = dict(spec, kwargs=dict(spec['kwargs'], reuseport=True))
                try:
                    sockets.append(component_from_config(spec)._open_socket())
                except OSError as e:
                    if not sockets:
                        self.skipTest(f'port in use here: {e}')
                    raise
            self.assertEqual(len(sockets), 2)
        finally:
            for s in sockets:
                s.close()


class TestDefinitionsThatFailToLoad(unittest.TestCase):
    """The fails_to_load_*.yaml definitions are refused when loaded."""

    def test_shared_config(self):
        message = ("Config 'gyr-on' is listed by loggers gyr1, gyr2: each config "
                   "may belong to only one logger")
        with self.assertRaisesRegex(ValueError, message):
            load('fails_to_load_shared_config.yaml')
        errors = errors_from_validate_config(
            os.path.join(HERE, 'fails_to_load_shared_config.yaml'))
        self.assertTrue(any(message in e.message for e in errors),
                        [str(e) for e in errors])

    def test_unknown_config(self):
        message = ("Config 'gyr1-net' for logger 'gyr1' in mode 'on' not found "
                   "in top-level configs")
        with self.assertRaisesRegex(ValueError, message):
            load('fails_to_load_unknown_config.yaml')
        errors = errors_from_validate_config(
            os.path.join(HERE, 'fails_to_load_unknown_config.yaml'))
        self.assertTrue(any(message in e.message for e in errors),
                        [str(e) for e in errors])

    def test_typo_key(self):
        """Refused at load since #851, naming the config and its logger; and
        the Listener would refuse the config too, had it got that far."""
        message = "Config 'gyr1-on' \\(logger 'gyr1'\\): unknown key 'writer'"
        with self.assertRaisesRegex(ValueError, message):
            load('fails_to_load_typo_key.yaml')
        errors = errors_from_validate_config(
            os.path.join(HERE, 'fails_to_load_typo_key.yaml'))
        self.assertTrue(any("unknown key 'writer'" in e.message for e in errors),
                        [str(e) for e in errors])
        definition = read_config(os.path.join(HERE, 'fails_to_load_typo_key.yaml'))
        config = definition['configs']['gyr1-on']
        with self.assertRaisesRegex(ValueError, 'unknown key "writer"'):
            ListenerFromLoggerConfig(config)

    def test_bad_date_is_the_only_mistake(self):
        """Both consoles refuse 'start: soon' when it's loaded (the React
        backend in its own tests, since it isn't importable here), and
        validate_config reports it, and nothing else (#853)."""
        definition = load('fails_to_load_bad_date.yaml')
        self.assertEqual(definition['cruise']['start'], 'soon')
        self.assertEqual(check_one_logger_per_config(definition), [])
        message = "Cruise start 'soon' isn't a date; use YYYY-MM-DD, e.g. 2026-01-05"
        with self.assertRaisesRegex(ValueError, message):
            cruise_date('start', definition['cruise']['start'])
        errors = errors_from_validate_config(
            os.path.join(HERE, 'fails_to_load_bad_date.yaml'))
        self.assertEqual([(e.path, e.message) for e in errors], [('cruise.start', message)])


if __name__ == '__main__':
    unittest.main()
