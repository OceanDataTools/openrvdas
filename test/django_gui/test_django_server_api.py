#!/usr/bin/env python3

"""Note: the Django tests don't run properly when run via normal unittesting, so we need to run them
via "./manage.py test". Disabled until we figure out how to force it to use the test database.
"""

import copy
import logging
import os
import sys
import unittest

# Django is an optional extra ("pip install '.[web]'"); skip rather than
# error out at collection time if it isn't installed.
try:
    import django
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'django_gui.settings')
    django.setup()

    from django.test import TestCase  # noqa: E402
    from django_gui.django_server_api import DjangoServerAPI  # noqa: E402
except ImportError:
    raise unittest.SkipTest(
        "Django not installed; run: pip install '.[web]'")

sample_test_0 = {
    "cruise": {
        "id": "test_0",
        "start": "2017-01-01",
        "end": "2017-02-01"
    },
    "loggers": {
        "knud": {
            "configs": ["knud-off", "knud-net", "knud-net/file"]
        },
        "gyr1": {
            "configs": ["gyr1-off",  "gyr1-net", "gyr1-net/file"]
        },
        "mwx1": {
            "configs": ["mwx1-off", "mwx1-net",  "mwx1-net/file"]
        },
        "s330": {
            "configs": ["s330-off", "s330-net", "s330-net/file"]
        }
    },
    "modes": {
        "off": {
            "knud": "knud-off",
            "gyr1": "gyr1-off",
            "mwx1": "mwx1-off",
            "s330": "s330-off"
        },
        "port": {
            "knud": "knud-off",
            "gyr1": "gyr1-net",
            "mwx1": "mwx1-net",
            "s330": "s330-off"
        },
        "underway": {
            "knud": "knud-net/file",
            "gyr1": "gyr1-net/file",
            "mwx1": "mwx1-net/file",
            "s330": "s330-net/file"
        }
    },
    "default_mode": "off",
    "configs": {
        "knud-off": {},
        "gyr1-off": {},
        "mwx1-off": {},
        "s330-off": {},
        "knud-net": {"knud": "config knud-net"},
        "gyr1-net": {"gyr1": "config gyr1-net"},
        "mwx1-net": {"mwx1": "config mwx1-net"},
        "s330-net": {"s330": "config s330-net"},
        "knud-net/file": {"knud": "config knud-net/file"},
        "gyr1-net/file": {"gyr1": "config gyr1-net/file"},
        "mwx1-net/file": {"mwx1": "config mwx1-net/file"},
        "s330-net/file": {"s330": "config s330-net/file"}
    }
}

sample_test_1 = {
    "cruise": {
        "id": "test_1",
        "start": "2017-01-01",
        "end": "2017-02-01"
    },
    "loggers": {
        "knud": {
            "configs": ["knud-off", "knud-net", "knud-net/file"]
        },
        "gyr1": {
            "configs": ["gyr1-off",  "gyr1-net", "gyr1-net/file"]
        },
        "mwx1": {
            "configs": ["mwx1-off", "mwx1-net",  "mwx1-net/file"]
        },
        "s330": {
            "configs": ["s330-off", "s330-net", "s330-net/file"]
        }
    },
    "modes": {
        "off": {
            "knud": "knud-off",
            "gyr1": "gyr1-off",
            "mwx1": "mwx1-off",
            "s330": "s330-off"
        },
        "port": {
            "knud": "knud-off",
            "gyr1": "gyr1-net",
            "mwx1": "mwx1-net",
            "s330": "s330-off"
        },
        "underway": {
            "knud": "knud-net/file",
            "gyr1": "gyr1-net/file",
            "mwx1": "mwx1-net/file",
            "s330": "s330-net/file"
        }
    },
    "default_mode": "off",
    "configs": {
        "knud-off": {},
        "gyr1-off": {},
        "mwx1-off": {},
        "s330-off": {},
        "knud-net": {"knud": "config knud-net"},
        "gyr1-net": {"gyr1": "config gyr1-net"},
        "mwx1-net": {"mwx1": "config mwx1-net"},
        "s330-net": {"s330": "config s330-net"},
        "knud-net/file": {"knud": "config knud-net/file"},
        "gyr1-net/file": {"gyr1": "config gyr1-net/file"},
        "mwx1-net/file": {"mwx1": "config mwx1-net/file"},
        "s330-net/file": {"s330": "config s330-net/file"}
    }
}


