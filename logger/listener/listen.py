#!/usr/bin/env python3
"""Instantiates and runs the Listener class. Try
```
  listen.py --help
```
for details.

Examples:
  ```
  logger/listener/listen.py \
    --logfile test/NBP1700/s330/raw/NBP1700_s330 \
    --interval 0.25 \
    --transform_slice 1: \
    --transform_timestamp \
    --transform_prefix s330 \
    --write_file -
  ```
(Reads lines from the Seapath300 sample logfiles every 0.25 seconds,
strips the old timestamps off, prepends a new one, then the prefix
's330', then writes the result to stdout.)
  ```
  logger/listener/listen.py \
    --config_file test/configs/simple_logger.yaml
  ```
(Instantiates logger from config file that says to read from the
project's LICENSE file, prepend a timestamp and the string "license:"
and writ to stdout every 0.2 seconds.)

The listen.py script is essentially a form of 'cat' on steroids,
reading records from files, serial or network ports, modifying what it
receives, then writing it back out to somewhere else.

For fun, you can even run listen.py as an Ouroboros script, feeding it on its
own output:
```
  echo x > tmp
  listen.py --file tmp --prefix p --write_file tmp --tail --interval 1 -v -v
```
"""
import argparse
import importlib
import inspect
import logging
import os
import pprint
import re
import signal
import sys
import threading
import time

from os.path import dirname, realpath


# flake8: noqa E402, F406
from logger.readers import *
from logger.transforms import *
from logger.writers import *
from logger.utils import read_config, timestamp, nmea_parser, record_parser
from logger.utils.stderr_logging import StdErrLoggingHandler, STDERR_FORMATTER
from logger.listener.listener import Listener
from logger.readers.reader import Reader

# The top-level config keys ListenerFromLoggerConfig accepts: the Listener's
# arguments. Any other key is refused, except the deprecated ones, which are
# no longer used and are dropped with a warning.
CONFIG_KEYS = set(inspect.signature(Listener.__init__).parameters) - {'self'}
DEPRECATED_CONFIG_KEYS = {'check_format'}

# With --parent_pid, how often to check that our parent is still alive, and
# how long to allow for an orderly shutdown once it isn't (#829).
PARENT_CHECK_INTERVAL = 1
PARENT_GONE_GRACE = 10


################################################################################
# Keys in a component's config whose values are themselves components, or
# lists of them. The singular 'reader' and 'writer' are for components that
# wrap one, such as TimeoutReader.
COMPONENT_KEYS = ('readers', 'reader', 'transforms', 'writers', 'writer', 'mirror_to')


############################
def component_from_config(spec, allowed=None):
    """Build a reader, transform or writer, or a list of them, from its config:

        {'class': 'UDPReader', 'module': ..., 'kwargs': {...}, 'mirror_to': ...}

    Components named under 'readers', 'reader', 'transforms', 'writers',
    'writer' and 'mirror_to' are built too. A class is found in 'module' if
    one is given (local/ and contrib/ modules included), otherwise among the
    classes this file imports.

    allowed - None to build anything, as the Listener does: whoever writes
        a cruise definition can already run code on the machine. Otherwise
        a callable allowed(key, module_name, cls) that raises ValueError to
        refuse a component, where key is the config key the component was
        named under ('readers', 'mirror_to' ...), or None at the top level.
        The whole spec is checked before anything is built, so a refusal
        leaves nothing half-built: for each component, allowed is called
        with cls=None before its module is imported, since importing runs
        the module's code, and again with the class once it's found. See
        connection_test_allowed() for the rules the web UI applies.
    """
    if allowed is not None:
        _check_spec(spec, allowed, None)
    return _build_component(spec)


############################
def _resolve_class(spec):
    """Return the class a component spec names, importing its module if
    it gives one."""
    class_name = spec.get('class')
    if class_name is None:
        raise ValueError('missing "class" definition in "{}"'.format(spec))

    # Are they telling us where the class definition is? If so import it
    class_module_name = spec.get('module')
    if class_module_name is not None:
        module = _import_module(class_module_name)
        class_const = getattr(module, class_name, None)
        if not class_const:
            raise ValueError('No component class "{}" found in module "{}"'.format(
                class_name, class_module_name))
    else:
        # If they haven't given us a 'module' declaration, assume class
        # is something that's already defined.
        class_const = globals().get(class_name)
        if not class_const:
            raise ValueError('No component class "{}" found: "{}"'.format(
                class_name, spec))
    return class_const


############################
def _check_spec(spec, allowed, key):
    """Apply allowed() to every component in spec, without building any."""
    if isinstance(spec, list):
        for element in spec:
            _check_spec(element, allowed, key)
        return
    if not isinstance(spec, dict):
        raise ValueError('component config must be a dict or list; got: "{}"'.format(spec))
    allowed(key, spec.get('module'), None)
    allowed(key, spec.get('module'), _resolve_class(spec))
    kwargs = spec.get('kwargs') or {}
    if not isinstance(kwargs, dict):
        raise ValueError('Received config dict of type "%s" (instead of dict)' % type(kwargs))
    for nested_key, value in kwargs.items():
        if nested_key in COMPONENT_KEYS and value:
            _check_spec(value, allowed, nested_key)
    if spec.get('mirror_to'):
        _check_spec(spec['mirror_to'], allowed, 'mirror_to')


