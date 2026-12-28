#!/usr/bin/env python3
"""Tests for logger/listener/listen.py: the config-dict construction path
(ListenerFromLoggerConfig) and the command-line assembly helpers."""

import contextlib
import copy
import importlib
import io
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
import warnings
from unittest import mock

from logger.listener.listen import (
    ListenerFromLoggerConfig, build_arg_parser, parse_addr_list, build_listener,
    component_from_config, connection_test_allowed)
from logger.readers.reader import Reader
from logger.utils.stderr_logging import StdErrLoggingHandler


################################################################################
class TestListenFromConfig(unittest.TestCase):
    ############################
    def setUp(self):
        warnings.simplefilter('ignore', ResourceWarning)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.src = self.tmpdir.name + '/src.txt'
        with open(self.src, 'w') as f:
            f.write('line1\nline2\n')
        self.dest = self.tmpdir.name + '/dest.txt'

        # The stderr_writers path adds handlers to the root logger; snapshot
        # so we can restore and not leak into other tests.
        self._saved_handlers = list(logging.getLogger().handlers)

    ############################
    def tearDown(self):
        root = logging.getLogger()
        for h in list(root.handlers):
            if h not in self._saved_handlers:
                root.removeHandler(h)

    ############################
    def _config(self, **extra):
        cfg = {
            'readers': {'class': 'TextFileReader',
                        'kwargs': {'file_spec': self.src}},
            'writers': {'class': 'TextFileWriter',
                        'kwargs': {'filename': self.dest}},
        }
        cfg.update(extra)
        return cfg

    ############################
    def test_builds_from_dict(self):
        listener = ListenerFromLoggerConfig(self._config(name='demo'))
        self.assertEqual(listener.name, 'demo')

    ############################
    def test_deprecated_key_tolerated(self):
        # The deprecated 'check_format' must be dropped with a warning
        # rather than crashing the constructor.
        cfg = self._config(check_format=False, name='demo')
        with self.assertLogs(level=logging.WARNING) as logs:
            listener = ListenerFromLoggerConfig(cfg)
        self.assertEqual(listener.name, 'demo')
        self.assertIn('check_format', ' '.join(logs.output))

    ############################
    def test_unknown_key_is_an_error(self):
        # Any other unknown top-level key, e.g. a typo like 'writer' or
        # 'transfroms', must fail at startup rather than be dropped, leaving
        # a logger that runs and silently skips a stage (#788).
        for key in ('writer', 'transfroms', 'bogus_key'):
            with self.subTest(key=key):
                cfg = self._config(name='demo')
                cfg[key] = {'class': 'TextFileWriter'}
                with self.assertRaisesRegex(
                        ValueError, 'Config for demo: unknown key "%s"; valid keys '
                        'are host_id, interval, name, readers, ' % key):
                    ListenerFromLoggerConfig(cfg)

    ############################
    def test_unknown_key_refused_before_building(self):
        # Nothing is built (no ports opened, no files created) for a config
        # that is going to be refused.
        cfg = self._config(name='demo', writer={'class': 'TextFileWriter'})
        with mock.patch.object(ListenerFromLoggerConfig,
                               '_class_kwargs_from_config') as build:
            with self.assertRaises(ValueError):
                ListenerFromLoggerConfig(cfg)
        build.assert_not_called()

    ############################
    def test_config_dict_not_mutated(self):
        # Building a listener must not mutate the caller's config dict, and
        # the same dict must be reusable to build a second listener with its
        # stderr_writers intact (regression for the old del-on-input bug).
        cfg = self._config(
            stderr_writers={'class': 'TextFileWriter',
                            'kwargs': {'filename': self.tmpdir.name + '/err.txt'}})
        before = copy.deepcopy(cfg)

        ListenerFromLoggerConfig(cfg)
        self.assertEqual(cfg, before)
        self.assertIn('stderr_writers', cfg)

        # Second build from the same dict still sees stderr_writers.
        ListenerFromLoggerConfig(cfg)
        self.assertEqual(cfg, before)

    ############################
    def test_stderr_handler_added_once_per_build(self):
        # The stderr handler is installed exactly once per construction (at
        # the top level), not once per nested kwarg dict.
        root = logging.getLogger()

        def stderr_handler_count():
            return sum(isinstance(h, StdErrLoggingHandler) for h in root.handlers)

        cfg = self._config(
            stderr_writers={'class': 'TextFileWriter',
                            'kwargs': {'filename': self.tmpdir.name + '/err.txt'}})
        before = stderr_handler_count()
        ListenerFromLoggerConfig(cfg)
        self.assertEqual(stderr_handler_count() - before, 1)


