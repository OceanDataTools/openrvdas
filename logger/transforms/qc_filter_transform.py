#!/usr/bin/env python3
"""
TODO: option to intialize with a flag saying whether records will be
DASRecords or dictionary, or...?

"""

import logging

from typing import Union
from logger.utils.das_record import DASRecord  # noqa: E402
from logger.transforms.transform import Transform  # noqa: E402


################################################################################
#
class QCFilterTransform(Transform):
    """
    Transform that checks fields of passed DASRecords (or dicts) against
    bounds, and returns a message when a value goes out of bounds, and
    optionally another when all are back within them. Otherwise it returns
    None. Also warns if passed something other than a DASRecord or dict (or a
    list of them).

    By default it reports *transitions*, not every out-of-bounds record (#717):
    a sensor stuck at a bad value produces one message, not one per record.
    That matters when the message is a command, as with a LoggerManagerWriter
    sending 'set_active_mode safe': repeating it at the sensor's record rate
    would keep switching back any logger an operator had changed by hand.

    Sample logger that switches to a safe mode when the gravimeter's value
    goes out of range, and back when it recovers:
    ```
      readers:
        class: UDPReader
        kwargs:
          port: 6224
      transforms:
      - class: ParseTransform
        kwargs:
          definition_path: local/devices/devices.yaml
      - class: QCFilterTransform
        kwargs:
          bounds: GravValue:22000:23000
          message: set_active_mode safe
          resume_message: set_active_mode underway
      writers:
        class: LoggerManagerWriter
        kwargs:
          database: django
          allowed_prefixes:
            - 'set_active_mode '
    ```

    Note that this module is due to be replaced by a more general value
    matching transform, as per GitHub feature request:

    https://github.com/OceanDataTools/openrvdas/issues/406
    """
    def __init__(self, bounds, message=None, resume_message=None,
                 emit_every_record=False, **kwargs):
        """
        ```
        bounds   A comma-separated list of conditions of the format

                    <field_name>:<lower_bound>:<upper_bound>

                 Either <lower_bound> or <upper_bound> may be empty. A
                 non-numeric value counts as out of bounds.

        message  Optional string to output when a record goes from having all
                 its checked fields within bounds to having any out of them.
                 It's output once per excursion: not again until every field
                 is back within bounds and one goes out again.

                 Without a message, the output is a description of each field
                 that has just gone out of bounds, e.g.
                 'GravValue: 23013 > upper bound 23000.0'; a field that stays
                 out isn't reported again, but another that goes out is.

        resume_message
                 Optional string to output when every field that was out of
                 bounds is back within them.

        emit_every_record
                 If True, output the message (or the descriptions of every
                 out-of-bounds field) for every record that has any field out
                 of bounds, as this transform did before #717. resume_message
                 still applies.
        ```
        A field missing from a record leaves its state unchanged: it doesn't
        count as having come back within bounds.
        """
        super().__init__(**kwargs)  # processes 'quiet' and type hints

        self.message = message
        self.resume_message = resume_message
        self.emit_every_record = emit_every_record
        self.bounds = {}
        for condition in bounds.split(','):
            try:
                (var, lower_str, upper_str) = condition.split(':')
                lower = None if lower_str == '' else float(lower_str)
                upper = None if upper_str == '' else float(upper_str)
                self.bounds[var] = (lower, upper)
            except ValueError:
                raise ValueError('QCFilterTransform bounds must be colon-separated '
                                 'triples of field_name:lower_bound:upper_bound. '
                                 'Found "%s" instead.' % condition)

        # The fields currently out of bounds, as of the records seen so far
        self.out_of_bounds = set()

    ############################
    def _check(self, fields):
        """Return {field_name: description} for each bounded field in fields
        that's out of bounds, and the set of bounded fields that were present."""
        errors = {}
        present = set()
        for bound, (lower, upper) in self.bounds.items():
            if bound not in fields:
                continue
            present.add(bound)
            value = fields[bound]
            if not isinstance(value, (int, float)):
                errors[bound] = f'{bound}: non-numeric value: "{value}"'
            elif lower is not None and value < lower:
                errors[bound] = f'{bound}: {value} < lower bound {lower}'
            elif upper is not None and value > upper:
                errors[bound] = f'{bound}: {value} > upper bound {upper}'
        return errors, present

    ############################
    def transform(self, record: Union[DASRecord, dict]) -> str:
        """Has a value just gone out of bounds, or have all come back?"""

        # See if it's something we can process, and if not, try digesting
        if not self.can_process_record(record):  # inherited from BaseModule()
            return self.digest_record(record)  # inherited from BaseModule()

        # If here, we must be either a DASRecord or dict
        if type(record) is DASRecord:
            fields = record.fields
        elif type(record) is dict:
            if 'fields' in record:
                fields = record['fields']
            else:
                fields = record
        else:
            logging.warning(f'QCFilterTransform code error. Non-conforming record '
                            f'of type {type(record)} got through checks: {record}')
            return None

        errors, present = self._check(fields)
        newly_out = set(errors) - self.out_of_bounds
        recovered = (self.out_of_bounds & present) - set(errors)
        was_ok = not self.out_of_bounds
        self.out_of_bounds = (self.out_of_bounds - recovered) | set(errors)
        resumed = not was_ok and not self.out_of_bounds

        if self.emit_every_record:
            for error in errors.values():
                logging.warning(error)
            if errors:
                return self.message or '; '.join(errors.values())
        else:
            for bound in self.bounds:  # in the order the bounds were given
                if bound in newly_out:
                    logging.warning(errors[bound])
                elif bound in recovered:
                    logging.info(f'{bound}: back within bounds')
            if self.message:
                if was_ok and self.out_of_bounds:
                    return self.message
            elif newly_out:
                return '; '.join(errors[bound] for bound in self.bounds
                                 if bound in newly_out)

        if resumed and self.resume_message:
            return self.resume_message
        return None