############################
def _build_component(spec):
    """Build a component, or a list of them, from its config."""
    if not type(spec) in [list, dict]:
        raise ValueError('class_kwargs_from_config expected dict or list; '
                         'got: "{}"'.format(spec))

    # If we've got a list, recurse on each element
    if type(spec) is list:
        return [_build_component(c) for c in spec]

    class_name = spec.get('class')
    class_const = _resolve_class(spec)

    # Get the keyword args for the component
    kwarg_dict = spec.get('kwargs', {})
    try:
        kwargs = _component_kwargs(kwarg_dict)
    except (ValueError, RuntimeError) as e:
        raise ValueError('Class "%s": %s' % (class_name, e))

    if not kwargs:
        logging.debug('No kwargs found for component {}'.format(class_name))

    # Support mirror_to as a top-level sibling of 'class'/'kwargs'.
    # mirror_to inside kwargs also works and is grandfathered.
    mirror_to_spec = spec.get('mirror_to')
    if mirror_to_spec and 'mirror_to' not in kwargs:
        kwargs['mirror_to'] = _build_component(mirror_to_spec)

    # Instantiate!
    logging.debug('Instantiating {}({})'.format(class_name, kwargs))
    try:
        component = class_const(**kwargs)
    except (TypeError, ValueError, RuntimeError) as e:
        raise ValueError('Class {}: {}\nClass definition: {}'.format(
            class_name, e, pprint.pformat(spec)))
    return component


############################
def _component_kwargs(config_dict):
    """Parse kwargs from a config dict, building the components named by
    COMPONENT_KEYS."""
    if not config_dict:
        return {}

    if not isinstance(config_dict, dict):
        raise ValueError('Received config dict of type "%s" (instead of dict)'
                         % type(config_dict))

    kwargs = {}
    for key, value in config_dict.items():
        if key in COMPONENT_KEYS:
            if not value:
                raise ValueError('declaration of "%s" in class has no kwargs?!?' % key)
            kwargs[key] = _build_component(value)

        # If value is a simple float/int/string/etc, just add to keywords
        elif value is None or type(value) in [float, bool, int, str, list, dict]:
            kwargs[key] = value

        # Else what do we have?
        else:
            raise ValueError('unexpected key:value in configuration: '
                             '{}: {}'.format(key, str(value)))
    return kwargs


############################
def _import_module(class_module_name):
    """Import a module named by a 'module' declaration in a logger config.

    Configs may name modules that live in the OpenRVDAS tree but are
    deliberately not installed as packages: contrib/ and local/ are both
    excluded from [tool.setuptools.packages.find] in pyproject.toml. When
    listen.py is run as a script, or via its 'listen' console entry point,
    sys.path[0] is the script's own directory rather than the OpenRVDAS
    root, so those modules can't be found. Add the root and retry once.

    (Loggers started by LoggerRunner don't hit this: it runs them as
    'python -m logger.listener.listen' with cwd set to the OpenRVDAS root,
    which puts the root on sys.path already.)
    """
    try:
        return importlib.import_module(class_module_name)
    except ModuleNotFoundError as e:
        # Only retry if the requested module's own top-level package is
        # what's missing. If the module was found but one of *its* imports
        # failed - e.g. a contrib driver whose hardware library isn't
        # installed - the repo root won't help, and retrying would only
        # obscure the real error.
        if e.name != class_module_name.split('.')[0]:
            raise
        openrvdas_root = dirname(dirname(dirname(realpath(__file__))))
        if openrvdas_root in sys.path:
            raise
        logging.debug('Module "%s" not found; adding "%s" to sys.path and '
                      'retrying.', class_module_name, openrvdas_root)
        sys.path.append(openrvdas_root)
        return importlib.import_module(class_module_name)


################################################################################
# What the web UI's Test Connection page may build from a request (#767).
#
# Test Connection is the one place where text from the network becomes
# constructed components: the web UI never writes cruise definitions, it
# only loads files already on the server. So these rules are the whole
# boundary between "logged in to the web UI" and "runs code on the server".
#
# - module: only from the OpenRVDAS tree. Importing a module runs it, so
#   this is checked before the import.
# - Every component is a reader whose own class declares
#   TEST_CONNECTION_OK = True. Being a Reader isn't a safety property
#   (TextFileReader can return any file the server can read,
#   PolledSerialReader sends commands to instruments), and the flag isn't
#   inherited: PolledSerialReader subclasses SerialReader, and a ship's
#   subclass may add a command channel. Readers that connect out (TCP, MQTT,
#   Redis, Modbus TCP, CachedDataReader...) can reach any host the request
#   names; that's acceptable behind the web UI's login, and documented.
# - No transforms, writers or mirror_to anywhere. A connection test only
#   needs a device's raw records, and transforms aren't all harmless
#   (ToSealogTransform reads a file named in its kwargs).
CONNECTION_TEST_MODULE_PREFIXES = ('local.', 'contrib.', 'logger.')


def connection_test_allowed(key, module_name, cls):
    """allowed= rules for component_from_config() when the config comes
    from the web UI's Test Connection page. Raises ValueError to refuse."""
    if key not in (None, 'readers', 'reader'):
        raise ValueError(f'"{key}" isn\'t allowed in a connection test, '
                         f'which only builds readers')
    if module_name is not None and not module_name.startswith(
            CONNECTION_TEST_MODULE_PREFIXES):
        raise ValueError(f'Module "{module_name}" isn\'t allowed in a connection '
                         f'test: only modules under '
                         f'{", ".join(p.rstrip(".") for p in CONNECTION_TEST_MODULE_PREFIXES)}')
    if cls is None:
        return
    if not (inspect.isclass(cls) and issubclass(cls, Reader)):
        raise ValueError(f'"{getattr(cls, "__name__", cls)}" isn\'t a reader')
    if cls.__dict__.get('TEST_CONNECTION_OK') is not True:
        raise ValueError(f'{cls.__name__} doesn\'t allow connection tests. A reader '
                         f'that only receives data can declare '
                         f'TEST_CONNECTION_OK = True in its own class')