################################################################################
class TestCLIHelpers(unittest.TestCase):
    ############################
    def setUp(self):
        warnings.simplefilter('ignore', ResourceWarning)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.src = self.tmpdir.name + '/src.txt'
        with open(self.src, 'w') as f:
            f.write('line1\nline2\n')
        self.dest = self.tmpdir.name + '/dest.txt'

    ############################
    def test_parse_addr_list(self):
        parser = build_arg_parser()
        self.assertEqual(parse_addr_list('6221', '--udp', parser),
                         [('', 6221)])
        self.assertEqual(
            parse_addr_list('1.2.3.4:6221,:6222', '--udp', parser),
            [('1.2.3.4', 6221), ('', 6222)])

    ############################
    def test_udp_reuseport(self):
        """--udp_reuseport sets reuseport on every --udp reader, wherever it
        appears on the command line (#702)."""
        for argv, expected in (
                (['--udp', '16224'], [False]),
                (['--udp', '16224', '--udp_reuseport'], [True]),
                (['--udp_reuseport', '--udp', '16224,:16225'], [True, True])):
            with self.subTest(argv=argv):
                listener = build_listener(['listen.py'] + argv + ['--write_file', '-'],
                                          build_arg_parser())
                self.assertEqual([r.reuseport for r in listener.reader.readers], expected)

    ############################
    def test_udp_reuseport_warns_once(self):
        """Using --udp_reuseport warns about unicast, once, however many
        --udp readers there are."""
        argv = ['listen.py', '--udp_reuseport', '--udp', '16227', '--udp', '16228',
                '--write_file', '-']
        with self.assertLogs(level=logging.WARNING) as logs:
            build_listener(argv, build_arg_parser())
        self.assertEqual(len([m for m in logs.output if 'unicast' in m]), 1)
        with self.assertNoLogs(level=logging.WARNING):
            build_listener(['listen.py', '--udp', '16229', '--write_file', '-'],
                           build_arg_parser())

    ############################
    def test_udp_reuseport_shares_a_port(self):
        """With reuseport set on both, a second reader can bind a port the
        first holds; without it on both, it can't."""
        from logger.readers.udp_reader import UDPReader
        port = 16226
        first = UDPReader(port=port, reuseport=True)._open_socket()
        self.addCleanup(first.close)
        second = UDPReader(port=port, reuseport=True)._open_socket()
        second.close()
        with self.assertRaises(OSError):
            UDPReader(port=port)._open_socket().close()

    ############################
    def test_build_listener_cli_path(self):
        parser = build_arg_parser()
        argv = ['listen.py', '--file', self.src, '--write_file', self.dest]
        listener = build_listener(argv, parser)
        listener.run()
        with open(self.dest) as f:
            out = [line.rstrip() for line in f.readlines()]
        self.assertEqual(out, ['line1', 'line2'])

    ############################
    def test_build_listener_cli_with_transform(self):
        parser = build_arg_parser()
        argv = ['listen.py', '--file', self.src,
                '--transform_prefix', 'pre', '--write_file', self.dest]
        listener = build_listener(argv, parser)
        listener.run()
        with open(self.dest) as f:
            out = [line.rstrip() for line in f.readlines()]
        self.assertEqual(out, ['pre line1', 'pre line2'])


