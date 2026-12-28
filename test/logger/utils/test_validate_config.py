#!/usr/bin/env python3
"""Tests for logger/utils/validate_config.py: that it builds the transforms
in BUILDABLE_TRANSFORMS, so errors they would only report when a logger
starts are found beforehand (#677), and reports <<variables>> left in a
cruise definition's configs after expansion (#681)."""
import logging
import os
import tempfile
import unittest
from unittest import mock

from logger.utils.validate_config import ConfigValidator  # noqa: E402
from logger.writers.mqtt_writer import MQTTWriter  # noqa: E402

CRUISE = """
cruise: {id: TEST}
default_mode: 'off'
logger_templates:
  calc_template:
    configs:
      'off': {}
      'on':
        readers: {class: UDPReader, kwargs: {port: 6224}}
        transforms:
        - class: ComputedFieldsTransform
          kwargs:
            fields:
              Out: {equation: "<<equation>>"}
        writers: {class: TextFileWriter}
  cal_template:
    configs:
      'off': {}
      'on':
        readers: {class: UDPReader, kwargs: {port: "<<port>>"}}
        transforms:
        - class: ComputedFieldsTransform
          kwargs:
            fields:
              Out:
                equation: "slope * In"
                constants: {slope: "<<slope>>"}
        writers: {class: TextFileWriter}
loggers:
  calc:
    logger_template: calc_template
    variables: {<<variable>>: "<<value>>"}
modes:
  'off': [calc-off]
  'on': [calc-on]
"""

LOGGER_CONFIG = """
readers: {class: UDPReader, kwargs: {port: 6224}}
transforms:
- class: InterpolationTransform
  kwargs:
    interval: 10
    window: 20
    field_spec:
    - sources: [WindDir]
      algorithm: polar_average
      window: 20
      result_prefix: Avg
      <<option>>
writers: {class: TextFileWriter}
"""