################################################################################
class ListenerFromLoggerConfig(Listener):
    """Helper class for instantiating a Listener object from a Python dict."""
    ############################

    def __init__(self, config, log_level=None):
        """Create a Listener from a Python config dict."""

        if not isinstance(config, dict):
            raise ValueError('ListenerFromLoggerConfig expects config of type '
                             '"dict" but received one of type "%s": %s'
                             % (type(config), str(config)))

        # Work on a shallow copy so we never mutate the caller's config dict.
        config = dict(config)

        # Refuse top-level keys the Listener doesn't accept, before building
        # anything. Ignoring one would let a typo ('writer', 'transfroms')
        # leave a logger that runs and silently skips a stage (#788). Only
        # the deprecated keys are dropped, with a warning.
        for key in [k for k in config if k not in CONFIG_KEYS]:
            if key in DEPRECATED_CONFIG_KEYS:
                logging.warning('Ignoring deprecated config key "%s"', key)
                del config[key]
            else:
                raise ValueError('Config for %s: unknown key "%s"; valid keys are %s'
                                 % (config.get('name', 'unknown logger'), key,
                                    ', '.join(sorted(CONFIG_KEYS))))

        # Handle 'stderr_writers' at the top level only: instantiate the
        # specified writers and route this logger's stderr to them. We pop it
        # here so it is handled exactly once (rather than being re-examined
        # inside the recursive kwarg parsing) and is not forwarded on to the
        # Listener constructor.
        stderr_writers_spec = config.pop('stderr_writers', None)
        if stderr_writers_spec:
            stderr_writers = self._class_kwargs_from_config(stderr_writers_spec)
            logging.getLogger().addHandler(StdErrLoggingHandler(stderr_writers))

        # Extract keyword args from config and instantiate.
        logging.debug('ListenerFromLoggerConfig instantiating logger '
                      'config: %s', pprint.pformat(config))
        try:
            kwargs = self._kwargs_from_config(config)
        except ValueError as e:
            config_name = config.get('name', 'unknown logger')
            raise ValueError('Config for %s: %s' % (config_name, e))

        super().__init__(**kwargs)

    ############################
    def _kwargs_from_config(self, config_dict):
        """Parse kwargs from a config dict, building the components named by
        'readers', 'transforms', 'writers' and their kin."""
        return _component_kwargs(config_dict)

    ############################
    @staticmethod
    def _import_module(class_module_name):
        return _import_module(class_module_name)

    ############################
    def _class_kwargs_from_config(self, class_json):
        """Build a component, or a list of them, from its config."""
        return component_from_config(class_json)


################################################################################
class ListenerFromLoggerConfigString(ListenerFromLoggerConfig):
    """Helper class for instantiating a Listener object from a JSON/YAML string"""
    ############################

    def __init__(self, config_str, log_level=None):
        """Create a Listener from a JSON config string."""
        config = read_config.parse(config_str)
        config = read_config.expand_cruise_definition(config)
        logging.info('Received config string: %s', pprint.pformat(config))
        super().__init__(config=config)


################################################################################
class ListenerFromLoggerConfigFile(ListenerFromLoggerConfig):
    """Helper class for instantiating a Listener object from a JSON config."""
    ############################

    def __init__(self, config_file, config_name=None, log_level=None):
        """Create a Listener from a Python config file. If the file name
        format is file_name:config, then assume the file_name is that of a
        cruise definition, and look for the config itself under the
        'configs:' key of the file's YAML.
        """
        # If they've got a ':' in the config file name, then we're
        # expecting them to also give us a config name to look for.
        if config_file.find(':') > 0:
            (config_file, config_name) = config_file.split(':', maxsplit=1)
        config = read_config.read_config(config_file)

        # If we're loading a single config from a cruise definition file,
        # expand the file.
        if config_name:
            config = read_config.expand_cruise_definition(config)

            config_dict = config.get('configs')
            if not config_dict:
                raise ValueError('Configuration name "%s" specified, but no '
                                 '"configs" section found in file "%s"'
                                 % (config_name, config_file))
            config = config_dict.get(config_name)
            if not config:
                raise ValueError('Configuration name "%s" not found in file "%s"'
                                 % (config_name, config_file))

        logging.info('Loaded config file: %s', pprint.pformat(config))
        super().__init__(config=config)


