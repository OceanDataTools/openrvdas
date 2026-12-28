#!/usr/bin/env python3
"""Validation tool for OpenRVDAS configuration files.

Validates three types of YAML configuration files:
1. Device/device_type definitions (contrib/devices/*.yaml, logger/devices/*.yaml)
2. Logger configurations (individual logger configs)
3. Cruise definitions (cruise config files with loggers, modes, etc.)

It checks structure, class names and keys, but it doesn't build readers or
writers, which would open ports and files: so it can't tell whether a port,
device or database is reachable, or whether a component's arguments will
work when it's built. "All valid" means "well formed", not "will run".

Beyond checking structure, it builds the transforms listed in
BUILDABLE_TRANSFORMS - such as ComputedFieldsTransform, whose equations are
checked when it is built - so that errors they would only report when a
logger starts are found here. A cruise definition is expanded first, as the
logger manager would expand it, and any <<variable>> left in a config after
expansion - misspelled, or never given a value - is reported. If the
definition can't be expanded on this machine (an include that exists only on
the ship, say), these checks are skipped.

A variable given a default in its template, as <<slope|1.0>>, can't be
checked: if the logger misspells it, the default is used.

Usage:
    # Validate a single file
    python logger/utils/validate_config.py path/to/config.yaml

    # Validate multiple files
    python logger/utils/validate_config.py file1.yaml file2.yaml

    # Validate with verbose output
    python logger/utils/validate_config.py -v path/to/config.yaml

    # Validate all device definitions
    python logger/utils/validate_config.py contrib/devices/*.yaml
"""
import argparse
import glob
import importlib
import os
import sys
from typing import Dict, List, Any, Tuple

from logger.utils.timestamp import cruise_date  # noqa: E402

try:
    import yaml
except ImportError:
    print("Error: PyYAML is required. Install with: pip install pyyaml")
    sys.exit(1)


class ValidationError:
    """Represents a single validation error."""

    def __init__(self, message: str, path: str = "", severity: str = "error"):
        self.message = message
        self.path = path  # e.g., "loggers.PCOD.configs"
        self.severity = severity  # "error" or "warning"

    def __str__(self):
        if self.path:
            return f"[{self.severity.upper()}] {self.path}: {self.message}"
        return f"[{self.severity.upper()}] {self.message}"


