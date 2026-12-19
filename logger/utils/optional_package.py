#!/usr/bin/env python3
"""Messages for readers, transforms and writers that need a package
OpenRVDAS doesn't install by default (#803).

Such a class imports its package in a try/except at the top of its module,
and records the result as a class attribute:
```
    try:
        import paho.mqtt.client as mqtt
        PAHO_ENABLED = True
    except ModuleNotFoundError:
        PAHO_ENABLED = False

    class MQTTReader(Reader):
        # Why this class can't be used here, or None if it can (#803)
        MISSING_PACKAGE = None if PAHO_ENABLED else missing_package_message(
            'MQTTReader', 'paho-mqtt', 'mqtt')

        def __init__(self, ...):
            if self.MISSING_PACKAGE:
                raise ModuleNotFoundError(self.MISSING_PACKAGE)
```
validate_config reads MISSING_PACKAGE to warn about a config that uses the
class before a logger ever starts.
"""


def install_command(package, extra=None):
    """The command that installs package: through the named extra of
    OpenRVDAS's pyproject.toml, which installs a version known to work, or,
    for a contrib module, which has no extra, with plain pip."""
    if extra:
        # -e: the installer installs OpenRVDAS in editable mode, and
        # installing '.[extra]' without it would replace that with a copy
        return f"pip install -e '.[{extra}]'"
    return f'pip install {package}'


def missing_package_message(class_name, package, extra=None):
    """Say that class_name needs package (or a list of packages), which
    isn't installed, and how to install it."""
    packages = list(package) if isinstance(package, (list, tuple)) else [package]
    if len(packages) > 1:
        what = f"the optional packages {' and '.join(packages)}, which are not installed"
    else:
        what = f'the optional package {packages[0]}, which is not installed'
    where = ('From the OpenRVDAS directory, with its virtual environment '
             'active' if extra else 'With the OpenRVDAS virtual environment active')
    command = install_command(' '.join(packages), extra)
    return f'{class_name} needs {what}. {where}, run: {command}'
