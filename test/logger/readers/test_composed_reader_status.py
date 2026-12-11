#!/usr/bin/env python3
"""Tests of ComposedReader.status(): per-reader record counts and the time
each reader last returned data (#765)."""

import time
import unittest

from logger.readers.composed_reader import ComposedReader  # noqa: E402
from logger.readers.reader import Reader  # noqa: E402
from logger.utils.das_record import DASRecord  # noqa: E402


class ListReader(Reader):
    """Return each of the given records in turn, then None."""

    def __init__(self, records, interval=0):
        super().__init__()
        self.records = list(records)
        self.interval = interval

    def read(self):
        time.sleep(self.interval)
        return self.records.pop(0) if self.records else None


class DropAllTransform:
    """A transform that drops every record."""

    def transform(self, record):
        return None


################################################################################
class TestComposedReaderStatus(unittest.TestCase):

    def read_all(self, reader):
        records = []
        while True:
            record = reader.read()
            if record is None:
                return records
            records.append(record)

    ############################
    def test_nothing_read_yet(self):
        reader = ComposedReader([ListReader(['a']), ListReader(['b'])])
        self.assertEqual(reader.status(), {'records': [0, 0],
                                           'last_received': [None, None],
                                           'eof': [False, False]})

    ############################
    def test_single_reader(self):
        reader = ComposedReader(ListReader(['a', '', 'b', [], ['c', 'd']]))
        before = time.time()
        self.read_all(reader)
        status = reader.status()

        # '' and [] hold no data, so aren't counted
        self.assertEqual(status['records'], [3])
        self.assertGreaterEqual(status['last_received'][0], before)
        self.assertLessEqual(status['last_received'][0], time.time())
        self.assertEqual(status['eof'], [True])

    ############################
    def test_records_without_a_length_count(self):
        record = DASRecord(data_id='gyr1', fields={'heading': 1.0})
        reader = ComposedReader(ListReader([record, record]))
        self.read_all(reader)
        self.assertEqual(reader.status()['records'], [2])

    ############################
    def test_several_readers(self):
        reader = ComposedReader([ListReader(['a1', 'a2', 'a3']),
                                 ListReader(['b1']),
                                 ListReader([])])
        records = self.read_all(reader)
        self.assertEqual(sorted(records), ['a1', 'a2', 'a3', 'b1'])

        status = reader.status()
        self.assertEqual(status['records'], [3, 1, 0])
        self.assertIsNotNone(status['last_received'][0])
        self.assertIsNotNone(status['last_received'][1])
        self.assertIsNone(status['last_received'][2])
        self.assertEqual(status['eof'], [True, True, True])

    ############################
    def test_counted_before_transforms(self):
        """A record a transform drops was still received."""
        reader = ComposedReader(ListReader(['a', 'b']),
                                transforms=[DropAllTransform()])
        self.assertIsNone(reader.read())  # 'a', dropped
        self.assertEqual(reader.status()['records'], [1])

    ############################
    def test_status_is_a_copy(self):
        reader = ComposedReader(ListReader(['a']))
        status = reader.status()
        reader.read()
        self.assertEqual(status['records'], [0])


################################################################################
if __name__ == '__main__':
    unittest.main(warnings='ignore')
