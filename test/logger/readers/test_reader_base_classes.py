#!/usr/bin/env python3
"""Readers and writers inherit Reader or Writer, so they accept the
arguments every component takes (quiet, encoding, mirror_to) and get the
shared behaviour, such as being closed at shutdown. SealogReader,
WebsocketReader and the contrib Raspberry Pi readers didn't, and their
constructors raised TypeError on quiet or mirror_to."""

import ast
import glob
import os
import sys
import unittest
from unittest import mock

from logger.readers.reader import Reader
from logger.writers.writer import Writer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))


class Sink(Writer):
    def write(self, record):
        pass


def classes_without_base(directories, suffix):
    """Return 'file: Class' for each class named ...<suffix> in the .py
    files under directories whose bases don't include a class named
    ...<suffix> (or BaseModule, for Reader and Writer themselves)."""
    found = []
    for directory in directories:
        pattern = os.path.join(REPO_ROOT, directory, '**', '*.py')
        for path in glob.glob(pattern, recursive=True):
            if os.path.basename(path).startswith('test_'):
                continue
            with open(path) as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef) or not node.name.endswith(suffix):
                    continue
                base_names = [getattr(base, 'id', getattr(base, 'attr', ''))
                              for base in node.bases]
                if not any(name.endswith(suffix) or name == 'BaseModule'
                           for name in base_names):
                    found.append(f'{os.path.relpath(path, REPO_ROOT)}: {node.name}')
    return found


class TestBaseClasses(unittest.TestCase):
    def test_every_reader_is_a_reader(self):
        self.assertEqual(classes_without_base(
            ['logger/readers', 'contrib/raspberrypi/readers'], 'Reader'), [])

    def test_every_writer_is_a_writer(self):
        self.assertEqual(classes_without_base(['logger/writers'], 'Writer'), [])

    def test_network_readers_take_the_standard_arguments(self):
        # Exported, so a config can name them without 'module:'
        from logger.readers import SealogReader, WebsocketReader
        for cls, kwargs in [(SealogReader, {'uri': 'ws://localhost:1'}),
                            (WebsocketReader, {'uri': 'localhost:1'})]:
            with self.subTest(cls=cls.__name__):
                reader = cls(**kwargs, quiet=True, mirror_to=Sink())
                self.assertIsInstance(reader, Reader)
                self.assertTrue(reader.quiet)
                self.assertIsInstance(reader.mirror_to, Sink)

    def test_raspberry_pi_readers_take_the_standard_arguments(self):
        # Stand-ins for the hardware libraries they import
        hardware = {name: mock.MagicMock() for name in
                    ('board', 'adafruit_bme280', 'adafruit_bme280.basic',
                     'adafruit_bme680', 'pi1wire')}
        with mock.patch.dict(sys.modules, hardware):
            from contrib.raspberrypi.readers.bme280_reader import BME280Reader
            from contrib.raspberrypi.readers.bme688_reader import BME688Reader
            from contrib.raspberrypi.readers.onewire_reader import OneWireReader
            for cls in (BME280Reader, BME688Reader, OneWireReader):
                with self.subTest(cls=cls.__name__):
                    reader = cls(quiet=True, mirror_to=Sink())
                    self.assertIsInstance(reader, Reader)
                    self.assertTrue(reader.quiet)
                    self.assertIsInstance(reader.mirror_to, Sink)


if __name__ == '__main__':
    unittest.main()