################################################################################
def build_arg_parser():
    """Construct the argparse.ArgumentParser for the listen.py CLI."""
    parser = argparse.ArgumentParser(
        epilog='Note that arguments are parsed and applied IN ORDER, so if you '
        'want a flag like --tail to be applied to a reader, or --slice_separator '
        'to be applied to --transform_slice, it must appear before that reader on '
        'the command line. Similarly, transforms will be added to the queue and '
        'applied in the order they appear on the command line; multiple '
        'specifications of a reader, writer or transform will result in multiple '
        'instances of it being created. Trust us, that\'s a feature.'
    )

    ############################
    # Set up from config file
    parser.add_argument('--config_file', dest='config_file', default=None,
                        help='Read Listener configuration from YAML/JSON file. '
                        'If argument contains a colon, it will be interpreted '
                        'as cruise_def_file_name:logger_config, and the script '
                        'will look for a logger config name under the file\'s '
                        '"configs" section. '
                        'If specified, no other command line arguments (except '
                        '-v) are allowed.')

    parser.add_argument('--config_string', dest='config_string', default=None,
                        help='Read Listener configuration from YAML/JSON string. '
                        'If specified, no other command line arguments (except '
                        '-v) are allowed.')

    # New positional argument for config file
    parser.add_argument('config_file_positional', nargs='?', default=None,
                        help='Read Listener configuration from YAML/JSON file '
                        '(Alternative to --config_file).')

    ############################
    # Readers
    parser.add_argument('--network', dest='network', default=None,
                        help='Comma-separated network addresses to read from.  '
                        'NOTE: This has been REPLACED by --udp and --tcp.')

    parser.add_argument('--tcp', dest='tcp', default=None,
                        help='Comma-separated tcp address to read from, '
                        'where an address is of format [source:]port[,...] and '
                        'source, when provided, is the address of the '
                        'interface you want to listen on.  NOTE: This replaces '
                        'the old --network argument.')

    parser.add_argument('--udp', dest='udp', default=None,
                        help='Comma-separated udp addresses to read from, '
                        'where an address is of format [source:]port[,...] and '
                        'source, when provided, is either the address of the '
                        'interface you want to listen on, or a multicast '
                        'group.  NOTE: This replaces the old --network argument.')

    parser.add_argument('--udp_reuseport', dest='udp_reuseport',
                        action='store_true', default=False,
                        help='Set SO_REUSEPORT on --udp sockets, so they can '
                        'share a port with another reader - typically a '
                        'running logger, to snoop on its data. The other '
                        'reader must set it too: parse_data_logger_template '
                        'does by default (raw_udp_reuseport), '
                        'udp_logger_template does if udp_reuseport: true, and '
                        'any UDPReader does with reuseport: true in its kwargs. '
                        'On Linux both must also run as the '
                        'same user (e.g. sudo -u rvdas listen ...). Every '
                        'reader gets a copy of broadcast and multicast '
                        'packets, but each unicast packet goes to only one of '
                        'them: on Linux, all of one sender\'s packets may go '
                        'to this one, so the running logger gets nothing '
                        'until listen exits.')

    parser.add_argument('--database', dest='database', default=None,
                        help='Format: user@host:database:field1,field2,... '
                        'Read specified fields from database. If no fields are '
                        'specified, read all fields in database. Should '
                        'be accompanied by the --database_password flag.')

    parser.add_argument('--file', dest='file', default=None,
                        help='Comma-separated files to read from in parallel. '
                        'Note that wildcards in a filename will be expanded, '
                        'and the resulting files read sequentially. A single '
                        'dash (\'-\') will be interpreted as stdout.')

    parser.add_argument('--logfile', dest='logfile', default=None,
                        help='Comma-separated logfile base filenames to read '
                        'from in parallel. Logfile dates will be added '
                        'automatically.')

    parser.add_argument('--logfile_use_timestamps', dest='logfile_use_timestamps',
                        action='store_true', default=False,
                        help='Make LogfileReaders deliver records at intervals '
                        'corresponding to the intervals indicated by the stored '
                        'record timestamps.')

    parser.add_argument('--cached_data', dest='cached_data_server', default=None,
                        help='Read from cached data server with argument '
                        'field_1,field2,...[@host:port]. Defaults to '
                        'localhost:8766.')

    parser.add_argument('--redis', dest='redis', default=None,
                        help='Redis pubsub channel[@host[:port]] to read from. '
                        'Defaults to localhost:6379.')

    parser.add_argument('--serial', dest='serial', default=None,
                        help='Comma-separated serial port spec containing at '
                        'least port=[port], but also optionally baudrate, '
                        'timeout, max_bytes and/or other SerialReader '
                        'parameters.')

    parser.add_argument('--interval', dest='interval', type=float, default=0,
                        help='Number of seconds between reads')

    parser.add_argument('--tail', dest='tail',
                        action='store_true', default=False, help='Do not '
                        'exit after reading file EOF; continue to check for '
                        'additional input.')

    parser.add_argument('--refresh_file_spec', dest='refresh_file_spec',
                        action='store_true', default=False, help='When at EOF '
                        'and --tail is specified, check for new matching files '
                        'that may have appeared since our last attempt to read.')

    ############################
    # Transforms
    parser.add_argument('--transform_prefix', dest='prefix', default='',
                        help='Prefix each record with this string')

    parser.add_argument('--transform_nmea', dest='nmea', action='store_true',
                        default=False, help='Build NMEA-formatted sentence from '
                        'data fields')

    parser.add_argument('--transform_timestamp', dest='timestamp',
                        action='store_true', default=False,
                        help='Timestamp each record as it is read')

    parser.add_argument('--transform_slice', dest='slice', default='',
                        help='Return only the specified (space-separated) '
                        'fields of a text record. Can be comma-separated '
                        'integer values and/or ranges, e.g. "1,3,5:7,-1". '
                        'Note: zero-base indexing, so "1:" means "start at '
                        'second element.')

    parser.add_argument('--slice_separator', dest='slice_separator', default=None,
                        help='Field separator for --slice.')

    parser.add_argument('--transform_regex_filter', dest='regex_filter',
                        default='',
                        help='Only pass records containing this regex.')

    parser.add_argument('--transform_extract', dest='extract',
                        default='', help='Extract the named field from '
                        'passed DASRecord or data dict.')

    parser.add_argument('--transform_qc_filter', dest='qc_filter',
                        default='', help='Pass nothing unless the fields in the '
                        'received DASRecord exceed comma-separated '
                        '<field_name>:<lower>:<upper> bounds.')

    parser.add_argument('--transform_parse_nmea', dest='parse_nmea',
                        action='store_true', default=False,
                        help='Convert tagged, timestamped NMEA records into '
                        'Python DASRecords.')
    parser.add_argument('--parse_nmea_message_path',
                        dest='parse_nmea_message_path',
                        default=nmea_parser.DEFAULT_MESSAGE_PATH,
                        help='Comma-separated globs of NMEA message definition '
                        'file names, e.g. '
                        'local/usap/message/*.yaml')
    parser.add_argument('--parse_nmea_sensor_path',
                        dest='parse_nmea_sensor_path',
                        default=nmea_parser.DEFAULT_SENSOR_PATH,
                        help='Comma-separated globs of NMEA sensor definition '
                        'file names, e.g. '
                        'local/usap/sensor/*.yaml')
    parser.add_argument('--parse_nmea_sensor_model_path',
                        dest='parse_nmea_sensor_model_path',
                        default=nmea_parser.DEFAULT_SENSOR_MODEL_PATH,
                        help='Comma-separated globs of NMEA sensor model '
                        'definition file names, e.g. '
                        'local/usap/sensor_model/*.yaml')

    parser.add_argument('--transform_parse', dest='parse',
                        action='store_true', default=False,
                        help='Convert tagged, records into dict of values (or'
                        'JSON or DASRecords if --parse_to_json or '
                        '--parse_to_das_record are specified).')
    parser.add_argument('--parse_definition_path',
                        dest='parse_definition_path',
                        default=record_parser.DEFAULT_DEFINITION_PATH,
                        help='Comma-separated globs of device definition '
                        'file names, e.g. '
                        'local/usap/devices/*.yaml')
    parser.add_argument('--parse_to_json',
                        dest='parse_to_json', action='store_true',
                        help='If specified, parser outputs JSON.')
    parser.add_argument('--parse_to_das_record',
                        dest='parse_to_das_record', action='store_true',
                        help='If specified, parser outputs DASRecords.')

    parser.add_argument('--time_format', dest='time_format',
                        default=timestamp.TIME_FORMAT,
                        help='Format in which to expect time strings.')

    parser.add_argument('--transform_aggregate_xml', dest='aggregate_xml',
                        default='', help='Aggregate records of XML until a '
                        'completed XML record whose outer element matches '
                        'the specified tag has been seen, then pass it along '
                        'as a single record.')

    parser.add_argument('--transform_max_min', dest='max_min',
                        action='store_true', default=False,
                        help='Return only values that exceed the '
                        'previously-seen max or min for a field, annotated by '
                        'the name "field:max" or "field:min".')

    parser.add_argument('--transform_count', dest='count',
                        action='store_true', default=False,
                        help='Return the count of number of times fields in '
                        'the passed record have been seen, annotated by '
                        'the name "field:count".')

    parser.add_argument('--transform_to_json', dest='to_json',
                        action='store_true', default=False,
                        help='Convert the passed value to a JSON string')

    parser.add_argument('--transform_to_json_pretty', dest='to_json_pretty',
                        action='store_true', default=False,
                        help='Convert the passed value to a pretty-printed '
                        'JSON string')

    parser.add_argument('--transform_from_json', dest='from_json',
                        action='store_true', default=False,
                        help='Convert the passed string, assumed to be JSON '
                        'to a dict.')

    parser.add_argument('--transform_from_json_to_das_record',
                        dest='from_json_to_das_record',
                        action='store_true', default=False,
                        help='Convert the passed string, assumed to be JSON '
                        'to a DASRecord.')

    parser.add_argument('--transform_to_das_record', dest='to_das_record',
                        default=None, help='Convert the passed value to a '
                        'DASRecord with single field whose name is the string '
                        'specified here.')

    ############################
    # Writers
    parser.add_argument('--write_file', dest='write_file', default=None,
                        help='File(s) to write to (\'-\' for stdout)')

    parser.add_argument('--write_logfile', dest='write_logfile', default=None,
                        help='Filename base to write to. A date string that '
                        'corresponds to the timestamped date of each record '
                        'Will be appended to filename, with one file per date.')

    parser.add_argument('--write_network', dest='write_network', default=None,
                        help='Network address(es) to write to.  NOTE: This has '
                        'been REPLACED by --write_udp and --write_tcp.')

    parser.add_argument('--write_tcp', dest='write_tcp', default=None,
                        help='TCP destination host/IP(s) and port(s) to write '
                        'to. Format destination:port[,...].  NOTE: This replaces '
                        'the old --write_network argument.')

    parser.add_argument('--write_udp', dest='write_udp', default=None,
                        help='UDP interface(s) and port(s) to write to. Format '
                        '[destination:]port[,...].  NOTE: This replaces the old '
                        '--write_network argument.')

    parser.add_argument('--write_serial', dest='write_serial', default=None,
                        help='Comma-separated serial port spec containing at '
                        'least port=[port], but also optionally baudrate, '
                        'timeout, max_bytes and/or other SerialReader '
                        'parameters.')

    parser.add_argument('--network_eol', dest='network_eol', default=None,
                        help='Optional EOL string to add to writen records.')

    parser.add_argument('--encoding', dest='encoding', default='utf-8',
                        help="Optional encoding of records.  Default is utf-8, "
                        "specify '' for raw/binary.  NOTE: This applies to ALL "
                        "readers/writers/transforms, as you need to have one "
                        "consistent encoding from start to finish.")

    parser.add_argument('--write_redis', dest='write_redis', default=None,
                        help='Redis pubsub channel[@host[:port]] to write to. '
                        'Defaults to localhost:6379.')

    parser.add_argument('--write_record_screen', dest='write_record_screen',
                        action='store_true', default=False,
                        help='Display the most current DASRecord field values '
                        'on the terminal.')

    parser.add_argument('--write_database', dest='write_database', default=None,
                        help='user@host:database to write to. Should be '
                        'accompanied by the --database_password flag.')

    parser.add_argument('--database_password', dest='database_password',
                        default=None, help='Password for database specified by '
                        '--write_database and/or --read_database.')

    parser.add_argument('--write_cached_data_server',
                        dest='write_cached_data_server', default=None,
                        help='Write to a CachedDataServer at the specified '
                        'host:port')

    parser.add_argument('--check_format', dest='check_format',
                        action='store_true', default=False, help='Deprecated ')

    parser.add_argument('--parent_pid', dest='parent_pid', type=int,
                        default=None,
                        help='Stop when the process with this pid is no longer '
                        'our parent. LoggerRunner passes its own pid, so a '
                        'logger stops if the logger manager dies, rather than '
                        'running on as an orphan.')

    parser.add_argument('-v', '--verbosity', dest='verbosity',
                        default=0, action='count',
                        help='Increase output verbosity')

    return parser