class ConfigValidator:
    """Validates OpenRVDAS configuration files."""

    # Known reader, transform, and writer classes
    KNOWN_READERS = {
        'CachedDataReader', 'ComposedReader', 'DatabaseReader', 'HttpReader',
        'LogfileReader', 'ModBusTCPReader', 'ModBusSerialReader', 'MQTTReader',
        'PolledSerialReader', 'RedisReader', 'SealogReader',
        'SerialReader', 'SocketReader', 'TCPReader', 'TextFileReader',
        'TimeoutReader', 'UDPReader', 'WebsocketReader'
    }

    KNOWN_TRANSFORMS = {
        'ComputedFieldsTransform', 'ConvertFieldsTransform',
        'CountTransform', 'DeltaTransform',
        'DerivedDataTransform', 'ExtractFieldTransform', 'FormatTransform',
        'FromJsonTransform', 'GeofenceTransform', 'InterpolationTransform',
        'MaxMinTransform', 'ModifyValueTransform', 'NMEAChecksumTransform',
        'NMEATransform', 'ParseNMEATransform', 'ParseTransform',
        'PrefixTransform', 'QCFilterTransform', 'RegexFilterTransform',
        'RegexReplaceTransform', 'RegexParseTransform', 'SelectFieldsTransform',
        'SliceTransform', 'SplitTransform', 'SubsampleTransform',
        'TimestampTransform', 'ToJsonTransform', 'ToDASRecordTransform',
        'TrueWindsTransform', 'XMLAggregatorTransform'
    }

    # Classes that are kept only to say what replaced them, and can't be
    # built (#852)
    RETIRED_CLASSES = {
        'NetworkReader': 'TCPReader and UDPReader',
        'NetworkWriter': 'TCPWriter and UDPWriter',
    }

    KNOWN_WRITERS = {
        'CachedDataWriter', 'ComposedWriter', 'DatabaseWriter', 'EmailWriter',
        'FileWriter', 'GoogleSheetsWriter', 'GrafanaLiveWriter',
        'InfluxDBWriter', 'LogfileWriter', 'LoggerManagerWriter', 'MQTTWriter',
        'RecordScreenWriter', 'RedisWriter',
        'RegexLogfileWriter', 'SealogWriter', 'SerialWriter', 'SocketWriter',
        'TCPWriter', 'TextFileWriter', 'UDPWriter'
    }

    # Transforms that check their arguments when they are built, and are
    # pure - building one opens no ports or files - so can safely be built
    # here, to find what would otherwise be found only when a logger starts.
    BUILDABLE_TRANSFORMS = {
        'ComputedFieldsTransform': 'logger.transforms.computed_fields_transform',
        'InterpolationTransform': 'logger.transforms.interpolation_transform',
    }

    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.errors: List[ValidationError] = []
        # Names of a cruise definition's configs whose keys have been checked
        # before expansion, so the expanded check doesn't report them again
        self.keys_checked: set = set()
        # Classes already reported as needing a missing optional package
        self.missing_packages_reported: set = set()

    def validate_file(self, file_path: str) -> Tuple[bool, List[ValidationError]]:
        """
        Validate a configuration file.

        Returns:
            Tuple of (is_valid, list of errors/warnings)
        """
        self.errors = []
        self.keys_checked = set()
        self.missing_packages_reported = set()

        # Check file exists
        if not os.path.isfile(file_path):
            self.errors.append(ValidationError(f"File not found: {file_path}"))
            return False, self.errors

        # Try to parse YAML
        try:
            with open(file_path, 'r') as f:
                content = f.read()
        except Exception as e:
            self.errors.append(ValidationError(f"Cannot read file: {e}"))
            return False, self.errors

        try:
            data = yaml.safe_load(content)
        except yaml.YAMLError as e:
            # Extract useful info from YAML error
            error_msg = self._format_yaml_error(e)
            self.errors.append(ValidationError(f"Invalid YAML: {error_msg}"))
            return False, self.errors

        if data is None:
            self.errors.append(ValidationError("File is empty"))
            return False, self.errors

        if not isinstance(data, dict):
            self.errors.append(ValidationError(
                f"Expected YAML dictionary, got {type(data).__name__}"))
            return False, self.errors

        # A file of nothing but includes, such as logger/devices/NMEA_0183.yaml,
        # is whatever the files it includes are: validate those (#728).
        if data.get('includes') and set(data) <= {'includes', 'includes_base_dir'}:
            from logger.utils import read_config
            include_errors = []
            data = read_config.expand_includes(data, errors=include_errors)
            data.pop('includes_base_dir', None)
            self.errors.extend(ValidationError(e) for e in include_errors)

        # Detect file type and validate accordingly
        file_type = self._detect_file_type(data)

        if self.verbose:
            print(f"  Detected type: {file_type}")

        if file_type == "device_definitions":
            self._validate_device_definitions(data)
        elif file_type == "logger_config":
            self._validate_logger_config(data)
            self._build_logger_config_transforms(data)
        elif file_type == "cruise_definition":
            self._validate_cruise_definition(data)
            self._check_config_template_names(file_path, data)
            self._check_expanded_cruise_definition(file_path, data)
        elif file_type == "logger_template":
            self._validate_logger_template(data)
        elif file_type == "config_template":
            self._validate_config_template(data)
        else:
            self.errors.append(ValidationError(
                "Unknown file type. Expected device definitions, logger config, "
                "or cruise definition.", severity="warning"))

        is_valid = not any(e.severity == "error" for e in self.errors)
        return is_valid, self.errors

    def _format_yaml_error(self, e: yaml.YAMLError) -> str:
        """Format a YAML error into a readable message."""
        if hasattr(e, 'problem_mark'):
            mark = e.problem_mark
            return f"line {mark.line + 1}, column {mark.column + 1}: {e.problem}"
        return str(e)

    def _detect_file_type(self, data: Dict) -> str:
        """Detect the type of configuration file."""
        # Check for cruise definition markers
        if 'cruise' in data or 'loggers' in data and 'modes' in data:
            return "cruise_definition"

        # Check for logger template
        if 'logger_templates' in data:
            return "logger_template"

        # Check for config template
        if 'config_templates' in data:
            return "config_template"

        # Check for device/device_type definitions
        has_device_defs = False
        for key, value in data.items():
            if isinstance(value, dict):
                category = value.get('category')
                if category in ('device', 'device_type'):
                    has_device_defs = True
                    break

        if has_device_defs:
            return "device_definitions"

        # Check for logger config (has readers/writers at top level or nested)
        if 'readers' in data or 'writers' in data:
            return "logger_config"

        # Check if it's a dict of logger configs
        for key, value in data.items():
            if isinstance(value, dict):
                if 'readers' in value or 'writers' in value:
                    return "logger_config"

        return "unknown"

    def _validate_device_definitions(self, data: Dict):
        """Validate device and device_type definitions."""
        for name, definition in data.items():
            if not isinstance(definition, dict):
                self.errors.append(ValidationError(
                    "Expected dictionary for definition",
                    path=name))
                continue

            category = definition.get('category')
            if category not in ('device', 'device_type'):
                self.errors.append(ValidationError(
                    "Missing or invalid 'category' (expected 'device' or 'device_type')",
                    path=name))
                continue

            if category == 'device_type':
                self._validate_device_type(name, definition)
            else:
                self._validate_device(name, definition)

    def _validate_device_type(self, name: str, definition: Dict):
        """Validate a device_type definition."""
        # Must have format
        if 'format' not in definition:
            self.errors.append(ValidationError(
                "Missing required 'format' key",
                path=name))
            return

        fmt = definition['format']

        # Format can be string, list, or dict
        if isinstance(fmt, str):
            self._validate_format_string(fmt, f"{name}.format")
        elif isinstance(fmt, list):
            for i, f in enumerate(fmt):
                if not isinstance(f, str):
                    self.errors.append(ValidationError(
                        f"Format list item {i} must be a string",
                        path=f"{name}.format"))
                else:
                    self._validate_format_string(f, f"{name}.format[{i}]")
        elif isinstance(fmt, dict):
            for msg_type, f in fmt.items():
                # Value can be a string or list of strings (alternatives)
                if isinstance(f, str):
                    self._validate_format_string(f, f"{name}.format.{msg_type}")
                elif isinstance(f, list):
                    for i, alt in enumerate(f):
                        if isinstance(alt, str):
                            self._validate_format_string(
                                alt, f"{name}.format.{msg_type}[{i}]")
                        else:
                            self.errors.append(ValidationError(
                                "Format alternative must be a string",
                                path=f"{name}.format.{msg_type}[{i}]"))
                else:
                    self.errors.append(ValidationError(
                        f"Format for '{msg_type}' must be string or list of strings",
                        path=f"{name}.format"))
        else:
            self.errors.append(ValidationError(
                f"'format' must be string, list, or dict, got {type(fmt).__name__}",
                path=name))

        # Optional: validate fields if present
        fields = definition.get('fields')
        if fields is not None and not isinstance(fields, dict):
            self.errors.append(ValidationError(
                "'fields' must be a dictionary",
                path=name))

    def _validate_format_string(self, fmt: str, path: str):
        """Validate a parse format string."""
        # Check for balanced braces
        depth = 0
        for char in fmt:
            if char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
            if depth < 0:
                self.errors.append(ValidationError(
                    "Unbalanced braces in format string",
                    path=path))
                return
        if depth != 0:
            self.errors.append(ValidationError(
                "Unbalanced braces in format string",
                path=path))

    def _validate_device(self, name: str, definition: Dict):
        """Validate a device definition."""
        # Must have device_type
        if 'device_type' not in definition:
            self.errors.append(ValidationError(
                "Missing required 'device_type' key",
                path=name))

        # Should have fields mapping
        if 'fields' not in definition:
            self.errors.append(ValidationError(
                "Missing 'fields' mapping (device to device_type field names)",
                path=name,
                severity="warning"))

    def _validate_logger_config(self, data: Dict):
        """Validate a logger configuration."""
        # Could be a single config or dict of configs
        if 'readers' in data or 'writers' in data:
            self._validate_single_logger_config(data, "")
        else:
            # Dict of named configs
            for config_name, config in data.items():
                if isinstance(config, dict):
                    self._validate_single_logger_config(config, config_name)

    def _validate_single_logger_config(self, config: Dict, path: str,
                                       allow_empty: bool = True):
        """Validate a single logger configuration."""
        # Empty config is valid (represents "off" state)
        if not config:
            return

        self._check_config_keys(config, path)

        # Should have readers and writers
        has_readers = 'readers' in config
        has_writers = 'writers' in config

        if not has_readers and not has_writers:
            self.errors.append(ValidationError(
                "Config should have 'readers' and/or 'writers'",
                path=path,
                severity="warning"))
            return

        if not has_readers:
            self.errors.append(ValidationError(
                "Config is missing 'readers'",
                path=path,
                severity="warning"))

        if not has_writers:
            self.errors.append(ValidationError(
                "Config is missing 'writers'",
                path=path,
                severity="warning"))

        # Validate readers
        if has_readers:
            self._validate_components(config['readers'], 'reader',
                                      f"{path}.readers" if path else "readers")

        # Validate transforms if present
        if 'transforms' in config:
            self._validate_components(config['transforms'], 'transform',
                                      f"{path}.transforms" if path else "transforms")

        # Validate writers
        if has_writers:
            self._validate_components(config['writers'], 'writer',
                                      f"{path}.writers" if path else "writers")

    def _check_config_keys(self, config: Dict, path: str):
        """Report top-level config keys the listener refuses, e.g. a
        'writer' typo (#788), and deprecated ones it ignores. 'config_template'
        and 'variables' are expanded away before a listener sees the config."""
        from logger.listener.listen import CONFIG_KEYS, DEPRECATED_CONFIG_KEYS
        for key in config:
            if key in CONFIG_KEYS or key in ('config_template', 'variables'):
                continue
            if key in DEPRECATED_CONFIG_KEYS:
                self.errors.append(ValidationError(
                    f"'{key}' is deprecated and ignored", path=path, severity="warning"))
            else:
                self.errors.append(ValidationError(
                    f"unknown key '{key}'; valid keys are "
                    f"{', '.join(sorted(CONFIG_KEYS))}", path=path))

    def _validate_components(self, components: Any, component_type: str, path: str):
        """Validate reader/transform/writer components."""
        if components is None:
            return

        # Can be a single component or list
        if isinstance(components, dict):
            components = [components]
        elif not isinstance(components, list):
            self.errors.append(ValidationError(
                f"Expected dict or list for {component_type}s",
                path=path))
            return

        known_classes = {
            'reader': self.KNOWN_READERS,
            'transform': self.KNOWN_TRANSFORMS,
            'writer': self.KNOWN_WRITERS
        }[component_type]

        for i, comp in enumerate(components):
            comp_path = f"{path}[{i}]" if len(components) > 1 else path

            if not isinstance(comp, dict):
                self.errors.append(ValidationError(
                    "Component must be a dictionary",
                    path=comp_path))
                continue

            # Must have 'class' key
            if 'class' not in comp:
                self.errors.append(ValidationError(
                    "Missing 'class' key",
                    path=comp_path))
                continue

            class_name = comp['class']
            module_name = comp.get('module')

            # A 'module' says where to find a class that isn't built in, e.g.
            # a ship-specific component under local/. Don't import it here:
            # that would run its code, and it may not be importable on the
            # machine doing the validating. Just check it's a module path.
            if module_name is not None:
                if not isinstance(module_name, str) or not module_name.strip():
                    self.errors.append(ValidationError(
                        f"'module' must be a module path, e.g. "
                        f"local.my_ship.modules.my_{component_type}; found {module_name!r}",
                        path=comp_path))

            elif class_name in self.RETIRED_CLASSES:
                self.errors.append(ValidationError(
                    f"{class_name} was replaced by {self.RETIRED_CLASSES[class_name]}; "
                    f"use one of those", path=comp_path))

            # Otherwise check it's a known class (skip if it contains variables)
            elif '<<' not in str(class_name) and class_name not in known_classes:
                self.errors.append(ValidationError(
                    f"Unknown {component_type} class: '{class_name}'",
                    path=comp_path,
                    severity="warning"))

            # Validate kwargs if present
            kwargs = comp.get('kwargs')
            if kwargs is not None and not isinstance(kwargs, dict):
                self.errors.append(ValidationError(
                    "'kwargs' must be a dictionary",
                    path=comp_path))

    def _build_transforms(self, config: Any, path: str, skip_variables: bool):
        """Build each of a logger config's transforms that is in
        BUILDABLE_TRANSFORMS, reporting any error that building it raises.
        skip_variables: skip any whose kwargs still hold <<variables>>, as an
        unexpanded template's will."""
        if not isinstance(config, dict):
            return
        transforms = config.get('transforms') or []
        if isinstance(transforms, dict):
            transforms = [transforms]
        if not isinstance(transforms, list):
            return
        for i, comp in enumerate(transforms):
            if not isinstance(comp, dict):
                continue
            class_name = comp.get('class')
            module_name = self.BUILDABLE_TRANSFORMS.get(class_name)
            kwargs = comp.get('kwargs') or {}
            if not module_name or not isinstance(kwargs, dict):
                continue
            if skip_variables and '<<' in str(kwargs):
                continue
            comp_path = f"{path}.transforms[{i}]" if path else f"transforms[{i}]"
            try:
                transform_class = getattr(importlib.import_module(module_name), class_name)
                transform_class(**kwargs)
            except ImportError as e:
                if self.verbose:
                    print(f"  Not building {class_name}: {e}")
            except Exception as e:  # noqa: BLE001 - whatever it raises is the finding
                self.errors.append(ValidationError(
                    f"{class_name} would fail when the logger starts: {e}",
                    path=comp_path))

    def _check_optional_packages(self, config: Any, path: str):
        """Warn about a component, at any depth of a config, whose class
        needs an optional package that isn't installed here (#803): the
        logger would fail when it starts. Only a warning, since the logger
        may run on another machine. Reported once per class. Only built-in
        classes are checked: importing a module under local/ or contrib/
        would run its code."""
        if isinstance(config, list):
            for i, item in enumerate(config):
                self._check_optional_packages(item, f"{path}[{i}]")
            return
        if not isinstance(config, dict):
            return
        class_name = config.get('class')
        if isinstance(class_name, str) and class_name not in self.missing_packages_reported:
            missing = getattr(self._builtin_class(class_name, config.get('module')),
                              'MISSING_PACKAGE', None)
            if missing:
                self.missing_packages_reported.add(class_name)
                self.errors.append(ValidationError(missing, path=path, severity="warning"))
        for key, value in config.items():
            if isinstance(value, (dict, list)):
                self._check_optional_packages(value, f"{path}.{key}" if path else key)

    @staticmethod
    def _builtin_class(class_name: str, module_name: Any):
        """The built-in reader, transform or writer class a config names, or
        None if it isn't one."""
        if module_name is None:
            from logger.listener import listen  # imports all built-in classes
            return getattr(listen, class_name, None)
        if isinstance(module_name, str) and module_name.startswith('logger.'):
            try:
                return getattr(importlib.import_module(module_name), class_name, None)
            except Exception:  # noqa: BLE001 - not ours to report here
                return None
        return None

    def _build_logger_config_transforms(self, data: Dict):
        """Build the transforms of a logger config file - a single config or
        a dict of named configs - and check its optional packages."""
        if 'readers' in data or 'writers' in data:
            self._build_transforms(data, "", skip_variables=True)
            self._check_optional_packages(data, "")
        else:
            for config_name, config in data.items():
                self._build_transforms(config, config_name, skip_variables=True)
                self._check_optional_packages(config, config_name)

    @staticmethod
    def _missing_includes(data: Dict) -> List[str]:
        """The include patterns in a cruise definition that match no file on
        this machine - for example, one that exists only on the ship."""
        includes = data.get('includes') or []
        if not isinstance(includes, list):
            return []
        base_dir = data.get('includes_base_dir')
        if not isinstance(base_dir, str):
            # As read_config.expand_includes(): the OpenRVDAS root
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))))
        return [pattern for pattern in includes if isinstance(pattern, str)
                and not glob.glob(os.path.join(base_dir, pattern.strip()))]

    def _check_config_template_names(self, file_path: str, data: Dict):
        """Report a config_template that names a template not defined in the
        definition or the files it includes - most likely a misspelling
        (#692). Checked before expanding, because a definition that can't be
        expanded skips the expanded checks. If an include matches no file on
        this machine (one that exists only on the ship, say), the template
        might be defined there, so skip the check."""
        try:
            from logger.utils import read_config
        except ImportError:
            return
        missing = self._missing_includes(data)
        if missing:
            if self.verbose:
                print(f"  Not checking config template names: no file matches "
                      f"include(s) {', '.join(missing)}")
            return
        try:
            # The definition with its includes merged in, templates unexpanded
            merged = read_config.expand_includes(
                read_config.read_config(file_path, errors=[]), errors=[])
        except Exception:  # noqa: BLE001 - unreadable: the other checks say so
            return
        defined = merged.get('config_templates') or {}
        if not isinstance(defined, dict):
            return

        # Where config templates are used: in loggers' configs, and in the
        # configs of logger templates (which may be built from them).
        uses = []
        for section in ('loggers', 'logger_templates'):
            for name, definition in (merged.get(section) or {}).items():
                configs = definition.get('configs') if isinstance(definition, dict) else None
                if not isinstance(configs, dict):
                    continue
                for config_key, config_def in configs.items():
                    if isinstance(config_def, dict) and 'config_template' in config_def:
                        uses.append((f"{section}.{name}.configs.{config_key}",
                                     config_def['config_template']))
        for path, template_name in uses:
            if '<<' in str(template_name):
                continue  # set by a variable: checked once expanded
            if template_name not in defined:
                known = ', '.join(sorted(defined)) or 'none'
                self.errors.append(ValidationError(
                    f"config_template '{template_name}' is not defined "
                    f"(misspelled? defined: {known})", path=path))

    def _check_expanded_cruise_definition(self, file_path: str, data: Dict):
        """Expand a cruise definition as the logger manager would, report any
        <<variable>> left in its configs, and build the transforms in the
        others.

        If an include matches no file on this machine, the definition may
        be complete only on the ship, so skip these checks. So too if the
        structural checks have already found an error. Otherwise, a
        definition that can't be expanded can't be loaded by the logger
        manager either - e.g. a mode naming a config that doesn't exist
        (#711) - so report why as an error."""
        missing = self._missing_includes(data)
        if missing:
            if self.verbose:
                print(f"  Not checking expanded definition: no file matches "
                      f"include(s) {', '.join(missing)}")
            return
        try:
            from logger.utils import read_config
            problems = []
            definition = read_config.read_config(file_path, errors=problems)
            expanded = (read_config.expand_cruise_definition(definition, errors=problems)
                        if not problems else None)
        except Exception as e:  # noqa: BLE001 - whatever it raises is the finding
            problems, expanded = [str(e)], None
        # Unknown config keys are reported below, config by config and with
        # their paths, so don't count them as a failure to expand too (#851)
        if isinstance(expanded, dict) and problems:
            key_problems = set(read_config.check_config_keys(expanded))
            problems = [p for p in problems if p not in key_problems]
        if problems or not isinstance(expanded, dict):
            if any(e.severity == 'error' for e in self.errors):
                if self.verbose:
                    print(f"  Not checking expanded definition: could not expand it "
                          f"({'; '.join(str(p) for p in problems)})")
                return
            for problem in problems or ['expanded to something other than a dict']:
                self.errors.append(ValidationError(
                    f"Cruise definition can't be loaded: {problem}"))
            return
        configs = expanded.get('configs') or {}
        if not isinstance(configs, dict):
            return
        for config_name, config in configs.items():
            path = f"configs.{config_name}"
            # Configs from templates weren't checked before expansion
            if isinstance(config, dict) and config_name not in self.keys_checked:
                self._check_config_keys(config, path)
            self._check_optional_packages(config, path)
            # A variable left after expansion was misspelled, or never given
            # a value: the logger would run with the literal "<<name>>".
            unexpanded = sorted(set(read_config.find_unmatched_variables(config)))
            if unexpanded:
                self.errors.append(ValidationError(
                    f"unexpanded variable{'s' if len(unexpanded) > 1 else ''} "
                    f"{', '.join(unexpanded)} (misspelled or missing?)",
                    path=path))
                continue  # building it would only fail on the same thing
            self._build_transforms(config, path, skip_variables=False)

    def _validate_cruise_definition(self, data: Dict):
        """Validate a cruise definition file."""
        # Check for cruise info
        if 'cruise' in data:
            cruise = data['cruise']
            if isinstance(cruise, dict):
                if 'id' not in cruise:
                    self.errors.append(ValidationError(
                        "Missing 'id' in cruise section",
                        path="cruise",
                        severity="warning"))
                # What both consoles accept as a cruise date (#853)
                for name in ('start', 'end'):
                    try:
                        cruise_date(name, cruise.get(name))
                    except ValueError as e:
                        self.errors.append(ValidationError(str(e), path=f"cruise.{name}"))
            else:
                self.errors.append(ValidationError(
                    "'cruise' should be a dictionary with 'id', 'start', 'end'",
                    path="cruise"))

        # Must have loggers
        if 'loggers' not in data:
            self.errors.append(ValidationError(
                "Missing required 'loggers' section"))
            return

        loggers = data['loggers']
        if not isinstance(loggers, dict):
            self.errors.append(ValidationError(
                "'loggers' must be a dictionary",
                path="loggers"))
            return

        # Collect all config names declared by loggers and defined in configs
        declared_configs = set()  # configs referenced by loggers
        defined_configs = set()   # configs defined in top-level 'configs'
        template_configs = set()  # configs that will be generated from templates
        logger_names = set(loggers.keys())
        uses_templates = False
        uses_includes = 'includes' in data

        # Get top-level configs if present
        top_level_configs = data.get('configs', {})
        if isinstance(top_level_configs, dict):
            defined_configs = set(top_level_configs.keys())

        # Get logger templates if present (for inferring generated config names)
        logger_templates = data.get('logger_templates', {})

        # Validate each logger
        for logger_name, logger_def in loggers.items():
            if not isinstance(logger_def, dict):
                self.errors.append(ValidationError(
                    "Logger definition must be a dictionary",
                    path=f"loggers.{logger_name}"))
                continue

            # Logger must have configs or logger_template
            has_configs = 'configs' in logger_def
            has_template = 'logger_template' in logger_def

            if not has_configs and not has_template:
                self.errors.append(ValidationError(
                    "Logger must have 'configs' or 'logger_template'",
                    path=f"loggers.{logger_name}"))
                continue

            # If using template, infer config names from template
            if has_template:
                uses_templates = True
                template_name = logger_def['logger_template']
                template = logger_templates.get(template_name, {})
                template_config_keys = template.get('configs', {})
                if isinstance(template_config_keys, dict):
                    for config_key in template_config_keys.keys():
                        # Template configs get named as logger-configkey
                        template_configs.add(f"{logger_name}-{config_key}")

            # Track declared configs
            if has_configs:
                logger_configs = logger_def['configs']
                if isinstance(logger_configs, list):
                    # List of config names (references)
                    for config_name in logger_configs:
                        declared_configs.add(config_name)
                elif isinstance(logger_configs, dict):
                    # Dict of inline config definitions
                    for config_key, config_def in logger_configs.items():
                        full_name = f"{logger_name}-{config_key}"
                        declared_configs.add(full_name)
                        defined_configs.add(full_name)
                        # Validate inline config - unless it's built from a
                        # config template, which supplies its readers and
                        # writers (#692)
                        if isinstance(config_def, dict) and 'config_template' not in config_def:
                            self._validate_single_logger_config(
                                config_def, f"loggers.{logger_name}.configs.{config_key}")
                            self.keys_checked.add(full_name)

        # Check for configs declared but not defined (skip if using templates)
        if not uses_templates:
            undefined_configs = declared_configs - defined_configs
            for config_name in sorted(undefined_configs):
                self.errors.append(ValidationError(
                    f"Config '{config_name}' is referenced but not defined",
                    path="configs",
                    severity="warning"))

            # Check for extraneous configs not used by any logger
            unused_configs = defined_configs - declared_configs
            for config_name in sorted(unused_configs):
                self.errors.append(ValidationError(
                    f"Config '{config_name}' is defined but not used by any logger",
                    path="configs",
                    severity="warning"))

        # Validate top-level config definitions
        for config_name, config_def in top_level_configs.items():
            if isinstance(config_def, dict):
                self._validate_single_logger_config(
                    config_def, f"configs.{config_name}")
                self.keys_checked.add(config_name)

        # Check modes if present
        if 'modes' in data:
            modes = data['modes']
            if not isinstance(modes, dict):
                self.errors.append(ValidationError(
                    "'modes' must be a dictionary",
                    path="modes"))
            elif not modes:
                self.errors.append(ValidationError(
                    "'modes' is empty",
                    path="modes",
                    severity="warning"))
            else:
                # Validate each mode
                # Include template-generated configs as valid
                all_valid_configs = declared_configs | defined_configs | template_configs

                # Skip detailed mode validation if using includes with templates
                # (configs will be generated at runtime from included templates)
                skip_config_check = uses_includes and uses_templates

                for mode_name, mode_def in modes.items():
                    if isinstance(mode_def, dict):
                        # Dict mapping logger -> config
                        for logger, config in mode_def.items():
                            if logger not in logger_names:
                                self.errors.append(ValidationError(
                                    f"Unknown logger '{logger}'",
                                    path=f"modes.{mode_name}",
                                    severity="warning"))
                            if not skip_config_check and config not in all_valid_configs:
                                self.errors.append(ValidationError(
                                    f"Unknown config '{config}' for logger '{logger}'",
                                    path=f"modes.{mode_name}",
                                    severity="warning"))
                        # Check if all loggers are covered
                        missing_loggers = logger_names - set(mode_def.keys())
                        for logger in sorted(missing_loggers):
                            self.errors.append(ValidationError(
                                f"Logger '{logger}' has no config in this mode",
                                path=f"modes.{mode_name}",
                                severity="warning"))
                    elif isinstance(mode_def, list):
                        # List of config names
                        if not skip_config_check:
                            for config in mode_def:
                                if config not in all_valid_configs:
                                    self.errors.append(ValidationError(
                                        f"Unknown config '{config}'",
                                        path=f"modes.{mode_name}",
                                        severity="warning"))

        # Check for default_mode if modes exist
        if 'modes' in data and 'default_mode' not in data:
            self.errors.append(ValidationError(
                "No 'default_mode' specified (first mode will be used)",
                path="modes",
                severity="warning"))

    def _validate_logger_template(self, data: Dict):
        """Validate a logger template file."""
        templates = data.get('logger_templates', {})
        if not isinstance(templates, dict):
            self.errors.append(ValidationError(
                "'logger_templates' must be a dictionary"))
            return

        for name, template in templates.items():
            if not isinstance(template, dict):
                self.errors.append(ValidationError(
                    "Template must be a dictionary",
                    path=f"logger_templates.{name}"))
                continue

            # Template should have configs
            if 'configs' not in template:
                self.errors.append(ValidationError(
                    "Template should have 'configs'",
                    path=f"logger_templates.{name}",
                    severity="warning"))

    def _validate_config_template(self, data: Dict):
        """Validate a config template file."""
        templates = data.get('config_templates', {})
        if not isinstance(templates, dict):
            self.errors.append(ValidationError(
                "'config_templates' must be a dictionary"))
            return

        for name, template in templates.items():
            if not isinstance(template, dict):
                self.errors.append(ValidationError(
                    "Template must be a dictionary",
                    path=f"config_templates.{name}"))


