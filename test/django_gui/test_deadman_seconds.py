#!/usr/bin/env python3
"""
A logger's deadman_seconds reaches logger_manager through
DjangoServerAPI.get_loggers(), as it does through the SQLite and in-memory
APIs (#765).

It needs the django_gui tables, which only a test database made by
manage.py has (the migrations are generated at install time), so run it
with:

    python manage.py makemigrations django_gui   # if not installed
    python manage.py test test.django_gui.test_deadman_seconds
"""
import django
import os
import sys
import unittest

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'django_gui.settings')
django.setup()

from django.test import TestCase  # noqa: E402

from django_gui.django_server_api import DjangoServerAPI  # noqa: E402


def cruise_definition(deadman_seconds):
    """Loggers gyr1, met and pco2; gyr1's deadman_seconds is the one given,
    met has none, and pco2's is a string, as a template may leave it."""
    loggers = {name: {'configs': [f'{name}->off']} for name in ('gyr1', 'met', 'pco2')}
    loggers['gyr1']['deadman_seconds'] = deadman_seconds
    loggers['pco2']['deadman_seconds'] = '200'
    return {
        'cruise': {'id': 'TEST'},
        'loggers': loggers,
        'modes': {'off': {name: f'{name}->off' for name in loggers}},
        'default_mode': 'off',
        'configs': {f'{name}->off': {} for name in loggers},
    }


@unittest.skipUnless('test' in sys.argv, 'test_deadman_seconds.py must be run with '
                     '"python manage.py test test.django_gui.test_deadman_seconds"')
class TestDjangoDeadmanSeconds(TestCase):

    def loggers(self, deadman_seconds):
        api = DjangoServerAPI()
        api.load_configuration(cruise_definition(deadman_seconds))
        return api.get_loggers()

    def test_passed_through(self):
        loggers = self.loggers(10)
        self.assertEqual(loggers['gyr1']['deadman_seconds'], 10)
        self.assertEqual(loggers['pco2']['deadman_seconds'], 200)
        self.assertIsNone(loggers['met']['deadman_seconds'])
        self.assertEqual(loggers['gyr1']['configs'], ['gyr1->off'])

    def test_unusable_value_is_stored_as_none(self):
        """logger_manager treats None as 'use the default', as it would the
        unusable value itself."""
        self.assertIsNone(self.loggers('soon')['gyr1']['deadman_seconds'])