################################################################################
def setup_logging(verbosity):
    """Configure root logging for the CLI from a -v count."""
    LOG_LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}
    log_level = LOG_LEVELS[min(verbosity, max(LOG_LEVELS))]
    logging.getLogger().setLevel(log_level)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(STDERR_FORMATTER)
    logging.root.handlers = [console_handler]


################################################################################
def parse_addr_list(spec, flag, parser):
    """Parse a comma-separated list of '[host:]port' specs into a list of
    (host, port) tuples. 'host' defaults to '' when omitted (i.e. for a bare
    'port'). Calls parser.error() on malformed input.

    Used for --tcp/--udp/--write_tcp/--write_udp, whose address grammar is
    identical.
    """
    result = []
    for addr_str in spec.split(','):
        addr = addr_str.split(':')
        if len(addr) > 2:
            parser.error('Format error for %s argument. Format should be '
                         '[host:]port[,...]' % flag)
        if len(addr) < 2:
            addr.insert(0, '')
        result.append((addr[0], int(addr[1])))
    return result


################################################################################
def listener_from_config_args(argv, parser, parsed_args):
    """Build a Listener from --config_file/--config_string. Enforces that no
    other (non -v) arguments were given alongside the config argument.
    Returns the Listener, or None if no config argument was supplied."""
    # Resolve positional config-file argument, if present.
    if parsed_args.config_file_positional:
        if parsed_args.config_file:
            parser.error('You may not specify both a positional config file and --config_file')
        parsed_args.config_file = parsed_args.config_file_positional

    if parsed_args.config_file and parsed_args.config_string:
        parser.error('You may not specify both --config_file and --config_string')

    if not (parsed_args.config_file or parsed_args.config_string):
        return None

    # Ensure that no other flags have been specified.
    i = 1
    while i < len(argv):
        if argv[i] in ['-v', '--verbosity']:
            i += 1
        elif '--config_file'.find(argv[i]) == 0:
            i += 2
        elif '--config_string'.find(argv[i]) == 0:
            i += 2
        elif '--parent_pid'.find(argv[i]) == 0:
            i += 2
        elif argv[i] == parsed_args.config_file:
            # If the positional argument matches the config file, skip it
            i += 1
        else:
            parser.error('When --config_file or --config_string are '
                         'specified, no other command line args except -v '
                         'and --parent_pid may be used: '
                         '{}'.format(argv[i]))

    # Read config file or JSON string and instantiate.
    if parsed_args.config_file:
        return ListenerFromLoggerConfigFile(parsed_args.config_file)
    return ListenerFromLoggerConfigString(parsed_args.config_string)