################################################################################
class TestImportModule(unittest.TestCase):
    """Configs may name modules that live in the OpenRVDAS tree but aren't
    installed as packages (contrib/, local/). Verify _import_module() finds
    them even when the OpenRVDAS root isn't on sys.path, which is the case
    when listen.py is run as a script or via its console entry point.
    """
    # 'contrib' is a namespace package with no third-party dependencies of
    # its own, which makes it a safe target to import in a test.
    UNINSTALLED_PACKAGE = 'contrib'

    ############################
    def setUp(self):
        self.orig_sys_path = list(sys.path)
        self.orig_modules = dict(sys.modules)
        self.openrvdas_root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.realpath(__file__)))))
        # Simulate script invocation: OpenRVDAS root not on sys.path, and the
        # package not already imported by some earlier test.
        sys.path[:] = [p for p in sys.path
                       if os.path.realpath(p or os.getcwd()) != self.openrvdas_root]
        sys.modules.pop(self.UNINSTALLED_PACKAGE, None)

    ############################
    def tearDown(self):
        sys.path[:] = self.orig_sys_path
        sys.modules.clear()
        sys.modules.update(self.orig_modules)

    ############################
    def test_plain_import_fails_without_root(self):
        """Guard the premise: without the root on sys.path, a plain import
        of an uninstalled package really does fail. If this ever starts
        passing, the test below is no longer proving anything."""
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module(self.UNINSTALLED_PACKAGE)

    ############################
    def test_import_module_adds_root_and_succeeds(self):
        module = ListenerFromLoggerConfig._import_module(self.UNINSTALLED_PACKAGE)
        self.assertIsNotNone(module)
        self.assertIn(self.openrvdas_root, sys.path)

    ############################
    def test_genuinely_missing_module_still_raises(self):
        """A typo'd or absent module must still fail, not be papered over."""
        with self.assertRaises(ModuleNotFoundError):
            ListenerFromLoggerConfig._import_module('no_such_module_xyzzy')

    ############################
    def test_missing_sub_dependency_is_not_masked(self):
        """If the module itself is found but one of *its* imports fails - e.g.
        a contrib driver whose hardware library isn't installed - the error
        must propagate immediately, with no pointless second attempt."""
        err = ModuleNotFoundError("No module named 'somedep'", name='somedep')
        with mock.patch('importlib.import_module', side_effect=err) as mock_import:
            with self.assertRaises(ModuleNotFoundError) as ctx:
                ListenerFromLoggerConfig._import_module('contrib.some.driver')
        self.assertEqual(ctx.exception.name, 'somedep')
        self.assertEqual(mock_import.call_count, 1)  # no retry


################################################################################
class TestSigterm(unittest.TestCase):
    """SIGTERM, which is how LoggerRunner stops a logger, stops it in an
    orderly way: what its writers hold is written, not lost (#786)."""

    def stop_with_sigterm(self, config_yaml, output):
        """Run listen.py on config_yaml, feed it one line on stdin while
        keeping stdin open, SIGTERM it, and return (exit code, output)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config_file = os.path.join(tmpdir, 'config.yaml')
            out = os.path.join(tmpdir, output)
            with open(config_file, 'w') as f:
                f.write(config_yaml.replace('<<out>>', out))
            process = subprocess.Popen(
                [sys.executable, '-m', 'logger.listener.listen',
                 '--config_file', config_file],
                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=os.path.dirname(os.path.dirname(os.path.dirname(
                    os.path.dirname(os.path.abspath(__file__))))))
            process.stdin.write(b'line one\n')
            process.stdin.flush()
            time.sleep(1.5)  # read and written, but held in a buffer
            process.send_signal(signal.SIGTERM)
            process.wait(timeout=10)
            process.stdin.close()
            if not os.path.exists(out):
                return process.returncode, ''
            with open(out) as f:
                return process.returncode, f.read()

    def test_buffered_writer(self):
        self.assertEqual(self.stop_with_sigterm("""
readers: {class: TextFileReader}
writers: {class: TextFileWriter, kwargs: {filename: <<out>>, flush: false}}
""", 'out.txt'), (0, 'line one\n'))

    def test_buffered_mirror_to_writer(self):
        self.assertEqual(self.stop_with_sigterm("""
