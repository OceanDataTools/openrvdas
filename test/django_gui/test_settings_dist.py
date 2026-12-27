#!/usr/bin/env python3
"""django_gui/settings.py.dist, the template the installer turns into
settings.py: each install gets its own secret key, and DEBUG is off.

The template is run as plain Python (it needs nothing from Django to load),
from a copy in a temporary directory so the key file it looks for is the
test's, not this checkout's.
"""
import os
import runpy
import shutil
import tempfile
import unittest

TEMPLATE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), 'django_gui', 'settings.py.dist')

# The key committed to settings.py.dist until v2.8.0, which every install
# shared.
OLD_PUBLIC_KEY = 'z40)h+9#4w(yj22z+(e@in@y7xoz6dgs&!nuc+atqmzpb%-0-!'


class TestSettingsTemplate(unittest.TestCase):

    def load(self, key=None):
        """Run a copy of the template, with a secret_key file holding key
        (or none if key is None), and return its settings."""
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = os.path.join(tmpdir, 'settings.py')
            shutil.copy(TEMPLATE, settings)
            if key is not None:
                with open(os.path.join(tmpdir, 'secret_key'), 'w') as f:
                    f.write(key + '\n')
            return runpy.run_path(settings)

    def test_key_comes_from_the_installs_key_file(self):
        self.assertEqual(self.load('this-install-only')['SECRET_KEY'], 'this-install-only')

    def test_without_a_key_file_each_process_gets_a_random_key(self):
        first, second = self.load()['SECRET_KEY'], self.load()['SECRET_KEY']
        self.assertGreaterEqual(len(first), 50)
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, OLD_PUBLIC_KEY)

    def test_an_empty_key_file_is_not_used(self):
        self.assertGreaterEqual(len(self.load('')['SECRET_KEY']), 50)

    def test_no_key_committed_in_the_template(self):
        with open(TEMPLATE) as f:
            self.assertNotIn(OLD_PUBLIC_KEY, f.read())

    def test_debug_is_off(self):
        self.assertIs(self.load('k')['DEBUG'], False)


if __name__ == '__main__':
    unittest.main()
