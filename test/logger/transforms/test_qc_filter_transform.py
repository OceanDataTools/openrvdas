#!/usr/bin/env python3

import logging
import unittest

from logger.transforms.qc_filter_transform import QCFilterTransform  # noqa: E402
from logger.transforms.parse_transform import ParseTransform  # noqa: E402

# flake8: noqa E501  - don't worry about long lines in sample data

LINES = """grv1 2017-11-04T05:12:21.018622Z 01:025876 00
grv1 2017-11-04T05:12:21.273413Z 01:022013 00
grv1 2017-11-04T05:12:21.528747Z 01:021077 00
grv1 2017-11-04T05:12:21.784089Z 01:023624 00
grv1 2017-11-04T05:12:22.034195Z 01:027210 00
grv1 2017-11-04T05:12:22.285414Z 01:029279 00
grv1 2017-11-04T05:12:22.538658Z 01:028207 00
grv1 2017-11-04T05:12:22.794031Z 01:024334 00
grv1 2017-11-04T05:12:23.044427Z 01:020168 00
grv1 2017-11-04T05:12:23.298491Z 01:019470 00""".split('\n')


class TestQCFilterTransform(unittest.TestCase):

    ############################
    def test_default(self):
        p = ParseTransform(field_patterns=['{Units:d}:{GravValue:d} {GravError:d}'])
        q = QCFilterTransform(bounds='GravValue:22000:23000,GravError::2')

        record = p.transform('grv1 2017-11-04T05:12:21.273413Z 01:022013 00')
        self.assertIsNone(q.transform(record))

        record = p.transform('grv1 2017-11-04T05:12:21.273413Z 01:022013 -5')
        self.assertIsNone(q.transform(record))

        record = p.transform('grv1 2017-11-04T05:12:21.273413Z 01:023013 00')
        with self.assertLogs(logging.getLogger(), logging.WARNING):
            self.assertEqual(q.transform(record),
                             'GravValue: 23013 > upper bound 23000.0')

        # GravValue is still out, so only GravError, newly out, is reported
        # (#717). (This used to compare two list.sort() results, which are
        # both None, so it checked nothing.)
        record = p.transform('grv1 2017-11-04T05:12:21.273413Z 01:023013 03')
        with self.assertLogs(logging.getLogger(), logging.WARNING):
            self.assertEqual(q.transform(record), 'GravError: 3 > upper bound 2.0')

    ############################
    def test_error(self):
        p = ParseTransform(
            field_patterns=['{LF:nc},{LFDepth:of},{LFValid:od},{HF:nc},{HFDepth:of},{HFValid:od},{SoundSpeed:og},{Latitude:f},{Longitude:f}'])
        q = QCFilterTransform(bounds='LFDepth:0:6000,HFDepth:0:5000')

        # Hand in a string rather than a dict
        record = 'knud 2017-11-04T05:12:21.981359Z'
        with self.assertLogs(logging.getLogger(), logging.WARNING):
            result = q.transform(record)
            self.assertEqual(result, None)

        # Parses, but has invalid value
        parsed = p.transform(
            'knud 2017-11-04T05:12:21.981359Z 3.5kHz,5146.29,0,,,,1500,-39.583558,-37.466183')
        with self.assertLogs(logging.getLogger(), logging.WARNING):
            result = q.transform(parsed)
            self.assertEqual(result, 'HFDepth: non-numeric value: "None"')

    ############################

    def test_message(self):
        q = QCFilterTransform(bounds='LFDepth:0:6000,HFDepth:0:5000',
                              message='The sky is falling!')
        record = {'LFDepth': 5999}
        self.assertEqual(q.transform(record), None)

        record = {'LFDepth': 6001}
        with self.assertLogs(logging.getLogger(), logging.WARNING):
            self.assertEqual(q.transform(record), 'The sky is falling!')


    ############################
    def test_stuck_value_reported_once(self):
        """A value that stays out of bounds is reported once, not once per
        record; going out again after recovering is reported again (#717)."""
        q = QCFilterTransform(bounds='Depth:0:6000')
        with self.assertLogs(level=logging.WARNING):
            self.assertEqual(q.transform({'Depth': 7000}), 'Depth: 7000 > upper bound 6000.0')
        with self.assertNoLogs(level=logging.WARNING):
            for depth in (7001, 7002, 9999):
                self.assertIsNone(q.transform({'Depth': depth}))
            self.assertIsNone(q.transform({'Depth': 10}))  # back within bounds
        with self.assertLogs(level=logging.WARNING):
            self.assertEqual(q.transform({'Depth': -1}), 'Depth: -1 < lower bound 0.0')

    def test_each_field_reported_as_it_goes_out(self):
        """Without a message, each field is reported when it goes out, and a
        field that stays out isn't repeated."""
        q = QCFilterTransform(bounds='A:0:10,B:0:10')
        self.assertEqual(q.transform({'A': 11, 'B': 5}), 'A: 11 > upper bound 10.0')
        self.assertIsNone(q.transform({'A': 12, 'B': 5}))
        self.assertEqual(q.transform({'A': 12, 'B': 11}), 'B: 11 > upper bound 10.0')
        # Both go out at once: both reported, in the order the bounds were given
        q = QCFilterTransform(bounds='A:0:10,B:0:10')
        self.assertEqual(q.transform({'B': -1, 'A': 11}),
                         'A: 11 > upper bound 10.0; B: -1 < lower bound 0.0')

    def test_message_once_per_excursion(self):
        """With a message, e.g. a logger manager command, it's sent once
        when anything goes out, and not again, even if another field goes
        out, until everything has recovered."""
        q = QCFilterTransform(bounds='A:0:10,B:0:10', message='set_active_mode safe')
        self.assertEqual(q.transform({'A': 11, 'B': 5}), 'set_active_mode safe')
        self.assertIsNone(q.transform({'A': 11, 'B': 11}))  # B goes out too
        self.assertIsNone(q.transform({'A': 5, 'B': 11}))   # A recovers, B still out
        self.assertIsNone(q.transform({'A': 5, 'B': 5}))    # all back
        self.assertEqual(q.transform({'A': 5, 'B': 99}), 'set_active_mode safe')

    def test_resume_message(self):
        """Sent once when every field is back within bounds, with or without
        a message, and never if nothing went out."""
        for message in ('set_active_mode safe', None):
            with self.subTest(message=message):
                q = QCFilterTransform(bounds='A:0:10,B:0:10', message=message,
                                      resume_message='set_active_mode underway')
                self.assertIsNone(q.transform({'A': 5, 'B': 5}))
                self.assertIsNotNone(q.transform({'A': 11, 'B': 11}))
                self.assertIsNone(q.transform({'A': 5, 'B': 11}))  # B still out
                self.assertEqual(q.transform({'A': 5, 'B': 5}), 'set_active_mode underway')
                self.assertIsNone(q.transform({'A': 5, 'B': 5}))

    def test_missing_field_isnt_recovery(self):
        q = QCFilterTransform(bounds='A:0:10,B:0:10', resume_message='ok again')
        self.assertIsNotNone(q.transform({'A': 11}))
        self.assertIsNone(q.transform({'B': 5}))        # A's state carries over
        self.assertIsNone(q.transform({'A': 12, 'B': 5}))
        self.assertEqual(q.transform({'A': 5}), 'ok again')

    def test_non_numeric_value_is_out_of_bounds(self):
        q = QCFilterTransform(bounds='A:0:10')
        self.assertEqual(q.transform({'A': 'n/a'}), 'A: non-numeric value: "n/a"')
        self.assertIsNone(q.transform({'A': None}))   # still out
        self.assertIsNone(q.transform({'A': 3}))

    def test_emit_every_record(self):
        """The previous behaviour, for anyone relying on it."""
        q = QCFilterTransform(bounds='A:0:10,B:0:10', emit_every_record=True,
                              resume_message='ok again')
        with self.assertLogs(level=logging.WARNING) as logs:
            self.assertEqual(q.transform({'A': 11, 'B': 5}), 'A: 11 > upper bound 10.0')
            self.assertEqual(q.transform({'A': 11, 'B': 11}),
                             'A: 11 > upper bound 10.0; B: 11 > upper bound 10.0')
        self.assertEqual(len(logs.output), 3)  # every violation, every record
        self.assertEqual(q.transform({'A': 5, 'B': 5}), 'ok again')
        q = QCFilterTransform(bounds='A:0:10', message='bad', emit_every_record=True)
        with self.assertLogs(level=logging.WARNING):
            self.assertEqual([q.transform({'A': 11}) for _ in range(3)], ['bad'] * 3)

    def test_stuck_sensor_sends_one_command(self):
        """The case in #717: a QC logger feeding a LoggerManagerWriter, with
        a sensor stuck out of range for 1,000 records, sends the command once."""
        q = QCFilterTransform(bounds='GravValue:22000:23000',
                              message='set_active_mode safe')
        outputs = [q.transform({'GravValue': 23500 + i}) for i in range(1000)]
        self.assertEqual([o for o in outputs if o is not None], ['set_active_mode safe'])


################################################################################
if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('-v', '--verbosity', dest='verbosity',
                        default=0, action='count',
                        help='Increase output verbosity')
    args = parser.parse_args()

    LOGGING_FORMAT = '%(asctime)-15s %(filename)s:%(lineno)d %(message)s'
    logging.basicConfig(format=LOGGING_FORMAT)

    LOG_LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}
    args.verbosity = min(args.verbosity, max(LOG_LEVELS))
    logging.getLogger().setLevel(LOG_LEVELS[args.verbosity])

    unittest.main(warnings='ignore')
