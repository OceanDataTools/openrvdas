#!/usr/bin/env python3
"""Tests for LoggerManagerWriter: which server API each 'database' choice
builds, and which records it passes on as commands.

The API classes are replaced with stand-ins, built on InMemoryServerAPI,
so no test opens a real database or needs the web backend's packages.
"""
import importlib
import logging
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import yaml

from logger.utils.validate_config import ConfigValidator
from logger.writers.logger_manager_writer import LoggerManagerWriter
from server.in_memory_server_api import InMemoryServerAPI


def fake_api_module(class_name):
    """A module holding a stand-in API class, recording that it was built."""
    module = types.ModuleType('fake_' + class_name)

    class FakeAPI(InMemoryServerAPI):
        built = 0

        def __init__(self):
            super().__init__()
            FakeAPI.built += 1

    FakeAPI.__name__ = class_name
    setattr(module, class_name, FakeAPI)
    return module, FakeAPI


class TestDatabaseChoice(unittest.TestCase):

    def assert_builds(self, database, module_name, class_name):
        module, fake = fake_api_module(class_name)
        with mock.patch.dict(sys.modules, {module_name: module}):
            writer = LoggerManagerWriter(database=database)
        self.assertEqual(fake.built, 1)
        self.assertIsInstance(writer.command_parser.api, fake)

    def test_fastapi(self):
        """The React UI's backend, as for 'logger_manager --database fastapi'."""
        self.assert_builds('fastapi', 'server.fastapi_server_api', 'FastAPIServerAPI')

    def test_django(self):
        self.assert_builds('django', 'django_gui.django_server_api', 'DjangoServerAPI')

    def test_sqlite(self):
        self.assert_builds('sqlite', 'server.sqlite_server_api', 'SQLiteServerAPI')

    def test_memory(self):
        self.assert_builds('memory', 'server.in_memory_server_api', 'InMemoryServerAPI')

    def test_unknown_database_lists_the_choices(self):
        with self.assertRaisesRegex(ValueError, r'\[fastapi, django, memory, sqlite\]'):
            LoggerManagerWriter(database='postgres')

    def test_database_or_api_but_not_both(self):
        with self.assertRaisesRegex(ValueError, 'not both'):
            LoggerManagerWriter(database='memory', api=InMemoryServerAPI())
        with self.assertRaisesRegex(ValueError, 'Must specify one of'):
            LoggerManagerWriter()


class TestWrite(unittest.TestCase):

    def writer(self, **kwargs):
        writer = LoggerManagerWriter(api=InMemoryServerAPI(), **kwargs)
        writer.command_parser = mock.Mock()
        return writer

    def commands(self, writer):
        return [c.args[0] for c in writer.command_parser.process_command.call_args_list]

    def test_passes_commands_on(self):
        writer = self.writer()
        writer.write('set_active_mode no_write')
        self.assertEqual(self.commands(writer), ['set_active_mode no_write'])

    def test_semicolons_separate_commands(self):
        writer = self.writer()
        writer.write('set_active_mode off;set_active_mode no_write')
        self.assertEqual(self.commands(writer),
                         ['set_active_mode off', 'set_active_mode no_write'])

    def test_allowed_prefixes(self):
        writer = self.writer(allowed_prefixes=['set_active_mode '])
        with self.assertLogs(level='ERROR'):
            writer.write('quit')
        writer.write('set_active_mode no_write')
        self.assertEqual(self.commands(writer), ['set_active_mode no_write'])

    def test_sleep(self):
        writer = self.writer()
        with mock.patch('logger.writers.logger_manager_writer.time.sleep') as sleep:
            writer.write('sleep 2.5')
        sleep.assert_called_once_with(2.5)
        self.assertEqual(self.commands(writer), [])


class TestGeofenceExample(unittest.TestCase):
    """The sample geofence logger in this module's docstring and in
    GeofenceTransform's is the same, and is a valid config (#858). It had
    drifted into one that couldn't work: a stray comma, a reader of raw
    records, field names and modes that existed nowhere."""

    @staticmethod
    def example(module):
        docstring = importlib.import_module(module).__doc__
        return docstring.split('```\n')[1]

    def test_both_docstrings_carry_the_same_example(self):
        self.assertEqual(self.example('logger.writers.logger_manager_writer'),
                         self.example('logger.transforms.geofence_transform'))

    def test_example_is_a_valid_config(self):
        text = self.example('logger.writers.logger_manager_writer')
        config = yaml.safe_load(text)
        self.assertEqual(config['readers']['class'], 'CachedDataReader')
        transform = config['transforms'][0]['kwargs']
        self.assertEqual(transform['latitude_field_name'], 'SeapLatitude')
        self.assertEqual(transform['longitude_field_name'], 'SeapLongitude')
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, 'geofence.yaml')
            with open(path, 'w') as f:
                f.write(text)
            logging.disable(logging.CRITICAL)
            try:
                _, problems = ConfigValidator().validate_file(path)
            finally:
                logging.disable(logging.NOTSET)
        self.assertEqual([str(p) for p in problems if p.severity == 'error'], [])


if __name__ == '__main__':
    unittest.main()