readers:
  class: TextFileReader
  mirror_to: {class: TextFileWriter, kwargs: {filename: <<out>>, flush: false}}
writers: {class: TextFileWriter, kwargs: {filename: /dev/null}}
""", 'mirror.txt'), (0, 'line one\n'))


################################################################################
class TestParentPid(unittest.TestCase):
    """With --parent_pid, as LoggerRunner starts it, a logger stops in an
    orderly way once that process is no longer its parent, rather than
    running on as an orphan (#829)."""

    ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))
    CONFIG = """
readers: {class: TextFileReader}
writers: {class: TextFileWriter, kwargs: {filename: <<out>>, flush: false}}
"""

    def setUp(self):
        warnings.simplefilter('ignore', ResourceWarning)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.out = os.path.join(self.tmpdir.name, 'out.txt')
        self.config_file = os.path.join(self.tmpdir.name, 'config.yaml')
        with open(self.config_file, 'w') as f:
            f.write(self.CONFIG.replace('<<out>>', self.out))

    def wait_for_exit(self, pid, timeout=10):
        """Wait for a process that isn't our child to exit; fail if it doesn't."""
        end_time = time.time() + timeout
        while time.time() < end_time:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
        self.fail(f'process {pid} still running {timeout} seconds after its parent died')

    def test_stops_when_parent_is_killed(self):
        """The case in #829: the logger manager is killed with SIGKILL."""
        # A stand-in for the logger manager: it starts the logger, as
        # LoggerRunner does, prints its pid, and waits to be killed. The
        # logger inherits its stdin, our pipe, which stays open when the
        # parent dies, so the logger can't simply stop at end of input.
        err = os.path.join(self.tmpdir.name, 'stderr.txt')
        parent = subprocess.Popen(
            [sys.executable, '-c', f"""
import os, subprocess, sys, time
logger = subprocess.Popen(
    [sys.executable, '-m', 'logger.listener.listen', '--config_file',
     {self.config_file!r}, '--parent_pid', str(os.getpid())],
    stderr=open({err!r}, 'w'), cwd={self.ROOT!r})
print(logger.pid, flush=True)
time.sleep(600)
"""], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(parent.stdin.close)
        self.addCleanup(parent.stdout.close)
        logger_pid = int(parent.stdout.readline())
        parent.stdin.write(b'line one\n')
        parent.stdin.flush()
        time.sleep(1.5)  # read and written, but held in the writer's buffer

        parent.kill()
        parent.wait()
        self.wait_for_exit(logger_pid)

        # It stopped in an orderly way: its writer was closed, so the
        # buffered line reached the file.
        with open(self.out) as f:
            self.assertEqual(f.read(), 'line one\n')
        with open(err) as f:
            self.assertIn(f'Parent process {parent.pid} has gone away', f.read())

    def test_doesnt_start_if_parent_already_gone(self):
        """A parent that died before the logger started - here, the pid it's
        given isn't its parent's - means it exits without starting."""
        process = subprocess.Popen(
            [sys.executable, '-m', 'logger.listener.listen',
             '--config_file', self.config_file, '--parent_pid', '1'],
            stdin=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.ROOT)
        self.addCleanup(process.stdin.close)
        self.addCleanup(process.stderr.close)
        try:
            self.assertEqual(process.wait(timeout=10), 0)
        except subprocess.TimeoutExpired:
            process.kill()
            self.fail('logger kept running though its parent pid was wrong')
        self.assertIn(b'Parent process 1 has gone away; not starting',
                      process.stderr.read())

    def test_without_parent_pid_nothing_is_watched(self):
        """listen run by hand is unaffected: no watchdog thread."""
        with mock.patch('logger.listener.listen.stop_when_parent_dies') as watch, \
                mock.patch('logger.listener.listen.Listener.run'):
            from logger.listener import listen
            listen.main(['listen.py', '--config_file', self.config_file])
            watch.assert_not_called()
            listen.main(['listen.py', '--config_file', self.config_file,
                         '--parent_pid', str(os.getppid())])
            watch.assert_called_once_with(os.getppid())


################################################################################
def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(('', 0))
        return s.getsockname()[1]


class TestComponentFromConfig(unittest.TestCase):
    """component_from_config(), the builder the Listener and the web UI's
    Test Connection page share (#767)."""

    def setUp(self):
        warnings.simplefilter('ignore', ResourceWarning)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.src = os.path.join(self.tmpdir.name, 'src.txt')
        with open(self.src, 'w') as f:
            f.write('one\n')

    def test_builds_a_component_and_a_list(self):
        spec = {'class': 'TextFileReader', 'kwargs': {'file_spec': self.src}}
        self.assertEqual(type(component_from_config(spec)).__name__, 'TextFileReader')
        self.assertEqual([type(c).__name__ for c in component_from_config([spec, spec])],
                         ['TextFileReader', 'TextFileReader'])

    def test_builds_nested_components(self):
        reader = component_from_config({
            'class': 'ComposedReader',
            'kwargs': {'readers': [{'class': 'TextFileReader',
                                    'kwargs': {'file_spec': self.src}}],
                       'transforms': [{'class': 'PrefixTransform',
                                       'kwargs': {'prefix': 'p'}}]}})
        self.assertEqual(reader.read(), 'p one')

    def test_module_qualified(self):
        reader = component_from_config({'class': 'TextFileReader',
                                        'module': 'logger.readers.text_file_reader',
                                        'kwargs': {'file_spec': self.src}})
        self.assertEqual(reader.read(), 'one')

    def test_no_restriction_without_allowed(self):
        """As the Listener builds: anything, writers included."""
        writer = component_from_config({'class': 'TextFileWriter', 'kwargs': {
            'filename': os.path.join(self.tmpdir.name, 'out.txt')}})
        self.assertEqual(type(writer).__name__, 'TextFileWriter')


class TestConnectionTestAllowed(unittest.TestCase):
    """What the web UI's Test Connection page may build from a request
    (#767): readers whose own class declares TEST_CONNECTION_OK, modules
    only from the OpenRVDAS tree, and no transforms, writers or mirror_to."""

    def build(self, spec):
        return component_from_config(spec, allowed=connection_test_allowed)

    def udp(self, **extra):
        return {'class': 'UDPReader', 'kwargs': {'port': _free_port()}, **extra}

    def refused(self, spec, message):
        """Assert spec is refused with message, and that no reader at all is
        constructed in the process."""
        with mock.patch.object(Reader, '__init__',
                               side_effect=AssertionError('a reader was built')):
            with self.assertRaisesRegex(ValueError, message):
                self.build(spec)

    def test_device_readers_allowed(self):
        for spec in (self.udp(),
                     {'class': 'UDPReader', 'module': 'logger.readers.udp_reader',
                      'kwargs': {'port': _free_port()}},
                     {'class': 'ComposedReader', 'kwargs': {'readers': [self.udp()]}},
                     {'class': 'TimeoutReader', 'kwargs': {'reader': self.udp(),
                                                           'timeout': 5}}):
            with self.subTest(spec=spec['class']):
                self.assertIsInstance(self.build(spec), Reader)

    def test_readers_that_reach_files_or_send_commands_refused(self):
        """Being a Reader isn't enough: TextFileReader and LogfileReader can
        return any file the server can read; PolledSerialReader sends
        commands, and doesn't get SerialReader's flag by inheritance."""
        for name, module in (('TextFileReader', None), ('LogfileReader', None),
                             ('DatabaseReader', None), ('PolledSerialReader', None),
                             ('SealogReader', None),
                             ('HTTPReader', 'logger.readers.http_reader')):
            with self.subTest(reader=name):
                spec = {'class': name, 'kwargs': {}}
                if module:
                    spec['module'] = module
                self.refused(spec, f"{name} doesn't allow connection tests")

    def test_only_readers(self):
        for name in ('TextFileWriter', 'PrefixTransform'):
            with self.subTest(component=name):
                self.refused({'class': name}, f'"{name}" isn\'t a reader')

    def test_no_transforms_writers_or_mirror_to_at_any_depth(self):
        writer = {'class': 'TextFileWriter'}
        for label, spec in (
                ('transforms', {'class': 'ComposedReader', 'kwargs': {
                    'readers': [self.udp()], 'transforms': [{'class': 'PrefixTransform'}]}}),
                ('mirror_to beside class', self.udp(mirror_to=writer)),
                ('mirror_to in kwargs', {'class': 'UDPReader', 'kwargs': {
                    'port': _free_port(), 'mirror_to': writer}}),
                ('mirror_to two readers deep', {'class': 'TimeoutReader', 'kwargs': {
                    'timeout': 5, 'reader': {'class': 'ComposedReader', 'kwargs': {
                        'readers': [self.udp(mirror_to=writer)]}}}})):
            with self.subTest(case=label):
                self.refused(spec, "isn't allowed in a connection test")

    def test_nothing_built_before_a_refusal(self):
        """The whole spec is checked first: an allowed sibling isn't built
        (and its port opened) when another component is refused."""
        self.refused({'class': 'ComposedReader', 'kwargs': {'readers': [
            self.udp(), {'class': 'TextFileReader'}]}},
            "TextFileReader doesn't allow connection tests")

    def test_modules_outside_the_tree_never_imported(self):
        """Importing a module runs it, so the module is checked first.
        'loggerx' must not pass as 'logger'."""
        for module in ('subprocess', 'os', 'loggerx.readers', 'test.logger'):
            with self.subTest(module=module):
                with mock.patch('logger.listener.listen._import_module') as imp:
                    self.refused({'class': 'Popen', 'module': module},
                                 f'Module "{module}" isn\'t allowed')
                imp.assert_not_called()

    def test_a_ships_own_reader_opts_in_by_declaring_the_flag(self):
        """A local/ or contrib/ reader can be tested once its own class
        declares the flag; a subclass of it can't until it does too."""
        class ShipReader(Reader):
            TEST_CONNECTION_OK = True

            def read(self):
                return 'x'

        class ShipCommandReader(ShipReader):
            pass

        fake = types.ModuleType('contrib.zz_test_767')
        fake.ShipReader, fake.ShipCommandReader = ShipReader, ShipCommandReader
        with mock.patch.dict(sys.modules, {'contrib.zz_test_767': fake}):
            self.assertIsInstance(
                self.build({'class': 'ShipReader', 'module': 'contrib.zz_test_767'}),
                ShipReader)
            self.refused({'class': 'ShipCommandReader', 'module': 'contrib.zz_test_767'},
                         "ShipCommandReader doesn't allow connection tests")


################################################################################
class TestRetiredNetworkComponents(unittest.TestCase):
    """NetworkReader and NetworkWriter, and listen's --network and
    --write_network, were replaced long ago. They refuse to run, saying what
    to use instead, rather than running and doing nothing (or, for
    NetworkWriter, failing with a NameError) (#852)."""

    def test_classes_refuse_to_be_built(self):
        for name, replacement in (('NetworkReader', 'TCPReader and UDPReader'),
                                  ('NetworkWriter', 'TCPWriter and UDPWriter')):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, f'{name} was replaced by {replacement}'):
                    component_from_config({'class': name, 'kwargs': {'network': ':6221'}})

    def test_listen_options_are_errors(self):
        for argv, message in ((['--network', ':6221'], '--network was replaced by --udp and --tcp'),
                              (['--logfile', '/dev/null', '--write_network', ':6221'],
                               '--write_network was replaced by --write_udp and --write_tcp')):
            with self.subTest(option=argv[-2]):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                    build_listener(['listen.py'] + argv, build_arg_parser())
                self.assertIn(message, stderr.getvalue())


################################################################################
if __name__ == '__main__':
    unittest.main(warnings='ignore')