################################################################################
def listener_from_cli_args(argv, parser, parsed_args):  # noqa: C901
    """Build a Listener by parsing the readers/transforms/writers from the
    command line. Arguments are processed IN ORDER (see the parser epilog) so
    that transform ordering follows command-line ordering."""
    ############################
    # Where we'll store our components
    readers = []
    transforms = []
    writers = []
    stderr_writers = []
    warned_reuseport = False

    ############################
    # Parse args out. We do this in a rather non-standard way to use the
    # order of args on the command line to determine the order of our
    # transforms. Specifically: break command line up into sections that
    # end with the next '-'-prefixed argument (excluding the empty
    # argument '-' and arguments starting with a negative number),
    # and process those sections sequentially, adding
    # them to the 'args' namespace as we go.
    #
    # So
    #
    #    listen.py  -v 1 2 3 -w -x - -y -4 -1,1 -z
    #
    # will be processed in five chunks:
    #
    #    ['-v', '1', '2', '3']
    #    ['-w']
    #    ['-x', '-']
    #    ['-y', '-4', '-1,1']
    #    ['-z']
    #
    #
    # Functionally, it means that
    #
    #    --transform_a <params_a> --transform_b <params_b>
    #
    # will push transform_a into the transform list before transform_b,
    # (meaning it will be applied to records first), while
    #
    #    --transform_b <params_b> --transform_a <params_a>
    #
    # will do the opposite. It also means that repeating a transform on
    # the command line will apply it twice. Repetitions of readers or
    # writers will create multiple instances but, since readers and
    # writers are applied in parallel, ordering is irrelevant.

    arg_start = arg_end = 1   # start at beginning of args, minus script name;
    all_args = None           # initial namespace is empty

    # Loop while we have args left
    while arg_end <= len(argv):

        arg_start = arg_end
        arg_end += 1

        # Get everything up to, but not including, the next arg beginning with '-'
        # that isn't a plain '-' or something numeric.
        while arg_end < len(argv):
            next_arg = argv[arg_end]
            if next_arg.find('-') == 0:
                if next_arg != '-' and not re.match(r'^-\d', next_arg):  # noqa: W605
                    break
            arg_end += 1

        # We have our next set of arguments - parse them
        arg_list = argv[arg_start:arg_end]
        logging.debug('next set of command line arguments: %s', arg_list)

        # These are just the new values
        new_args = parser.parse_args(arg_list)

        # We also want to accumulate old arguments so that we have access
        # to flags that have been previously set.
        all_args = parser.parse_args(arg_list, all_args)

        logging.debug('namespace of all command-line args so far: %s', all_args)

        ##########################
        # Now go through new_args and see what they want us to do. Draw
        # on all_args for the previously-set options that a reader,
        # transform or writer might need.

        ##########################
        # Readers
        if new_args.file:
            for filename in new_args.file.split(','):
                readers.append(TextFileReader(
                    file_spec=filename, tail=all_args.tail,
                    refresh_file_spec=all_args.refresh_file_spec))

        if new_args.network:
            encoding = parsed_args.encoding
            for addr in new_args.network.split(','):
                readers.append(NetworkReader(network=addr, encoding=encoding))

        if new_args.tcp:
            eol = all_args.network_eol
            encoding = parsed_args.encoding
            for source, port in parse_addr_list(new_args.tcp, '--tcp', parser):
                readers.append(TCPReader(source, port, eol=eol, encoding=encoding))

        if new_args.udp:
            encoding = parsed_args.encoding
            if parsed_args.udp_reuseport and not warned_reuseport:
                logging.warning('--udp_reuseport: sharing the port with any reader '
                                'that also sets reuseport. Broadcast and multicast '
                                'packets reach both, but each unicast packet goes '
                                'to only one: a running logger may get none of '
                                'them until listen exits.')
                warned_reuseport = True
            for source, port in parse_addr_list(new_args.udp, '--udp', parser):
                readers.append(UDPReader(source, port, encoding=encoding,
                                         reuseport=parsed_args.udp_reuseport))

        if new_args.redis:
            for channel in new_args.redis.split(','):
                readers.append(RedisReader(channel=channel))

        if new_args.logfile:
            for filebase in new_args.logfile.split(','):
                readers.append(LogfileReader(
                    filebase=filebase, use_timestamps=all_args.logfile_use_timestamps,
                    time_format=all_args.time_format,
                    refresh_file_spec=all_args.refresh_file_spec))

        if new_args.cached_data_server:
            fields = new_args.cached_data_server
            server = None
            if fields.find('@') > 0:
                fields, server = fields.split('@')
            subscription = {'fields': {f: {'seconds': 0} for f in fields.split(',')}}
            if server:
                readers.append(CachedDataReader(subscription=subscription,
                                                data_server=server))
            else:
                readers.append(CachedDataReader(subscription=subscription))

        # For each comma-separated spec, parse out values for
        # user@host:database:data_id[:message_type]. We count on
        # --database_password having been specified somewhere.
        if new_args.database:
            password = all_args.database_password
            (user, host_db) = new_args.database.split('@')
            (host, database) = host_db.split(':', maxsplit=1)
            if ':' in database:
                (database, fields) = database.split(':')
            else:
                fields = None
            readers.append(DatabaseReader(fields=fields,
                                          database=database, host=host,
                                          user=user, password=password))

        # SerialReader is a little more complicated than other readers
        # because it can take so many parameters. Use the kwargs trick to
        # pass them all in.
        if new_args.serial:
            kwargs = {}
            for pair in new_args.serial.split(','):
                (key, value) = pair.split('=')
                kwargs[key] = value
            readers.append(SerialReader(**kwargs))

        ##########################
        # Transforms
        if new_args.slice:
            transforms.append(SliceTransform(new_args.slice,
                                             all_args.slice_separator))
        if new_args.nmea:
            transforms.append(NMEATransform(new_args.nmea))
        if new_args.timestamp:
            transforms.append(TimestampTransform(time_format=all_args.time_format))
        if new_args.prefix:
            transforms.append(PrefixTransform(new_args.prefix))
        if new_args.extract:
            transforms.append(ExtractFieldTransform(new_args.extract))
        if new_args.regex_filter:
            transforms.append(RegexFilterTransform(new_args.regex_filter))
        if new_args.qc_filter:
            transforms.append(QCFilterTransform(new_args.qc_filter))
        if new_args.parse_nmea:
            transforms.append(
                ParseNMEATransform(
                    message_path=all_args.parse_nmea_message_path,
                    sensor_path=all_args.parse_nmea_sensor_path,
                    sensor_model_path=all_args.parse_nmea_sensor_model_path,
                    time_format=all_args.time_format)
            )
        if new_args.parse:
            transforms.append(
                ParseTransform(
                    definition_path=all_args.parse_definition_path,
                    return_json=all_args.parse_to_json,
                    return_das_record=all_args.parse_to_das_record)
            )
        if new_args.aggregate_xml:
            transforms.append(XMLAggregatorTransform(new_args.aggregate_xml))

        if new_args.max_min:
            transforms.append(MaxMinTransform())

        if new_args.count:
            transforms.append(CountTransform())

        if new_args.to_json:
            transforms.append(ToJSONTransform())

        if new_args.to_json_pretty:
            transforms.append(ToJSONTransform(pretty=True))

        if new_args.from_json:
            transforms.append(FromJSONTransform())

        if new_args.from_json_to_das_record:
            transforms.append(FromJSONTransform(das_record=True))

        if new_args.to_das_record:
            transforms.append(
                ToDASRecordTransform(field_name=new_args.to_das_record))

        ##########################
        # Writers
        if new_args.write_file:
            encoding = parsed_args.encoding
            for filename in new_args.write_file.split(','):
                if filename == '-':
                    filename = None
                writers.append(FileWriter(filename=filename, encoding=encoding))

        if new_args.write_logfile:
            writers.append(LogfileWriter(filebase=new_args.write_logfile))

        if new_args.write_network:
            eol = all_args.network_eol
            encoding = parsed_args.encoding
            for addr in new_args.write_network.split(','):
                writers.append(NetworkWriter(network=addr, eol=eol, encoding=encoding))

        if new_args.write_tcp:
            eol = all_args.network_eol
            encoding = parsed_args.encoding
            for dest, port in parse_addr_list(new_args.write_tcp, '--write_tcp', parser):
                writers.append(TCPWriter(dest, port, eol=eol, encoding=encoding))

        if new_args.write_udp:
            eol = all_args.network_eol
            encoding = parsed_args.encoding
            for dest, port in parse_addr_list(new_args.write_udp, '--write_udp', parser):
                writers.append(UDPWriter(dest, port, eol=eol, encoding=encoding))

        # SerialWriter is a little more complicated than other readers
        # because it can take so many parameters. Use the kwargs trick to
        # pass them all in.
        if new_args.write_serial:
            kwargs = {}
            for pair in new_args.write_serial.split(','):
                (key, value) = pair.split('=')
                kwargs[key] = value
            writers.append(SerialWriter(**kwargs))

        if new_args.write_redis:
            for channel in new_args.write_redis.split(','):
                writers.append(RedisWriter(channel=channel))

        if new_args.write_record_screen:
            writers.append(RecordScreenWriter())

        if new_args.write_database:
            password = all_args.database_password
            # Parse out values for user@host:database. We count on
            # --database_password having been specified somewhere.
            (user, host_db) = new_args.write_database.split('@')
            (host, database) = host_db.split(':')
            writers.append(DatabaseWriter(database=database, host=host,
                                          user=user, password=password))

        if new_args.write_cached_data_server:
            data_server = new_args.write_cached_data_server
            writers.append(CachedDataWriter(data_server=data_server))

    if all_args.check_format:
        logging.warning('Argument --check_format is deprecated and no longer '
                        'serves any function.')
    ##########################
    # If we don't have any readers, read from stdin, if we don't have
    # any writers, write to stdout.
    if not readers:
        readers.append(TextFileReader())
    if not writers:
        writers.append(FileWriter())

    ##########################
    # Now that we've got our readers, transforms and writers defined,
    # create the Listener.
    return Listener(readers=readers, transforms=transforms, writers=writers,
                    stderr_writers=stderr_writers,
                    interval=all_args.interval)


