#!/usr/bin/env python3

import re
import unittest

from logger.utils import timestamp   # noqa: E402


class TestTimestamp(unittest.TestCase):

    def test_timestamp(self):
        self.assertAlmostEqual(timestamp.timestamp(timestamp.time_str()),
                               timestamp.timestamp(), places=1)
        self.assertEqual(timestamp.timestamp('1970-01-01T00:00:10.0Z'), 10.0)

    def test_time_str(self):
        self.assertEqual(timestamp.time_str(1507810403.33),
                         '2017-10-12T12:13:23.330000Z')
        self.assertEqual(timestamp.time_str(1507810403.33, time_format='%H/%M'), '12/13')

    def test_date_str(self):
        self.assertEqual(timestamp.date_str(1507810403.33), '2017-10-12')
        self.assertEqual(timestamp.date_str(1507810403.33, date_format='%Y+%j'),
                         '2017+285')


class TestCruiseDate(unittest.TestCase):
    """cruise_date(): what both consoles accept as a cruise's start or end
    (#853). The React console's backend applies the same rule."""

    def test_accepted(self):
        import datetime as dt
        import yaml
        utc = dt.timezone.utc
        expected = dt.datetime(2026, 1, 5, tzinfo=utc)
        for label, value in (
                ('quoted', '2026-01-05'),
                ('unquoted YAML date', yaml.safe_load('start: 2026-01-05')['start']),
                ('ISO date and time', '2026-01-05T00:00:00Z'),
                ('naive datetime', dt.datetime(2026, 1, 5)),
                ('padded', ' 2026-01-05 ')):
            with self.subTest(form=label):
                self.assertEqual(timestamp.cruise_date('start', value), expected)

    def test_none_when_absent(self):
        for value in (None, ''):
            self.assertIsNone(timestamp.cruise_date('end', value))

    def test_refused(self):
        for value in ('soon', '2026-13-01', 20260105, ['2026-01-05']):
            with self.subTest(value=value):
                message = f"Cruise start {value!r} isn't a date; use YYYY-MM-DD, e.g. 2026-01-05"
                with self.assertRaisesRegex(ValueError, re.escape(message)):
                    timestamp.cruise_date('start', value)


if __name__ == '__main__':
    unittest.main()
