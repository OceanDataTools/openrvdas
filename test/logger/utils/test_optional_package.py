#!/usr/bin/env python3
"""Tests for readers, transforms and writers that need a package OpenRVDAS
doesn't install by default (#803): the message saying how to install it,
that each class raises it when its package is missing, and that each
names an extra that pyproject.toml defines."""

import os
import tomllib
import unittest
from unittest import mock

from logger.readers.modbus_serial_reader import ModBusSerialReader
from logger.readers.mqtt_reader import MQTTReader
from logger.readers.redis_reader import RedisReader
from logger.transforms.geofence_transform import GeofenceTransform
from logger.utils.optional_package import install_command, missing_package_message
from logger.writers.google_sheets_writer import GoogleSheetsWriter
from logger.writers.mqtt_writer import MQTTWriter
from logger.writers.redis_writer import RedisWriter

PYPROJECT = os.path.join(os.path.dirname(__file__), '..', '..', '..', 'pyproject.toml')

# Each class, the extra that installs its package, and the arguments it
# needs to be constructed
CLASSES = [
    (MQTTReader, 'mqtt', {'broker': 'localhost', 'channel': 'test'}),
    (MQTTWriter, 'mqtt', {'broker': 'localhost', 'channel': 'test'}),
    (RedisReader, 'redis', {'channel': 'test'}),
    (RedisWriter, 'redis', {'channel': 'test'}),
    (GeofenceTransform, 'geofence', {'latitude_field_name': 'Lat',
                                     'longitude_field_name': 'Lon'}),
    (GoogleSheetsWriter, 'google', {'sheet_name_or_id': 'test'}),
    (ModBusSerialReader, 'modbus', {'registers': '0:1'}),
]


class TestMessages(unittest.TestCase):
    def test_extra(self):
        # -e, so as not to replace the installer's editable install
        self.assertEqual(install_command('paho-mqtt', 'mqtt'), "pip install -e '.[mqtt]'")
        self.assertEqual(
            missing_package_message('MQTTReader', 'paho-mqtt', 'mqtt'),
            "MQTTReader needs the optional package paho-mqtt, which is not installed. "
            "From the OpenRVDAS directory, with its virtual environment active, "
            "run: pip install -e '.[mqtt]'")

    def test_several_packages(self):
        self.assertEqual(
            missing_package_message('GeofenceTransform', ['geopandas', 'shapely'], 'geofence'),
            "GeofenceTransform needs the optional packages geopandas and shapely, which are "
            "not installed. From the OpenRVDAS directory, with its virtual environment "
            "active, run: pip install -e '.[geofence]'")

    def test_no_extra(self):
        """A contrib module's package has no extra: plain pip."""
        self.assertEqual(
            missing_package_message('OneWireReader', 'pi1wire'),
            "OneWireReader needs the optional package pi1wire, which is not installed. "
            "With the OpenRVDAS virtual environment active, run: pip install pi1wire")
        self.assertTrue(missing_package_message('BME280Reader', ['a', 'b']).endswith(
            'run: pip install a b'))


class TestClasses(unittest.TestCase):
    def test_raises_when_package_missing(self):
        """Constructing the class without its package raises the message,
        before it tries to use the package."""
        for cls, extra, kwargs in CLASSES:
            with self.subTest(cls=cls.__name__):
                message = missing_package_message(cls.__name__, 'some-package', extra)
                with mock.patch.object(cls, 'MISSING_PACKAGE', message):
                    with self.assertRaises(ModuleNotFoundError) as raised:
                        cls(**kwargs)
                self.assertEqual(str(raised.exception), message)

    def test_docstring_names_an_extra_that_exists(self):
        with open(PYPROJECT, 'rb') as f:
            extras = tomllib.load(f)['project']['optional-dependencies']
        for cls, extra, kwargs in CLASSES:
            with self.subTest(cls=cls.__name__):
                self.assertIn(extra, extras)
                self.assertIn(f"pip install -e '.[{extra}]'", cls.__doc__)


if __name__ == '__main__':
    unittest.main()