################################################################################
def build_listener(argv, parser, parsed_args=None):
    """Build a Listener from a full argv (including the program name at
    argv[0]), choosing the config-file/string path or the manual command-line
    path. parsed_args, if supplied, is reused to avoid re-parsing."""
    if parsed_args is None:
        parsed_args = parser.parse_args(argv[1:])
    listener = listener_from_config_args(argv, parser, parsed_args)
    if listener is None:
        listener = listener_from_cli_args(argv, parser, parsed_args)
    return listener


################################################################################
def main(argv=None):
    """CLI entry point. argv defaults to sys.argv and includes the program
    name at argv[0]."""
    argv = list(sys.argv) if argv is None else list(argv)
    parser = build_arg_parser()

    # Set up logging before we do any other argument parsing (so that we
    # can log problems with argument parsing).
    parsed_args = parser.parse_args(argv[1:])
    setup_logging(parsed_args.verbosity)

    # Started by a process that has already gone? Then don't start (#829).
    parent_pid = parsed_args.parent_pid
    if parent_pid is not None and os.getppid() != parent_pid:
        logging.warning('Parent process %d has gone away; not starting.', parent_pid)
        return

    # Whichever way we create the listener, run it.
    listener = build_listener(argv, parser, parsed_args)
    signal.signal(signal.SIGTERM, _stop_on_sigterm)
    if parent_pid is not None:
        stop_when_parent_dies(parent_pid)
    listener.run()


