#!/usr/bin/env python3
"""
Writer that sends records it receives to the LoggerManager as commands. Can
be used in conjunction with GeofenceTransform for automatically switching
modes when entering/exiting an EEZ, or with a QCFilterTransform to turn off
loggers when conditions are violated.

Multiple commands may be sent in a single record by separating them with
semicolons.

In addition to the normally-accepted LoggerManager commands, an additional
one: "sleep N" is recognized, which will pause the writer N seconds before
writing the subsequent command. This allows time, if needed, for the effects
of prior commands to settle.

Sample logger that switches modes when the ship enters or leaves an EEZ.
It's the example in the Guide's "Geofencing and Conditional Control",
which says where to put such a logger in a cruise definition.

- The reader is a CachedDataReader: the named, parsed fields only exist
  once parse_data has parsed them, and the UDP broadcast carries raw
  records.
- GeofenceTransform needs signed decimal degrees, negative for south and
  west, so the GPS feeding it should use a _Signed device type: for
  NBP1406's Seapath, NMEA_GPS_INS_Signed, which gives SeapLatitude and
  SeapLongitude.
- GeofenceTransform needs the optional packages geopandas and shapely:
  pip install -e '.[geofence]'. EEZ boundaries in GML format can be
  downloaded from https://marineregions.org/eezsearch.php.
```
readers:
  class: CachedDataReader
  kwargs:
    data_server: localhost:8766
    subscription:
      fields:
        SeapLatitude: {seconds: 0}
        SeapLongitude: {seconds: 0}

transforms:
  - class: GeofenceTransform
    module: logger.transforms.geofence_transform
    kwargs:
      latitude_field_name: SeapLatitude
      longitude_field_name: SeapLongitude
      boundary_file_name: local/my_ship/boundaries/eez.gml
      entering_boundary_message: set_active_mode eez
      leaving_boundary_message: set_active_mode underway

writers:
  - class: LoggerManagerWriter
    module: logger.writers.logger_manager_writer
    kwargs:
      database: django    # or fastapi, for the React console's backend
      allowed_prefixes:
        - 'set_active_mode '
        - 'sleep '
```
"""
import logging
import time


from logger.writers.writer import Writer  # noqa: E402
from server.server_api_command_line import ServerAPICommandLine  # noqa: E402


class LoggerManagerWriter(Writer):
    """Write received text records to the LoggerManager."""

    def __init__(self, database=None, api=None, allowed_prefixes=[], **kwargs):
        """Write received text records as commands to the LoggerManager.
        ```
        database
                String indicating which database the LoggerManager is using:
                fastapi (the React UI's backend, as for 'logger_manager
                --database fastapi'), django (the Django GUI's), sqlite or
                memory. Either this or 'api', but not both, must be specified.

        api
                An instance of server_api.ServerAPI to use to communicate with the
                LoggerManager. Either this or 'database', but not both, must be specified.

        allowed_prefixes
                Optional list of strings. If specified, only records whose prefixes match
                something in this list will be passed on as commands.

        See server/server_api_command_line.py for recognized commands.

        Multiple commands may be sent in a single record by separating them with
        semicolons.

        In addition to the normally-accepted LoggerManager commands, an additional
        one: "sleep N" is recognized, which will pause the writer N seconds before
        writing the subsequent command. This allows time, if needed, for the effects
        of prior commands to settle.
        ```
        """
        super().__init__(**kwargs)  # processes 'quiet' and type hints

        if database and api:
            raise ValueError('Must specify either "database" or "api" but not both.')

        # If database specified, create appropriate api instance
        if database:
            if database == 'fastapi':
                from server.fastapi_server_api import FastAPIServerAPI
                api = FastAPIServerAPI()
            elif database == 'django':
                from django_gui.django_server_api import DjangoServerAPI
                api = DjangoServerAPI()
            elif database == 'memory':
                from server.in_memory_server_api import InMemoryServerAPI
                api = InMemoryServerAPI()
            elif database == 'sqlite':
                from server.sqlite_server_api import SQLiteServerAPI
                api = SQLiteServerAPI()
            else:
                raise ValueError('Parameter "database" must be one of '
                                 '[fastapi, django, memory, sqlite], '
                                 f'found "{database}"')

        # If not database, we'd better have an api specified
        elif not api:
            raise ValueError('Must specify one of "database" or "api".')

        self.command_parser = ServerAPICommandLine(api=api)

        if not type(allowed_prefixes) is list:
            raise ValueError(f'Parameter "allowed_prefixes" must be a list of strings, '
                             f'found "{allowed_prefixes}"')
        self.allowed_prefixes = allowed_prefixes

    ############################
    def write(self, record: str):
        """ Write out record, appending a newline at end."""

        # See if it's something we can process, and if not, try digesting
        if not self.can_process_record(record):  # inherited from BaseModule()
            self.digest_record(record)  # inherited from BaseModule()
            return

        # If there are semicolons, split into list and process sequentially
        if record.find(';') > -1:
            for single_record in record.split(';'):
                self.write(single_record)
            return

        # Can we find our command in any of the allowed prefixes?
        approved = True in [record.find(prefix) == 0 for prefix in self.allowed_prefixes]
        if self.allowed_prefixes and not approved:
            if not self.quiet:
                logging.error(f'Command does not match any allowed prefixes: "{record}"')

        # If it's our special "sleep" command
        elif record.find('sleep') == 0:
            try:
                cmd, interval_str = record.split(' ')
                interval = float(interval_str)
            except ValueError:
                if not self.quiet:
                    logging.error(f'Could not parse command into "sleep [seconds]": {record}')
                return
            if not self.quiet:
                logging.info(f'Sleeping {interval} seconds')
            time.sleep(interval)

        else:
            if not self.quiet:
                logging.info(f'Writing command: {record}')
            self.command_parser.process_command(record)