class TestBuildTransforms(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        logging.disable(logging.ERROR)  # read_config logs unexpanded variables
        self.addCleanup(logging.disable, logging.NOTSET)

    def validate(self, content, name='config.yaml'):
        path = os.path.join(self.temp_dir.name, name)
        with open(path, 'w') as f:
            f.write(content)
        is_valid, errors = ConfigValidator().validate_file(path)
        build_errors = [str(e) for e in errors if 'would fail' in e.message]
        return is_valid, build_errors

    def unexpanded(self, content):
        """The errors reporting unexpanded variables."""
        path = os.path.join(self.temp_dir.name, 'config.yaml')
        with open(path, 'w') as f:
            f.write(content)
        is_valid, errors = ConfigValidator().validate_file(path)
        return [str(e) for e in errors if 'unexpanded variable' in e.message]

    def cal_cruise(self, variables):
        """CRUISE with a 'cal' logger from cal_template, given variables."""
        return self.cruise().replace(
            "  'off': [calc-off]\n  'on': [calc-on]",
            "  'off': [calc-off, cal-off]\n  'on': [calc-on, cal-on]").replace(
            'loggers:\n', f'loggers:\n  cal:\n    logger_template: cal_template\n'
                          f'    variables: {variables}\n')

    def cruise(self, variable='equation', value='2 * In'):
        return CRUISE.replace('<<variable>>', variable).replace('<<value>>', value)

    ############################
    def test_good_equation(self):
        is_valid, build_errors = self.validate(self.cruise())
        self.assertTrue(is_valid)
        self.assertEqual(build_errors, [])

    def test_bad_equations_are_errors(self):
        for equation in ('2 * In +', "__import__('os')", 'In ** 100'):
            with self.subTest(equation=equation):
                is_valid, build_errors = self.validate(self.cruise(value=equation))
                self.assertFalse(is_valid)
                self.assertEqual(len(build_errors), 1, build_errors)
                self.assertIn('configs.calc-on.transforms[0]', build_errors[0])
                self.assertIn('ComputedFieldsTransform', build_errors[0])

    ############################
    def test_misspelled_variable_in_an_equation(self):
        """The template's <<equation>> is left unexpanded: reported as such,
        rather than as the parse error it would cause (#681)."""
        is_valid, build_errors = self.validate(self.cruise(variable='equaton'))
        self.assertFalse(is_valid)
        self.assertEqual(build_errors, [])
        self.assertEqual(self.unexpanded(self.cruise(variable='equaton')),
                         ['[ERROR] configs.calc-on: unexpanded variable <<equation>> '
                          '(misspelled or missing?)'])

    def test_misspelled_variable_that_would_still_build(self):
        """A constant left as the string "<<slope>>" builds - and fails on
        every record at runtime. It must be reported (#681)."""
        content = self.cal_cruise('{port: 6225, slpoe: 1.002}')
        self.assertEqual(self.unexpanded(content),
                         ['[ERROR] configs.cal-on: unexpanded variable <<slope>> '
                          '(misspelled or missing?)'])

    def test_unexpanded_variables_anywhere_in_a_config(self):
        """Not only in transforms: a reader's port, too - all in one error."""
        content = self.cal_cruise('{prot: 6225, slpoe: 1.002}')
        self.assertEqual(self.unexpanded(content),
                         ['[ERROR] configs.cal-on: unexpanded variables <<port>>, <<slope>> '
                          '(misspelled or missing?)'])

    def test_all_variables_given(self):
        content = self.cal_cruise('{port: 6225, slope: 1.002}')
        self.assertEqual(self.unexpanded(content), [])
        is_valid, build_errors = self.validate(content)
        self.assertTrue(is_valid)
        self.assertEqual(build_errors, [])

    def test_definition_that_cant_be_expanded_here_is_skipped(self):
        """If the template comes from an include that exists only on the
        ship, the definition can't be expanded here: skip, don't fail."""
        content = self.cruise(value='2 * In +').replace(
            'logger_templates:\n  calc_template:', 'logger_templates:\n  other_template:')
        content = content.replace('cruise: {id: TEST}',
                                  'cruise: {id: TEST}\nincludes: [/nonexistent/ship_only.yaml]')
        is_valid, build_errors = self.validate(content)
        self.assertEqual(build_errors, [])

    ############################
    def test_logger_config_file(self):
        is_valid, build_errors = self.validate(LOGGER_CONFIG.replace('<<option>>', ''))
        self.assertTrue(is_valid)
        self.assertEqual(build_errors, [])

        # outlier_mads can't be used with polar_average
        is_valid, build_errors = self.validate(
            LOGGER_CONFIG.replace('<<option>>', 'outlier_mads: 3'))
        self.assertFalse(is_valid)
        self.assertEqual(len(build_errors), 1, build_errors)
        self.assertIn('InterpolationTransform', build_errors[0])

    def test_logger_config_with_variables_is_skipped(self):
        """An unexpanded template can't be built until it is expanded."""
        is_valid, build_errors = self.validate(
            LOGGER_CONFIG.replace('<<option>>', 'min_count: <<min_count>>'))
        self.assertEqual(build_errors, [])


CONFIG_TEMPLATE_CRUISE = """
cruise: {id: TEST}
default_mode: 'off'
<<includes>>
config_templates:
  udp_net_config_template:
    readers: {class: UDPReader, kwargs: {port: "<<port>>"}}
    writers: {class: TextFileWriter}
loggers:
  probe:
    configs:
      'off': {}
      'on':
        config_template: <<template>>
        variables: {<<variable>>: 6225}
modes:
  'off': [probe-off]
  'on': [probe-on]
"""


class TestConfigTemplates(unittest.TestCase):
    """Configs built from config templates (#692)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        logging.disable(logging.ERROR)  # read_config logs what it can't find
        self.addCleanup(logging.disable, logging.NOTSET)

    def validate(self, template='udp_net_config_template', variable='port', includes=''):
        content = (CONFIG_TEMPLATE_CRUISE.replace('<<template>>', template)
                   .replace('<<variable>>', variable).replace('<<includes>>', includes))
        path = os.path.join(self.temp_dir.name, 'cruise.yaml')
        with open(path, 'w') as f:
            f.write(content)
        is_valid, errors = ConfigValidator().validate_file(path)
        return is_valid, [str(e) for e in errors]

    def test_no_readers_or_writers_warning(self):
        """The template supplies them."""
        self.assertEqual(self.validate(), (True, []))

    def test_misspelled_template_name(self):
        is_valid, errors = self.validate(template='udp_net_config_tempalte')
        self.assertFalse(is_valid)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("loggers.probe.configs.on", errors[0])
        self.assertIn("config_template 'udp_net_config_tempalte' is not defined", errors[0])
        self.assertIn('defined: udp_net_config_template', errors[0])

    def test_template_from_an_include(self):
        """Templates defined in an included file count."""
        is_valid, errors = self.validate(
            template='serial_net_config_template',
            includes='includes: [contrib/config_templates/serial_reader_config_template.yaml]')
        self.assertEqual([e for e in errors if 'not defined' in e], [])

    def test_include_missing_here_skips_the_check(self):
        """The template might be defined in an include only on the ship."""
        is_valid, errors = self.validate(
            template='ship_only_config_template',
            includes='includes: [/nonexistent/ship_only_templates.yaml]')
        self.assertEqual([e for e in errors if 'not defined' in e], [])

    def test_misspelled_variable_is_still_reported(self):
        """Its variables are checked once the definition is expanded (#681)."""
        is_valid, errors = self.validate(variable='prot')
        self.assertFalse(is_valid)
        self.assertEqual(errors, ['[ERROR] configs.probe-on: unexpanded variable <<port>> '
                                  '(misspelled or missing?)'])


MODULE_CONFIG = """
readers: {class: UDPReader, kwargs: {port: 6224}}
transforms:
- class: MyTransform
  <<module>>
writers: {class: TextFileWriter}
"""


TYPO_CRUISE = """
cruise: {id: TEST}
default_mode: 'off'
logger_templates:
  probe_template:
    configs:
      'off': {}
      'on':
        readers: {class: UDPReader, kwargs: {port: 6224}}
        transfroms: [{class: TimestampTransform}]
        writers: {class: TextFileWriter}
loggers:
  probe: {logger_template: probe_template}
  plain: {configs: [plain-off, plain-on]}
configs:
  plain-off: {}
  plain-on:
    readers: {class: UDPReader, kwargs: {port: 6225}}
    writer: {class: TextFileWriter}
modes:
  'off': {probe: probe-off, plain: plain-off}
  'on': {probe: probe-on, plain: plain-on}
"""


class TestComponentModules(unittest.TestCase):
    """Components that name a 'module' aren't reported as unknown (#704)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def validate(self, module_line):
        path = os.path.join(self.temp_dir.name, 'config.yaml')
        with open(path, 'w') as f:
            f.write(MODULE_CONFIG.replace('<<module>>', module_line))
        is_valid, errors = ConfigValidator().validate_file(path)
        return is_valid, [str(e) for e in errors]

    def test_unknown_class_without_module(self):
        self.assertEqual(self.validate(''), (True, [
            "[WARNING] transforms: Unknown transform class: 'MyTransform'"]))

    def test_module_given(self):
        """The module isn't imported, so needn't be importable here."""
        self.assertEqual(self.validate('module: local.my_ship.modules.my_transform'),
                         (True, []))

    def validate_text(self, text, name='config.yaml'):
        path = os.path.join(self.temp_dir.name, name)
        with open(path, 'w') as f:
            f.write(text)
        is_valid, errors = ConfigValidator().validate_file(path)
        return is_valid, [str(e) for e in errors]

    def test_unknown_key_is_an_error(self):
        """A key the listener refuses, e.g. 'writer' for 'writers' (#788)."""
        is_valid, errors = self.validate_text(
            MODULE_CONFIG.replace('<<module>>', '').replace('writers:', 'writer:'))
        self.assertFalse(is_valid)
        self.assertIn("[ERROR] unknown key 'writer'; valid keys are host_id, "
                      "interval, name, readers, stderr_writers, transforms, writers",
                      errors)

    def test_unknown_key_in_a_cruise_definition(self):
        """Found in a config built from a logger template, which is only
        checked once the definition is expanded, and in a top-level config,
        which is checked before - and reported once each."""
        is_valid, errors = self.validate_text(TYPO_CRUISE, name='cruise.yaml')
        self.assertFalse(is_valid)
        self.assertEqual(
            sorted(e.split(';')[0] for e in errors if 'unknown key' in e),
            ["[ERROR] configs.plain-on: unknown key 'writer'",
             "[ERROR] configs.probe-on: unknown key 'transfroms'"])

    def test_retired_classes(self):
        """NetworkReader and NetworkWriter can't be built (#852), so a config
        using them isn't valid; the error says what replaced them."""
        for old, new in (('UDPReader', 'NetworkReader'), ('TextFileWriter', 'NetworkWriter')):
            with self.subTest(retired=new):
                is_valid, errors = self.validate_text(
                    MODULE_CONFIG.replace('<<module>>', '').replace(old, new))
                self.assertFalse(is_valid)
                replacement = 'TCPReader and UDPReader' if 'Reader' in new else \
                    'TCPWriter and UDPWriter'
                self.assertTrue(any(f'{new} was replaced by {replacement}' in e
                                    for e in errors), errors)

    def test_deprecated_key_is_a_warning(self):
        is_valid, errors = self.validate_text(
            MODULE_CONFIG.replace('<<module>>', '') + 'check_format: false\n')
        self.assertTrue(is_valid)
        self.assertIn("[WARNING] 'check_format' is deprecated and ignored", errors)

    def test_module_not_a_path(self):
        for module_line in ('module: 42', "module: ''", 'module: [a, b]'):
            with self.subTest(module_line=module_line):
                is_valid, errors = self.validate(module_line)
                self.assertFalse(is_valid)
                self.assertEqual(len(errors), 1)
                self.assertIn("'module' must be a module path", errors[0])


class TestExpansionErrors(unittest.TestCase):
    """A cruise definition the logger manager couldn't load is invalid, unless
    it may be complete only on the ship (#711)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        logging.disable(logging.ERROR)  # read_config logs what it can't find
        self.addCleanup(logging.disable, logging.NOTSET)

    def validate(self, content):
        path = os.path.join(self.temp_dir.name, 'cruise.yaml')
        with open(path, 'w') as f:
            f.write(content)
        is_valid, errors = ConfigValidator().validate_file(path)
        return is_valid, [str(e) for e in errors]

    def cant_be_loaded(self, errors):
        return [e for e in errors if "can't be loaded" in e]

    def test_templated_logger_mode_names_missing_config(self):
        """The structural checks can't see a template's config names."""
        is_valid, errors = self.validate(
            CRUISE.replace('<<variable>>', 'equation').replace('<<value>>', '2 * In')
            .replace("'on': [calc-on]", "'on': [calc-onn]"))
        self.assertFalse(is_valid)
        self.assertTrue(any('calc-onn' in e for e in self.cant_be_loaded(errors)), errors)

    def test_plain_config_mode_names_missing_config(self):
        is_valid, errors = self.validate(PLAIN_CRUISE.replace("'on': {gps: gps-on}",
                                                              "'on': {gps: gps-onn}"))
        self.assertFalse(is_valid)
        self.assertEqual(self.cant_be_loaded(errors), [
            "[ERROR] Cruise definition can't be loaded: Config 'gps-onn' for logger "
            "'gps' in mode 'on' not found in top-level configs"])

    def test_valid_definition(self):
        self.assertEqual(self.validate(PLAIN_CRUISE), (True, []))

    def test_include_missing_here_is_skipped(self):
        """The missing config may be in a file that exists only on the ship."""
        is_valid, errors = self.validate(
            'includes: [/nonexistent/ship_only_configs.yaml]\n' +
            PLAIN_CRUISE.replace("'on': {gps: gps-on}", "'on': {gps: gps-onn}"))
        self.assertTrue(is_valid)
        self.assertEqual(self.cant_be_loaded(errors), [])

    def test_not_repeated_after_a_structural_error(self):
        """Its expansion errors would only restate the structural one."""
        is_valid, errors = self.validate(
            PLAIN_CRUISE.replace("  'on': {gps: gps-onn}", "")
            .replace("modes:\n  'off': {gps: gps-off}\n  'on': {gps: gps-on}", 'modes: [off]'))
        self.assertFalse(is_valid)
        self.assertIn("[ERROR] modes: 'modes' must be a dictionary", errors)
        self.assertEqual(self.cant_be_loaded(errors), [])


PLAIN_CRUISE = """
cruise: {id: TEST}
default_mode: 'off'
loggers:
  gps: {configs: [gps-off, gps-on]}
configs:
  gps-off: {}
  gps-on:
    readers: {class: UDPReader, kwargs: {port: 6224}}
    writers: {class: TextFileWriter}
modes:
  'off': {gps: gps-off}
  'on': {gps: gps-on}
"""


class TestIncludesOnlyFiles(unittest.TestCase):
    """A file of nothing but includes is validated as what it includes (#728)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def write(self, name, content):
        path = os.path.join(self.temp_dir.name, name)
        with open(path, 'w') as f:
            f.write(content)
        return path

    def validate(self, path):
        is_valid, errors = ConfigValidator().validate_file(path)
        return is_valid, [str(e) for e in errors]

    def stub(self):
        return self.write('stub.yaml', f'includes_base_dir: {self.temp_dir.name}\n'
                                       'includes:\n  - types.yaml\n')

    def test_valid_device_types(self):
        self.write('types.yaml', 'MyType:\n  category: device_type\n'
                                 '  format: "{Value:f}"\n')
        self.assertEqual(self.validate(self.stub()), (True, []))

    def test_error_in_included_file(self):
        self.write('types.yaml', 'MyType:\n  category: device_type\n')
        is_valid, errors = self.validate(self.stub())
        self.assertFalse(is_valid)
        self.assertTrue(any("Missing required 'format' key" in e for e in errors), errors)

    def test_nmea_0183_stub(self):
        self.assertEqual(self.validate('logger/devices/NMEA_0183.yaml'), (True, []))


OPTIONAL_PACKAGE_CONFIG = """
readers: {class: UDPReader, kwargs: {port: 6224}}
writers:
- class: MQTTWriter
  kwargs: {broker: localhost, channel: a}
- class: ComposedWriter
  kwargs:
    writers:
    - class: MQTTWriter
      kwargs: {broker: localhost, channel: b}
"""

OPTIONAL_PACKAGE_CRUISE = """
cruise: {id: TEST}
default_mode: 'off'
logger_templates:
  mqtt_template:
    configs:
      'off': {}
      'on':
        readers: {class: UDPReader, kwargs: {port: 6224}}
        writers: {class: MQTTWriter, <<module>>kwargs: {broker: localhost, channel: a}}
loggers:
  probe: {logger_template: mqtt_template}
modes:
  'off': {probe: probe-off}
  'on': {probe: probe-on}
"""


class TestOptionalPackages(unittest.TestCase):
    """A config naming a class whose optional package isn't installed gets a
    warning, since its logger would fail when it starts (#803)."""

    MESSAGE = ("MQTTWriter needs the optional package paho-mqtt, which is not installed. "
               "From the OpenRVDAS directory, with its virtual environment active, "
               "run: pip install -e '.[mqtt]'")

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def validate(self, text, missing=MESSAGE):
        path = os.path.join(self.temp_dir.name, 'config.yaml')
        with open(path, 'w') as f:
            f.write(text)
        with mock.patch.object(MQTTWriter, 'MISSING_PACKAGE', missing):
            is_valid, errors = ConfigValidator().validate_file(path)
        return is_valid, [str(e) for e in errors]

    def test_warned_once_per_class(self):
        """Used twice, once nested in a ComposedWriter: one warning, at the
        first, and the config is still valid."""
        self.assertEqual(self.validate(OPTIONAL_PACKAGE_CONFIG),
                         (True, [f"[WARNING] writers[0]: {self.MESSAGE}"]))

    def test_installed(self):
        self.assertEqual(self.validate(OPTIONAL_PACKAGE_CONFIG, missing=None), (True, []))

    def test_config_from_a_template(self):
        is_valid, errors = self.validate(OPTIONAL_PACKAGE_CRUISE.replace('<<module>>', ''))
        self.assertTrue(is_valid)
        self.assertEqual(errors, [f"[WARNING] configs.probe-on.writers: {self.MESSAGE}"])

    def test_builtin_module_named(self):
        is_valid, errors = self.validate(OPTIONAL_PACKAGE_CRUISE.replace(
            '<<module>>', 'module: logger.writers.mqtt_writer, '))
        self.assertEqual(errors, [f"[WARNING] configs.probe-on.writers: {self.MESSAGE}"])

    def test_local_module_not_imported(self):
        """A class from local/ or contrib/ isn't imported to check it."""
        with mock.patch('importlib.import_module') as import_module:
            is_valid, errors = self.validate(OPTIONAL_PACKAGE_CRUISE.replace(
                '<<module>>', 'module: local.my_ship.mqtt_writer, '))
        import_module.assert_not_called()
        self.assertEqual(errors, [])


class TestCruiseDates(unittest.TestCase):
    """validate_config flags a cruise date neither console would load (#853)."""

    DEFINITION = """
cruise:
  id: TEST
  start: <<start>>
  end: '2026-12-31'
loggers:
  gyr1: {configs: [gyr1-off]}
modes:
  'off': {gyr1: gyr1-off}
default_mode: 'off'
configs:
  gyr1-off: {}
"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def errors(self, start):
        path = os.path.join(self.temp_dir.name, 'cruise.yaml')
        with open(path, 'w') as f:
            f.write(self.DEFINITION.replace('<<start>>', start))
        logging.disable(logging.CRITICAL)
        try:
            _, problems = ConfigValidator().validate_file(path)
        finally:
            logging.disable(logging.NOTSET)
        return [(p.path, p.message) for p in problems if p.severity == 'error']

    def test_good_dates_pass(self):
        for start in ("'2026-01-05'", '2026-01-05', "'2026-01-05T12:00:00Z'"):
            with self.subTest(start=start):
                self.assertEqual(self.errors(start), [])

    def test_bad_date_reported(self):
        self.assertEqual(self.errors('soon'), [(
            'cruise.start', "Cruise start 'soon' isn't a date; use YYYY-MM-DD, e.g. 2026-01-05")])


if __name__ == '__main__':
    unittest.main()