def _stop_on_sigterm(signum, frame):
    """Turn SIGTERM - how LoggerRunner stops a logger - into the
    KeyboardInterrupt that Listener.run() already handles, so the logger
    stops in an orderly way and closes its readers and writers instead of
    dying with their buffered output (#786). A second SIGTERM kills the
    process outright."""
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    raise KeyboardInterrupt


def stop_when_parent_dies(parent_pid, interval=PARENT_CHECK_INTERVAL,
                          grace=PARENT_GONE_GRACE):
    """Stop this process once parent_pid is no longer its parent (#829).

    A logger started by LoggerRunner is stopped by the logger manager, which
    sends it SIGTERM. But if the logger manager dies without shutting down -
    killed with SIGKILL, or by the OOM killer - nothing stops its loggers:
    they run on as orphans, holding their serial and network ports so their
    replacements can't start, and writing data the console can't see.

    Check from a daemon thread every interval seconds, and when the parent
    has gone, send ourselves SIGTERM, which stops the logger in an orderly
    way (see _stop_on_sigterm, which must already be installed). If that
    hasn't ended the process within grace seconds, exit anyway. main()
    checks once before building the listener, so a parent that died before
    we started is caught there.

    (Linux's PR_SET_PDEATHSIG would act sooner, but fires when the *thread*
    that started the child exits, and the logger manager starts loggers from
    more than one thread. It also doesn't exist on macOS.)
    """
    def watch():
        time.sleep(interval)
        while os.getppid() == parent_pid:
            time.sleep(interval)
        logging.warning('Parent process %d has gone away; stopping.', parent_pid)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(grace)
        logging.error('Still running %d seconds after parent process %d went '
                      'away; exiting.', grace, parent_pid)
        os._exit(1)

    threading.Thread(target=watch, name='parent_watchdog', daemon=True).start()


################################################################################
if __name__ == '__main__':
    main()