################################################################################
class TestDjangoServerAPI(TestCase):
    ############################
    @unittest.skipUnless('test' in sys.argv, 'test_django_server_api.py must be run by running '
                                             '"./manager.py test gui"')
    def test_basic(self):
        api = DjangoServerAPI()

        try:
            api.delete_configuration()
        except ValueError:
            pass
        try:
            api.delete_configuration()
        except ValueError:
            pass
        api.load_configuration(sample_test_0)

        self.assertEqual(api.get_modes(), ['off', 'port', 'underway'])
        self.assertEqual(api.get_active_mode(), None)
        self.assertEqual(api.get_default_mode(), 'off')
        api.set_active_mode('off')
        self.assertEqual(api.get_active_mode(), 'off')
        self.assertDictEqual(api.get_logger_configs(),
                             {'knud': {'name': 'knud-off'},
                              'gyr1': {'name': 'gyr1-off'},
                              'mwx1': {'name': 'mwx1-off'},
                              's330': {'name': 's330-off'}
                              })

        with self.assertRaises(ValueError):
            api.set_active_mode('invalid mode')

        api.set_active_mode('underway')
        self.assertEqual(api.get_active_mode(), 'underway')
        self.assertDictEqual(api.get_logger_configs(),
                             {'knud': {'knud': 'config knud-net/file',
                                       'name': 'knud-net/file'},
                              'gyr1': {'gyr1': 'config gyr1-net/file',
                                       'name': 'gyr1-net/file'},
                              'mwx1': {'mwx1': 'config mwx1-net/file',
                                       'name': 'mwx1-net/file'},
                              's330': {'s330': 'config s330-net/file',
                                       'name': 's330-net/file'}})

        with self.assertRaises(ValueError):
            api.get_logger_configs('invalid_mode')

        api.load_configuration(sample_test_1)

        self.assertEqual(api.get_logger_configs('port'),
                         {'gyr1': {'gyr1': 'config gyr1-net',
                                   'name': 'gyr1-net'},
                          'knud': {'name': 'knud-off'},
                          'mwx1': {'mwx1': 'config mwx1-net',
                                   'name': 'mwx1-net'},
                          's330': {'name': 's330-off'}
                          })
        self.assertDictEqual(api.get_loggers(),
                             {'knud': {
                                 'configs': ['knud-off', 'knud-net', 'knud-net/file'],
                                 'active': 'knud-off'
                             },
            'gyr1': {
                                 'configs': ['gyr1-off', 'gyr1-net', 'gyr1-net/file'],
                                 'active': 'gyr1-off'
                             },
            'mwx1': {
                                 'configs': ['mwx1-off', 'mwx1-net', 'mwx1-net/file'],
                                 'active': 'mwx1-off'
                             },
            's330': {
                                 'configs': ['s330-off', 's330-net', 's330-net/file'],
                                 'active': 's330-off'}
        })
        api.delete_configuration()
        self.assertEqual(api.get_configuration(), None)
        self.assertDictEqual(api.get_logger_configs(), {})

    ############################
    def test_refuses_a_config_shared_by_two_loggers(self):
        """Each config belongs to exactly one logger (#758). One 'off' listed
        by every logger used to load, then crash the first mode change with
        MultipleObjectsReturned; now it's refused at load."""
        api = DjangoServerAPI()
        try:
            api.delete_configuration()
        except ValueError:
            pass
        shared = {'loggers': {'gyr1': {'configs': ['off', 'gyr1-net']},
                              'mwx1': {'configs': ['off', 'mwx1-net']}},
                  'modes': {'off': {'gyr1': 'off', 'mwx1': 'off'},
                            'underway': {'gyr1': 'gyr1-net', 'mwx1': 'mwx1-net'}},
                  'default_mode': 'off',
                  'configs': {'off': {}, 'gyr1-net': {}, 'mwx1-net': {}}}
        with self.assertRaises(ValueError) as cm:
            api.load_configuration(shared)
        self.assertIn("Config 'off' is listed by loggers gyr1, mwx1", str(cm.exception))

    ############################
    def test_cruise_dates(self):
        """An unquoted YAML date, which YAML reads as a date object, used to
        fail with a TypeError; it loads now, as an ISO date and time does.
        A date that isn't one is refused with a message saying so (#853)."""
        import datetime
        api = DjangoServerAPI()
        for start in (datetime.date(2017, 1, 1), '2017-01-01T00:00:00Z', '2017-01-01'):
            with self.subTest(start=start):
                try:
                    api.delete_configuration()
                except ValueError:
                    pass
                definition = copy.deepcopy(sample_test_0)
                definition['cruise']['start'] = start
                api.load_configuration(definition)
                self.assertEqual(api.get_configuration()['start'].date(), datetime.date(2017, 1, 1))
        definition = copy.deepcopy(sample_test_0)
        definition['cruise']['start'] = 'soon'
        with self.assertRaisesRegex(ValueError, "Cruise start 'soon' isn't a date"):
            api.load_configuration(definition)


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
    logging.getLogger().setLevel(logging.DEBUG)
    unittest.main(warnings='ignore')

    from django.core.management import execute_from_command_line
    execute_from_command_line(['dummy', 'test', 'gui.test_django_server_api'])