def validate(file_path: str) -> Tuple[bool, str]:
    """
    Validate a configuration file and return a simple result.

    This is a convenience function for programmatic use (e.g., from listen.py
    or the Django GUI).

    Args:
        file_path: Path to the configuration file to validate

    Returns:
        Tuple of (is_valid, error_message)
        - is_valid: True if file is valid, False otherwise
        - error_message: Empty string if valid, otherwise a formatted error message
    """
    validator = ConfigValidator()
    is_valid, errors = validator.validate_file(file_path)

    if is_valid and not errors:
        return True, ""

    # Format errors into a readable message
    error_lines = [str(e) for e in errors if e.severity == "error"]
    warning_lines = [str(e) for e in errors if e.severity == "warning"]

    message_parts = []
    if error_lines:
        message_parts.extend(error_lines)
    if warning_lines:
        message_parts.extend(warning_lines)

    return is_valid, "\n".join(message_parts)


def validate_files(file_patterns: List[str], verbose: bool = False) -> int:
    """
    Validate multiple files and return exit code.

    Returns:
        0 if all files valid, 1 if any errors found
    """
    validator = ConfigValidator(verbose=verbose)
    all_valid = True
    files_checked = 0
    files_with_errors = 0

    # Expand file patterns
    files = []
    for pattern in file_patterns:
        expanded = glob.glob(pattern)
        if not expanded:
            print(f"Warning: No files match pattern: {pattern}")
        files.extend(expanded)

    if not files:
        print("No files to validate")
        return 1

    for file_path in sorted(files):
        files_checked += 1

        if verbose:
            print(f"\nValidating: {file_path}")

        is_valid, errors = validator.validate_file(file_path)

        if not is_valid or errors:
            files_with_errors += 1
            all_valid = False

            if not verbose:
                print(f"\n{file_path}:")

            for error in errors:
                print(f"  {error}")
        elif verbose:
            print("  OK")

    # Summary
    print(f"\n{'='*60}")
    print(f"Validated {files_checked} file(s): ", end="")
    if all_valid:
        print("All valid")
    else:
        print(f"{files_with_errors} with errors/warnings")

    return 0 if all_valid else 1


def main():
    parser = argparse.ArgumentParser(
        description="Validate OpenRVDAS configuration files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
It checks structure, class names and keys. It doesn't build readers or
writers, so it can't tell whether a port, device or database is reachable,
or whether a component's arguments will work: "All valid" means "well
formed", not "will run".

Examples:
  %(prog)s config.yaml                    Validate a single file
  %(prog)s -v config.yaml                 Verbose output
  %(prog)s contrib/devices/*.yaml         Validate all device definitions
  %(prog)s test/configs/*.yaml            Validate all test configs
""")
    parser.add_argument('files', nargs='+', help='File(s) or pattern(s) to validate')
    parser.add_argument('-v', '--verbose', action='store_true',
                        help='Verbose output')

    args = parser.parse_args()
    sys.exit(validate_files(args.files, verbose=args.verbose))


if __name__ == '__main__':
    main()
