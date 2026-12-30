#!/usr/bin/env python3
"""lmcmd builds the server API that --database names, including the React
console's backend (fastapi). Each API is a stand-in, so no test opens a real
database or needs the backend's packages; readline history and atexit are
patched out, so nothing is written to the home directory."""
import runpy
import sys
import types
import unittest
from unittest import mock

from server.in_memory_server_api import InMemoryServerAPI


def run_lmcmd(*argv, modules=None):
    """Run lmcmd as a command, with the given stand-in modules."""
    with mock.patch.dict(sys.modules, modules or {}), \
            mock.patch.object(sys, 'argv', ['lmcmd', *argv]), \
            mock.patch('readline.read_history_file'), \
            mock.patch('readline.add_history'), \
            mock.patch('atexit.register'), \
            mock.patch('builtins.print'):
        runpy.run_module('server.lmcmd', run_name='__main__')


class TestDatabaseChoice(unittest.TestCase):

    def assert_builds(self, database, module_name, class_name):
        built = []

        class FakeAPI(InMemoryServerAPI):
            def __init__(self):
                super().__init__()
                built.append(self)

        module = types.ModuleType(module_name)
        setattr(module, class_name, FakeAPI)
        run_lmcmd('--database', database, 'get_modes', modules={module_name: module})
        self.assertEqual(len(built), 1)

    def test_fastapi(self):
        """The React console's backend, as for 'logger_manager --database
        fastapi'."""
        self.assert_builds('fastapi', 'server.fastapi_server_api', 'FastAPIServerAPI')

    def test_django(self):
        self.assert_builds('django', 'django_gui.django_server_api', 'DjangoServerAPI')

    def test_sqlite(self):
        self.assert_builds('sqlite', 'server.sqlite_server_api', 'SQLiteServerAPI')

    def test_unknown_database_is_refused(self):
        with mock.patch('sys.stderr'), self.assertRaises(SystemExit):
            run_lmcmd('--database', 'postgres', 'get_modes')


if __name__ == '__main__':
    unittest.main()
