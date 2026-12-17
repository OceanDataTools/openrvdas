#! /usr/bin/env python3
"""Manage the loggers defined by an OpenRVDAS cruise definition.

LoggerManager is the central process-control component of OpenRVDAS. It
reads desired logger configurations from a ServerAPI-based data store
(in-memory, SQLite or Django), runs each logger configuration in its own
process via a LoggerRunner, restarts loggers that die unexpectedly, and
reports logger status to a CachedDataServer.

May be invoked from the command line as, e.g.
```
    server/logger_manager.py \
        --config test/NBP1406/NBP1406_cruise.yaml \
        --mode monitor \
        --start_data_server
```
which will load the specified cruise definition, set it to the specified
mode and start a command line console for issuing commands. Type "help"
at the console for a list of commands.

In production it is typically run via supervisord with a persistent
database backing it:
```
    server/logger_manager.py --database django --no-console \
        --data_server_websocket :8766
```
"""
import datetime
import fcntl
import getpass  # to get username
import hashlib
import logging
import multiprocessing
import os
import signal
import socket  # to get hostname
import sys
import threading
import time

# Imports for running CachedDataServer
from server.cached_data_server import CachedDataServer  # noqa: E402

from server.logger_runner import (LoggerRunner, STATUS_INTERVAL,
                                  STDERR_MAX_BYTES,
                                  STDERR_BACKUP_COUNT)  # noqa: E402
from server.server_api import ServerAPI  # noqa: E402
from server.state_journal import StateJournal, config_hash  # noqa: E402
from logger.transforms.to_das_record_transform import ToDASRecordTransform  # noqa: E402
from logger.utils.stderr_logging import DEFAULT_LOGGING_FORMAT  # noqa: E402
from logger.utils.stderr_logging import StdErrLoggingHandler  # noqa: E402
from logger.utils.read_config import read_config, expand_cruise_definition  # noqa: E402

# For sending stderr to CachedDataServer
from logger.utils.das_record import DASRecord  # noqa: E402
from logger.writers.cached_data_writer import CachedDataWriter  # noqa: E402
from logger.writers.composed_writer import ComposedWriter  # noqa: E402

try:
    from server.sqlite_server_api import SQLiteServerAPI  # noqa: E402
    SQLITE_API_DEFINED = True
except ImportError:
    SQLITE_API_DEFINED = False

DEFAULT_MAX_TRIES = 3
DEFAULT_MIN_UPTIME = 10

SOURCE_NAME = 'LoggerManager'
USER = getpass.getuser()
HOSTNAME = socket.gethostname()

DEFAULT_DATA_SERVER_WEBSOCKET = 'localhost:8766'
DEFAULT_STATE_JOURNAL = '/var/log/openrvdas/logger_manager_journal'

# Held while a logger manager runs, so that a second can't start on the same
# host (#686).
DEFAULT_LOCK_FILE = '/var/tmp/openrvdas/logger_manager.lock'

# How long to reuse a computed code version: long enough that a mode change
# starting many loggers computes it once, short enough that an edit made just
# before a logger (re)starts is seen.
CODE_VERSION_CACHE_SECONDS = 2

############################


def kill_handler(signum, frame):
    """Translate an external signal (such as we'd get from os.kill) into a
    KeyboardInterrupt, which will signal the start() loop to exit nicely."""
    raise KeyboardInterrupt('Received external kill signal')

################################################################################
################################################################################


class LoggerState:
    """Per-logger runtime state: the config a logger is supposed to be
    running, the LoggerRunner executing it, and the bookkeeping we need
    to decide when to restart it or give up on it as failed.
    """

    def __init__(self, config, runner):
        self.config = config
        self.runner = runner
        self.last_started = time.time()
        self.restart_count = 0

        # For the state journal: how many times the logger has crashed in
        # the current run of crashes, and when that run began. Kept apart
        # from restart_count, which the restart policy resets as it sees fit.
        self.crash_count = 0
        self.crash_episode_start = None

        # The version of the code it was last started with, from
        # config_snapshot.code_version(); None if not being journaled.
        self.code = None

        # The data_status get_status() last gave the logger, which a
        # STALE/NO_DATA logger keeps until its data has resumed (see
        # LoggerManager._data_activity()), and the record count when the
        # logger first read data again.
        self.data_status = None
        self.recovery_records = None

        # The data_status last reported, so a change to or from
        # STALE/NO_DATA is logged and journaled once.
        self.reported_data_status = None

################################################################################
################################################################################


class LoggerManager:
    ############################
    def __init__(self,
                 api, data_server_websocket=None,
                 stderr_file_pattern='/var/log/openrvdas/loggers/{logger}.stderr',
                 stderr_max_bytes=STDERR_MAX_BYTES,
                 stderr_backup_count=STDERR_BACKUP_COUNT,
                 max_tries=DEFAULT_MAX_TRIES, min_uptime=DEFAULT_MIN_UPTIME,
                 interval=0.5, logger_log_level=logging.WARNING,
                 state_journal=None, snapshot_dir=None, deadman_seconds=None):
        """Read desired logger configs from the data store and try to keep
        the loggers specified in those configs running.
        ```
        api - ServerAPI (or subclass) instance by which LoggerManager will get
              its data store updates

        data_server_websocket - cached data server host:port to which we are
              going to send our status updates.

        stderr_file_pattern - Pattern into which logger name will be
              interpolated to create the file path/name to which the
              logger's stderr will be written. E.g.
              '/var/log/openrvdas/loggers/{logger}.stderr' If
              data_server_websocket is defined, will also write logger
              stderr to it.

        stderr_max_bytes - Size at which each logger's stderr file is
              rotated.

        stderr_backup_count - How many rotated stderr files to keep per
              logger.

        max_tries - number of times to try restarting a dead logger config
              before giving up on it as failed. If zero, never stop retrying.

        min_uptime - how many seconds a logger must run to count as having
              been successfully started and reset its restart count.

        interval - number of seconds to sleep between checking/updating
              loggers

        logger_log_level - at what logging level our component loggers
              should operate.

        state_journal - path prefix of daily files in which to record each
              change of state - definition loaded, mode changed, logger
              started, stopped, reconfigured, crashed or recovered - as a
              line of JSON. See server/state_journal.py. If None, changes
              aren't recorded.

        snapshot_dir - if set, the directory in which to save a snapshot of
              the cruise definition and everything it depends on (see
              server/config_snapshot.py) each time a definition is loaded,
              and each time a file it depends on changes. Snapshots are
              taken in the background. If None, none are taken.

        deadman_seconds - how many seconds a running logger may go without
              reading any data before get_status() reports it as STALE (or
              NO_DATA, if it hasn't read anything since it started). A
              logger's own 'deadman_seconds' in the cruise definition
              overrides this. If None (the default), only loggers that set
              their own are checked.
        ```
        """
        # Set signal to catch SIGTERM and convert it into a
        # KeyboardInterrupt so we can shut things down gracefully.
        try:
            signal.signal(signal.SIGTERM, kill_handler)
        except ValueError:
            logging.warning('LoggerManager not running in main thread; '
                            'shutting down with Ctl-C may not work.')

        # api class must be subclass of ServerAPI
        if not issubclass(type(api), ServerAPI):
            raise ValueError('Passed api "%s" must be subclass of ServerAPI' % api)
        self.api = api

        # Data server to which we're going to send status updates and to
        # which our loggers should send their stderr.
        self.data_server_websocket = data_server_websocket
        if data_server_websocket:
            self.data_server_writer = CachedDataWriter(data_server_websocket)

            # Also send our own stderr to the data server so the console
            # can display it.
            cds_writer = ComposedWriter(
                transforms=ToDASRecordTransform(data_id='stderr',
                                                field_name='stderr:logger_manager'),
                writers=self.data_server_writer)
            logging.getLogger().addHandler(StdErrLoggingHandler(cds_writer))
        else:
            self.data_server_writer = None

        self.stderr_file_pattern = stderr_file_pattern
        self.stderr_max_bytes = stderr_max_bytes
        self.stderr_backup_count = stderr_backup_count
        self.max_tries = max_tries
        self.min_uptime = min_uptime
        self.interval = interval
        self.deadman_seconds = deadman_seconds
        self.logger_log_level = logger_log_level
        self.journal = StateJournal(state_journal)
        self.code_version_cache = (0, None)  # (time computed, version)
        self.journaled_mode = None  # the last mode recorded in the journal
        self.journaled_mode_lock = threading.Lock()
        self.journaled_definition = None  # (cruise id, load time) last recorded

        # The files the loaded definition was built from, {path: (mtime,
        # sha256)}, watched so that a change to any of them is noticed.
        self.definition_files = {}
        self.definition_filename = None   # the file they were loaded from
        self.snapshot_dir = snapshot_dir

        # Recorded here rather than in start(), because the API's callbacks
        # can load a definition and start loggers before start() is called.
        try:
            from logger.utils.read_version import get_version
            version = get_version()
        except Exception as e:  # noqa: BLE001 - must not stop the manager
            version = f'unknown ({e})'
        self.journal.record('manager_start', host=HOSTNAME, user=USER,
                            pid=os.getpid(), openrvdas_version=version,
                            code=self._code_version())

        # How our various loops and threads will know it's time to quit
        self.quit_flag = False

        # Where we store the latest cruise definition and status reports.
        self.cruise = None
        self.cruise_filename = None
        self.cruise_loaded_time = 0

        self.loggers = {}

        self.logger_status = None
        self.status_time = 0

        # Map from logger name to LoggerState, holding the config each
        # logger should be running, the LoggerRunner running it and its
        # restart bookkeeping. Guarded by config_lock.
        self.logger_states = {}
        self.config_lock = threading.Lock()

        self.active_mode = None  # which mode is active now?
        self.active_configs = None  # which configs are active now?

        # The threads we'll run in start()
        self.run_loggers_thread = None
        self.send_cruise_definition_thread = None

    ############################
    def start(self):
        """Start the threads that make up the LoggerManager operation:

        1. Loop to update configs from the API, check that the loggers
           are running what they should be (restarting any that have died
           unexpectedly), and send status reports to the cached data server.
        2. Loop to check whether the cruise definition has changed and, if
           so, send the updated definition to the cached data server.

        Start threads as daemons so that they'll automatically terminate
        if the main thread does.
        """
        logging.info('Starting LoggerManager')

        self.run_loggers_thread = threading.Thread(
            name='run_loggers_loop',
            target=self._run_loggers_loop, daemon=True)
        self.run_loggers_thread.start()

        self.send_cruise_definition_thread = threading.Thread(
            name='send_cruise_definition_loop',
            target=self._send_cruise_definition_loop, daemon=True)
        self.send_cruise_definition_thread.start()

    ############################
    def quit(self):
        """Exit the loops and shut down all loggers."""
        self.quit_flag = True
        with self.config_lock:
            for logger in list(self.logger_states):
                self._journal_logger_stopped(logger, reason='manager stopping')
                self._delete_logger(logger)
        self.journal.record('manager_stop', host=HOSTNAME, pid=os.getpid())

        # Give our data server writer a chance to deliver anything still
        # queued (e.g. the loggers' final stderr lines) before we exit.
        if self.data_server_writer:
            self.data_server_writer.close()

    ############################
    def update_configs(self):
        """Fetch the latest desired configs from the API and start/stop
        loggers as necessary to match them.

        Called periodically from _run_loggers_loop(), and also registered
        as a callback so the API can invoke it when it knows the active
        configs have changed. Search for the line:

          api.on_update(callback=logger_manager.update_configs)

        in this file to see where.
        """
        # Get new configs in dict {logger: config_spec}
        logger_configs = self.api.get_logger_configs()
        if logger_configs:
            self._apply_configs(logger_configs)

    ############################
    def _apply_configs(self, configs):
        """Receive a new map of {logger: config} and start/stop loggers as
        necessary to match it.
        """
        with self.config_lock:
            # If we're in the process of quitting, go home - a different
            # thread is already shutting things down.
            if self.quit_flag:
                return

            stale_loggers = set(self.logger_states) - set(configs)
            new_loggers = set(configs) - set(self.logger_states)
            other_loggers = set(self.logger_states) - stale_loggers - new_loggers

            logging.debug('Stale: %s', stale_loggers)
            logging.debug('New: %s', new_loggers)
            logging.debug('Other: %s', other_loggers)

            # If anything is about to change, record any change of mode
            # first, since it is usually the cause.
            changing = stale_loggers or new_loggers or any(
                configs[logger] != self.logger_states[logger].config
                for logger in other_loggers)
            if changing:
                self._journal_mode(self.api.get_active_mode())

            # Find and shut down loggers that don't exist in our new configs
            for logger in stale_loggers:
                logging.info('Shutting down logger %s.', logger)
                self._journal_logger_stopped(logger, reason='no longer configured')
                self._delete_logger(logger)

            # Add loggers that have first appeared in our new config and
            # start them up.
            for logger in new_loggers:
                new_config = configs[logger]
                logging.info('Starting new logger %s with %s.', logger,
                             new_config.get('name', 'no_name'))
                self._start_logger(logger, new_config)
                self.journal.record('logger_started', logger=logger,
                                    config=new_config.get('name'),
                                    config_sha256=config_hash(new_config),
                                    code=self.logger_states[logger].code,
                                    pid=self._pid(logger))

            # For existing loggers, see whether their configs have
            # changed. If so, stop and restart with new config.
            for logger in other_loggers:
                new_config = configs[logger]
                old_config = self.logger_states[logger].config
                if new_config == old_config:
                    logging.debug('Config for %s unchanged.', logger)
                    continue

                logging.info('Updating %s from %s to %s', logger,
                             old_config.get('name', 'no_name'),
                             new_config.get('name', 'no_name'))
                crashes = self.logger_states[logger].crash_count
                self._delete_logger(logger)
                self._start_logger(logger, new_config)
                entry = dict(logger=logger, **{'from': old_config.get('name')},
                             to=new_config.get('name'),
                             config_sha256=config_hash(new_config),
                             code=self.logger_states[logger].code,
                             pid=self._pid(logger))
                if crashes:
                    entry['crashes_before_change'] = crashes
                self.journal.record('config_changed', **entry)

            self.active_configs = configs

    ############################
    def _journal_mode(self, mode):
        """Record the active mode in the journal if it has changed. Called
        from both the update loop and the API's update callback, so locked."""
        with self.journaled_mode_lock:
            if mode != self.journaled_mode:
                self.journal.record('mode_changed', **{'from': self.journaled_mode},
                                    to=mode)
                self.journaled_mode = mode

    def _journal_logger_stopped(self, logger, reason):
        """Record that a logger is being stopped, with how many times it had
        crashed if it was in the middle of a run of crashes."""
        state = self.logger_states.get(logger)
        if not state:
            return
        entry = dict(logger=logger, config=state.config.get('name'), reason=reason)
        if state.crash_count:
            entry['crashes_before_stop'] = state.crash_count
        self.journal.record('logger_stopped', **entry)

    def _pid(self, logger):
        state = self.logger_states.get(logger)
        process = state.runner.process if state else None
        return process.pid if process else None

    ############################
    def _start_logger(self, logger, config):
        """Create and start a LoggerRunner for the passed config. ONLY CALL
        THIS WITH config_lock HELD, for thread safety."""
        config_name = config.get('name', logger + '_config')
        logging.info('Called start_logger for %s: %s', logger, config_name)

        stderr_filename = self.stderr_file_pattern.format(logger=logger)

        # The runner captures the logger's actual stderr (fd 2) via a pipe
        # and relays each line back to us; we forward them to the cached
        # data server over our own connection, so the (possibly dying)
        # logger process is never responsible for delivering its own
        # death message.
        def stderr_callback(line, logger=logger):
            self._forward_logger_stderr(logger, line)

        # The relay thread also tells us - via pipe EOF - when the process
        # has died, so we can restart it immediately instead of waiting
        # for the next polling check.
        def death_callback(runner, logger=logger):
            self._handle_logger_death(runner, logger)

        runner = LoggerRunner(config=config, name=logger,
                              stderr_filename=stderr_filename,
                              stderr_max_bytes=self.stderr_max_bytes,
                              stderr_backup_count=self.stderr_backup_count,
                              stderr_callback=stderr_callback,
                              death_callback=death_callback,
                              logger_log_level=self.logger_log_level)
        self.logger_states[logger] = LoggerState(config=config, runner=runner)
        self.logger_states[logger].code = self._code_version()
        runner.start()

    ############################
    def _delete_logger(self, logger):
        """Shut down the named logger and forget about it. ONLY CALL THIS
        WITH config_lock HELD, for thread safety."""
        state = self.logger_states.get(logger)
        if not state:
            logging.warning('Stale logger %s not found?!?', logger)
            return
        logging.info('Waiting for logger %s to complete', logger)
        state.runner.quit()
        del self.logger_states[logger]

    ############################
    def _check_loggers(self):
        """Polling safety net: check that all the loggers we ought to be
        running are running, and restart any that have died unexpectedly.
        The primary death signal is _handle_logger_death(), called by each
        runner's stderr relay thread when its pipe hits EOF; this loop
        catches anything that slips past it.
        """
        logging.debug('Checking loggers...')
        with self.config_lock:
            for logger, state in self.logger_states.items():
                self._consider_restart(logger, state)
                self._check_recovery(logger, state)

    ############################
    def _check_recovery(self, logger, state):
        """If a logger that has been crashing has now stayed up for
        min_uptime seconds, record in the journal that it has recovered, and
        how many times it crashed. ONLY CALL THIS WITH config_lock HELD."""
        if not state.crash_count or not state.runner.is_alive():
            return
        if time.time() - state.last_started < self.min_uptime:
            return
        self.journal.record('logger_recovered', logger=logger,
                            config=state.config.get('name'),
                            crashes=state.crash_count,
                            crashing_for_seconds=round(state.last_started -
                                                       state.crash_episode_start, 1),
                            code=state.code, pid=self._pid(logger))
        state.crash_count = 0
        state.crash_episode_start = None

    ############################
    def _consider_restart(self, logger, state):
        """If the passed logger is unexpectedly dead, restart it - unless it
        has died max_tries times without staying up at least min_uptime
        seconds, in which case declare it failed and stop trying. ONLY CALL
        THIS WITH config_lock HELD, for thread safety.
        """
        runner = state.runner
        if not runner.is_runnable():
            return
        if runner.is_alive():
            return
        if runner.is_failed():
            return

        # If we're here, runner is runnable, is not running, and hasn't
        # yet been labeled as a failed logger.
        logging.warning('%s unexpectedly dead.', logger)

        # Journal only the first crash of a run of crashes; the rest are
        # counted, and reported when the logger recovers, fails or stops.
        if not state.crash_count:
            state.crash_episode_start = time.time()
            exit_code = runner.process.returncode if runner.process else None
            self.journal.record('logger_crashed', logger=logger,
                                config=state.config.get('name'), exit_code=exit_code,
                                code=state.code)
        state.crash_count += 1

        # How long was it up? If long enough, give it a clean slate.
        if time.time() - state.last_started < self.min_uptime:
            state.restart_count += 1
        else:
            state.restart_count = 0

        # If we've restarted too many times recently, declare the logger
        # failed and move on. max_tries of zero means never stop retrying.
        if self.max_tries and state.restart_count >= self.max_tries:
            runner.failed = True
            logging.warning('%s has failed %s times; not restarting',
                            logger, state.restart_count)
            self.journal.record('logger_failed', logger=logger,
                                config=state.config.get('name'),
                                crashes=state.crash_count)
            return

        # If here, we're going to try restarting.
        logging.info('%s - restarting', logger)
        state.last_started = time.time()
        state.code = self._code_version()
        runner.start()

    ############################
    def _handle_logger_death(self, runner, logger):
        """Called - from the dead runner's stderr relay thread - when a
        logger process's stderr pipe hits EOF, i.e. the process has exited
        and its last words have been delivered. Restart it (or declare it
        failed) right away rather than waiting for the next polling check.
        """
        if self.quit_flag or runner.quit_flag:
            return  # deliberate shutdown, not a death

        # Acquire the lock with a timeout: a manager thread holding it may
        # be in runner.quit(), joining the very relay thread we're running
        # in. Re-checking the quit flags lets us bail out instead of
        # stalling that join.
        while not self.config_lock.acquire(timeout=0.5):
            if self.quit_flag or runner.quit_flag:
                return
        try:
            state = self.logger_states.get(logger)
            if not state or state.runner is not runner:
                return  # stale notification; logger was reconfigured
            self._consider_restart(logger, state)
        finally:
            self.config_lock.release()

    ############################
    def get_status(self):
        """Return a dict of the current config name, run status and data
        activity of each logger in the form, e.g.:

        {'s330': {'config': 's330->net', 'status': 'RUNNING',
                  'records': 18234, 'seconds_since_data': 0.4,
                  'data_status': 'OK',
                  'readers': [{'records': 18234, 'seconds_since_data': 0.4,
                               'eof': False}]},
         'gyr1': {'config': 'gyr1->file', 'status': 'FAILED',
                  'records': None, 'seconds_since_data': None,
                  'data_status': None, 'readers': None},
        }

        Possible status are EXITED, RUNNING, FAILED and STARTING. EXITED
        is the status when a logger is not 'runnable' - e.g. the 'off'
        config. STARTING is used when a runner is runnable but is not
        running and is not FAILED - i.e. we haven't given up on it.

        The other fields are None unless the logger is RUNNING:

        records - how many non-empty records the logger's readers have
              returned since it was started, before any transforms. A
              display can show activity whenever it goes up.

        seconds_since_data - how long ago any of its readers last returned
              one; None if none has since it was started.

        data_status - None if the logger has no deadman_seconds (see
              __init__()); otherwise OK, STALE if it has gone more than
              deadman_seconds without data, or NO_DATA if it hasn't read
              anything in the deadman_seconds since it started. To allow
              for the logger reporting its reads only every STATUS_INTERVAL
              seconds, STALE and NO_DATA wait that much longer. A STALE or
              NO_DATA logger stays so until it has read two records within
              deadman_seconds of each other, so a sensor whose gaps hover
              around the threshold doesn't flap between OK and STALE.

        readers - the same counts for each of its readers, in config order,
              and whether that reader has returned None (given up).
        """
        logger_status = {}
        now = time.time()
        with self.config_lock:
            for logger, state in self.logger_states.items():
                config_name = state.config.get('name', 'no name')

                if not state.runner.is_runnable():
                    status = 'EXITED'
                elif state.runner.is_alive():
                    status = 'RUNNING'
                elif state.runner.is_failed():
                    status = 'FAILED'
                else:
                    status = 'STARTING'
                logger_status[logger] = {'config': config_name, 'status': status}
                if status == 'RUNNING':
                    logger_status[logger].update(self._data_activity(logger, state, now))
                else:
                    state.data_status = state.recovery_records = None
                    logger_status[logger].update(
                        {'records': None, 'seconds_since_data': None,
                         'data_status': None, 'readers': None})
        return logger_status

    ############################
    def _data_activity(self, logger, state, now):
        """Return the records, seconds_since_data, data_status and readers
        fields of get_status() for a running logger."""
        def age(timestamp):
            return None if timestamp is None else round(max(now - timestamp, 0), 1)

        reader_status = state.runner.reader_status()
        if reader_status:
            readers = [{'records': records, 'seconds_since_data': age(last), 'eof': eof}
                       for records, last, eof in zip(reader_status['records'],
                                                     reader_status['last_received'],
                                                     reader_status['eof'])]
            last_received = max((last for last in reader_status['last_received']
                                 if last is not None), default=None)
        else:
            readers = []  # no report yet
            last_received = None

        records = sum(reader['records'] for reader in readers)
        data_status = None
        deadman_seconds = self._deadman_seconds(logger)
        if deadman_seconds:
            # The logger reports its reads every STATUS_INTERVAL seconds, so
            # one may have arrived that long ago without our hearing of it.
            limit = deadman_seconds + STATUS_INTERVAL
            if last_received is not None:
                data_status = 'STALE' if now - last_received > limit else 'OK'
            else:
                started = state.runner.started_at or state.last_started
                data_status = 'NO_DATA' if now - started > limit else 'OK'
            data_status = self._debounce_data_status(state, data_status, records)
        else:
            state.recovery_records = None
        state.data_status = data_status

        return {'records': records,
                'seconds_since_data': age(last_received),
                'data_status': data_status,
                'readers': readers}

    ############################
    @staticmethod
    def _debounce_data_status(state, data_status, records):
        """Return the data_status to give a logger whose raw status is
        data_status. A logger that was STALE or NO_DATA stays so after it
        reads a record until it reads another without going STALE in
        between: then its data has resumed. Otherwise a sensor reporting
        about as often as its deadman threshold would go STALE and OK
        again with every record."""
        problems = ('STALE', 'NO_DATA')
        if data_status == 'OK' and state.data_status in problems:
            # The first record back; a restart starts the count over
            if state.recovery_records is None or records < state.recovery_records:
                state.recovery_records = records
            if records <= state.recovery_records:
                return state.data_status  # not yet resumed
        state.recovery_records = None
        return data_status

    ############################
    def _deadman_seconds(self, logger):
        """How many seconds the named logger may go without data: its own
        'deadman_seconds' from the cruise definition if it has one, else
        the manager's default. None means don't check."""
        logger_def = self.loggers.get(logger) if isinstance(self.loggers, dict) else None
        value = logger_def.get('deadman_seconds') if isinstance(logger_def, dict) else None
        if value is None:
            return self.deadman_seconds
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = 0
        if value <= 0:
            logging.debug('Ignoring deadman_seconds of logger %s: %r is not '
                          'a positive number', logger, logger_def.get('deadman_seconds'))
            return self.deadman_seconds
        return value

    ############################
    def _report_data_status(self, logger_status):
        """Log, and record in the journal, each running logger that has
        just stopped receiving data or has just started again, so these
        events are kept even when nobody is watching a display."""
        problems = ('STALE', 'NO_DATA')
        with self.config_lock:
            for logger, status in logger_status.items():
                state = self.logger_states.get(logger)
                if not state:
                    continue
                new, old = status.get('data_status'), state.reported_data_status
                state.reported_data_status = new
                if new in problems and old not in problems:
                    since = status.get('seconds_since_data')
                    if new == 'NO_DATA':
                        logging.warning('Logger %s has read no data since it '
                                        'started', logger)
                    else:
                        logging.warning('Logger %s has read no data for %s seconds',
                                        logger, since)
                    self.journal.record('logger_data_stopped', logger=logger,
                                        config=status.get('config'),
                                        data_status=new, seconds_since_data=since,
                                        deadman_seconds=self._deadman_seconds(logger))
                elif new == 'OK' and old in problems:
                    logging.warning('Logger %s is reading data again', logger)
                    self.journal.record('logger_data_resumed', logger=logger,
                                        config=status.get('config'),
                                        data_status_before=old)

    ############################
    def _run_loggers_loop(self):
        """Main supervision loop: update configs from the API, restart any
        loggers that have died unexpectedly, and send status reports to the
        cached data server.
        """
        while not self.quit_flag:
            try:
                self.update_configs()
                self._check_loggers()
                self._send_status()
            except Exception as e:
                # Catch broadly: a transient API error (e.g. SQLAlchemy
                # NoResultFound when no cruise is loaded yet) must not kill
                # this thread; we recover on the next iteration. See
                # upstream #562.
                logging.warning('Error in logger update loop: %s', e)
            time.sleep(self.interval)

    ############################
    def _send_status(self):
        """Assemble logger status and cruise mode and send them to the
        cached data server.
        """
        logger_status = self.get_status()
        self._report_data_status(logger_status)
        self.logger_status = logger_status
        self.status_time = time.time()
        self._write_record_to_data_server('status:logger_status', logger_status)

        # Now get and send cruise mode
        mode_map = {'active_mode': self.api.get_active_mode()}
        self._write_record_to_data_server('status:cruise_mode', mode_map)

        # Record a mode change that didn't change any logger's config (one
        # that did was recorded when the configs were applied).
        self._journal_mode(mode_map['active_mode'])

    ############################
    def load_definition_from_api(self):
        """Fetch a new cruise definition from the API and build local maps.
        Then send an updated cruise definition to the console.

        Called from _send_cruise_definition_loop() when it notices a new
        definition has been loaded, and also registered as a callback so
        the API can invoke it when a new definition is loaded. Search for
        the line:

          api.on_load(callback=logger_manager.load_definition_from_api)

        in this file to see where.
        """
        logging.info('Fetching new cruise definitions from API')
        try:
            self.loggers = self.api.get_loggers()

            self.cruise = self.api.get_configuration()  # a Cruise object
            self.cruise_filename = self.cruise.get('config_filename')
            loaded_time = self.cruise.get('loaded_time')
            self.cruise_loaded_time = datetime.datetime.timestamp(loaded_time)
            self.active_mode = self.api.get_active_mode()
            self._journal_definition_loaded(loaded_time)

            # Send updated cruise definition to CDS for console to read.
            cruise_dict = {
                'cruise_id': self.cruise.get('id', ''),
                'filename': self.cruise_filename,
                'config_timestamp': self.cruise_loaded_time,
                'loggers': self.loggers,
                'modes': self.cruise.get('modes', {}),
                'active_mode': self.active_mode,
            }
            logging.info('Sending updated cruise definitions to CDS.')
            self._write_record_to_data_server(
                'status:cruise_definition', cruise_dict)
        except Exception as e:
            logging.info('Failed to update cruise definition: %s', e)

    ############################
    def _journal_definition_loaded(self, loaded_time):
        """Record a newly loaded cruise definition, with a hash of its file
        so the journal can be matched to a snapshot of it."""
        # Some data stores report the cruise id and filename at the top
        # level of the configuration, others under its 'cruise' key.
        cruise_section = self.cruise.get('cruise') or {}
        cruise_id = self.cruise.get('id') or cruise_section.get('id')
        filename = self.cruise_filename or cruise_section.get('config_filename')

        # The same load is reported both by the API's callback and by the
        # loop that watches for new definitions; record it once.
        if (cruise_id, loaded_time) == self.journaled_definition:
            return
        self.journaled_definition = (cruise_id, loaded_time)

        # Data stores give the load time as a datetime, naive UTC or aware.
        if isinstance(loaded_time, datetime.datetime):
            if loaded_time.tzinfo is not None:
                loaded_time = loaded_time.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            loaded_time = loaded_time.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'

        file_sha256 = None
        if filename:
            try:
                with open(filename, 'rb') as f:
                    file_sha256 = hashlib.sha256(f.read()).hexdigest()
            except OSError:
                pass

        # The hash of every file the definition is built from - its includes,
        # device definitions and so on - so that a snapshot can tell exactly
        # which have changed since, and so we can watch them.
        files = self._definition_file_hashes(filename)
        self.definition_files = {path: (self._mtime(path), sha256)
                                 for path, sha256 in (files or {}).items()}
        self.definition_filename = filename

        self.journal.record('definition_loaded', cruise_id=cruise_id, filename=filename,
                            loaded_time=loaded_time, file_sha256=file_sha256, files=files)
        self._take_snapshot(filename, reason='definition loaded')

    ############################
    def _code_version(self):
        """The version of the code a logger started now would run (see
        config_snapshot.code_version()), for the journal; None if there's no
        journal or it can't be determined. Cached briefly. Never raises."""
        if not self.journal.filebase:
            return None
        computed, version = self.code_version_cache
        if time.time() - computed < CODE_VERSION_CACHE_SECONDS:
            return version
        try:
            from server.config_snapshot import code_version
            version = code_version()
        except Exception as e:  # noqa: BLE001 - must not stop the manager
            logging.warning('Could not determine code version: %s', e)
            version = None
        self.code_version_cache = (time.time(), version)
        return version

    ############################
    def _definition_file_hashes(self, filename):
        """{path: sha256} of the files a definition is built from, or None
        if they can't be determined. Never raises."""
        # Nothing to do if there's neither a journal nor snapshots to use them.
        if not filename or not (self.journal.filebase or self.snapshot_dir):
            return None
        try:
            from server.config_snapshot import definition_file_hashes
            return definition_file_hashes(filename)
        except Exception as e:  # noqa: BLE001 - must not stop the manager
            logging.warning('Could not list the files cruise definition %s '
                            'is built from: %s', filename, e)
            return None

    @staticmethod
    def _mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    ############################
    def _check_definition_files(self):
        """If any file the loaded definition was built from has changed,
        record which in the journal, and take a snapshot if we're taking
        them. Cheap when nothing has changed: one stat per file."""
        changed = {}
        for path, (mtime, sha256) in list(self.definition_files.items()):
            new_mtime = self._mtime(path)
            if new_mtime == mtime:
                continue
            new_sha256 = None
            if new_mtime is not None:
                try:
                    with open(path, 'rb') as f:
                        new_sha256 = hashlib.sha256(f.read()).hexdigest()
                except OSError:
                    pass
            self.definition_files[path] = (new_mtime, new_sha256)
            if new_sha256 != sha256:   # touched but unchanged isn't a change
                changed[path] = new_sha256
        if changed:
            self.journal.record('definition_files_changed', filename=self.definition_filename,
                                files=changed)
            self._take_snapshot(self.definition_filename, reason='definition files changed')

    ############################
    def _take_snapshot(self, filename, reason):
        """If we're taking snapshots, take one of the definition in filename,
        in the background, and record it in the journal."""
        if not self.snapshot_dir or not filename:
            return

        def snapshot():
            try:
                from server.config_snapshot import take_snapshot
                path = take_snapshot(filename, output_dir=self.snapshot_dir,
                                     journal=self.journal.filebase)
                self.journal.record('snapshot_taken', reason=reason, path=path)
            except Exception as e:  # noqa: BLE001 - must not stop the manager
                logging.warning('Could not take snapshot of %s: %s', filename, e)
                self.journal.record('snapshot_failed', reason=reason, error=str(e))

        threading.Thread(target=snapshot, name='snapshot', daemon=True).start()

    ############################
    def _send_cruise_definition_loop(self):
        """Iteratively check whether the cruise definition in the data store
        (or its source file) has changed. If the file has changed, send a
        notification to the console so it can ask whether the user wants to
        reload. If the data store has a definition with a newer timestamp,
        rebuild our local maps and send the updated definition to the
        cached data server.
        """
        last_loaded_timestamp = 0
        # No cruise loaded is a normal state (e.g. right after install), so
        # say so once rather than on every pass through the loop.
        reported_no_cruise = False

        while not self.quit_flag:
            try:
                self.cruise = self.api.get_configuration()  # a Cruise object
                if not self.cruise:
                    if not reported_no_cruise:
                        logging.info('No cruise definition loaded; waiting for one.')
                        reported_no_cruise = True
                    time.sleep(self.interval * 2)
                    continue
                reported_no_cruise = False
                self.cruise_filename = self.cruise.get('config_filename')
                loaded_time = self.cruise.get('loaded_time')
                self.cruise_loaded_time = datetime.datetime.timestamp(loaded_time)

                # Has cruise definition file changed since we loaded it? If so,
                # send a notification to console so it can ask if user wants to
                # reload.
                if self.cruise_filename:
                    try:
                        mtime = os.path.getmtime(self.cruise_filename)
                        if mtime > self.cruise_loaded_time:
                            logging.debug('Cruise file timestamp changed!')
                            self._write_record_to_data_server('status:file_update', mtime)
                    except FileNotFoundError:
                        logging.debug('Cruise file "%s" has disappeared?', self.cruise_filename)

                # Has any file the definition was built from changed?
                self._check_definition_files()

                # Does database have a cruise definition with a newer timestamp?
                # Means user loaded/reloaded definition. Update our maps to
                # reflect the new values and send an updated cruise_definition
                # to the console.
                if self.cruise_loaded_time > last_loaded_timestamp:
                    last_loaded_timestamp = self.cruise_loaded_time
                    logging.info('New cruise definition detected - rebuilding maps.')
                    self.load_definition_from_api()

            except Exception as e:
                logging.warning('Error checking cruise definition: %s', e)

            # Whether or not we've sent an update, sleep
            time.sleep(self.interval * 2)

    ############################
    def _forward_logger_stderr(self, logger, line):
        """Receive one line of a logger's stderr from its LoggerRunner's
        relay thread and forward it to the cached data server. Lines arrive
        already formatted/timestamped by the logger process itself.
        """
        if self.data_server_writer:
            record = DASRecord(data_id='stderr',
                               fields={'stderr:logger:' + logger: line})
            self.data_server_writer.write(record)

    ############################
    def _write_record_to_data_server(self, field_name, record):
        """Format and label a record and send it to the cached data server.
        """
        if self.data_server_writer:
            das_record = DASRecord(fields={field_name: record})
            logging.debug('DASRecord: %s' % das_record)
            self.data_server_writer.write(das_record)
        else:
            logging.info('Update: %s: %s', field_name, record)


################################################################################
class AnotherManagerRunning(Exception):
    """Raised by acquire_lock() when another logger manager holds the lock."""

    def __init__(self, running_pid):
        super().__init__(running_pid)
        self.running_pid = running_pid


def acquire_lock(lock_file):
    """Take an exclusive lock on lock_file, so that only one logger manager
    runs on this host at a time, and write our pid into it (#686).

    Returns the open lock file, which must be kept open: the lock lasts as
    long as it does, and the operating system releases it when this process
    exits, however it exits, so a crash leaves no stale lock to clear. Returns
    None, with a warning, if the lock can't be taken for any reason other than
    another manager holding it - an unwritable directory, say - so that the
    manager still runs. Raises AnotherManagerRunning, with the pid recorded in
    the file, if another manager holds it.
    """
    try:
        os.makedirs(os.path.dirname(os.path.abspath(lock_file)), exist_ok=True)
        lock = open(lock_file, 'a+')  # not 'w': that would empty a held lock's pid
    except OSError as e:
        logging.warning('Could not open lock file %s (%s), so not checking for '
                        'another logger manager on this host.', lock_file, e)
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        running_pid = lock.read().strip() or 'unknown'
        lock.close()
        raise AnotherManagerRunning(running_pid)
    except OSError as e:
        logging.warning('Could not lock %s (%s), so not checking for another '
                        'logger manager on this host.', lock_file, e)
        lock.close()
        return None
    lock.seek(0)
    lock.truncate()
    lock.write(f'{os.getpid()}\n')
    lock.flush()
    return lock


################################################################################
def run_data_server(data_server_websocket,
                    data_server_back_seconds, data_server_cleanup_interval,
                    data_server_interval):
    """Run a CachedDataServer (to be called as a separate process),
    accepting websocket connections to receive data to be cached and
    served.
    """
    # First get the port that we're going to run the data server on. Because
    # we're running it locally, it should only have a port, not a hostname.
    # We should try to handle it if they prefix with a ':', though.
    data_server_websocket = data_server_websocket or DEFAULT_DATA_SERVER_WEBSOCKET
    websocket_port = int(data_server_websocket.split(':')[-1])
    server = CachedDataServer(port=websocket_port, interval=data_server_interval)

    # The server will start serving in its own thread after
    # initialization, but we need to manually fire up the cleanup loop
    # if we want it. Maybe we should have this also run automatically in
    # its own thread after initialization?
    server.cleanup_loop()


################################################################################
if __name__ == '__main__':  # noqa: C901
    import argparse
    import atexit
    import readline

    from server.server_api_command_line import ServerAPICommandLine

    parser = argparse.ArgumentParser()
    parser.add_argument('--config', dest='config', action='store',
                        help='Name of configuration file to load.')
    parser.add_argument('--mode', dest='mode', action='store', default=None,
                        help='Optional name of mode to start system in.')

    database_choices = ['memory', 'django', 'fastapi']
    if SQLITE_API_DEFINED:
        database_choices.append('sqlite')
    parser.add_argument('--database', dest='database', action='store',
                        choices=database_choices,
                        default='memory', help='What backing store database '
                        'to use.')

    parser.add_argument('--stderr_file_pattern', dest='stderr_file_pattern',
                        default='/var/log/openrvdas/loggers/{logger}.stderr',
                        help='Pattern into which logger name will be '
                        'interpolated to create the file path/name to which '
                        'the logger\'s stderr will be written. E.g. '
                        '\'/var/log/openrvdas/loggers/{logger}.stderr\'')

    parser.add_argument('--stderr_max_bytes', dest='stderr_max_bytes',
                        type=int, default=STDERR_MAX_BYTES,
                        help='Size in bytes at which each logger\'s stderr '
                        f'file is rotated. Default: {STDERR_MAX_BYTES}')

    parser.add_argument('--stderr_backup_count', dest='stderr_backup_count',
                        type=int, default=STDERR_BACKUP_COUNT,
                        help='How many rotated stderr files to keep per '
                        f'logger. Default: {STDERR_BACKUP_COUNT}')

    # Arguments for cached data server
    parser.add_argument('--data_server_websocket', dest='data_server_websocket',
                        action='store', default=None,
                        help='Address at which to connect to cached data server '
                        'to send status updates.')
    parser.add_argument('--start_data_server', dest='start_data_server',
                        action='store_true', default=False,
                        help='Whether to start our own cached data server.')
    parser.add_argument('--data_server_back_seconds',
                        dest='data_server_back_seconds', action='store',
                        type=float, default=480,
                        help='Maximum number of seconds of old data to keep '
                        'for serving to new clients.')
    parser.add_argument('--data_server_cleanup_interval',
                        dest='data_server_cleanup_interval',
                        action='store', type=float, default=60,
                        help='How often to clean old data out of the cache.')
    parser.add_argument('--data_server_interval', dest='data_server_interval',
                        action='store', type=float, default=1,
                        help='How many seconds to sleep between successive '
                        'sends of data to clients.')

    parser.add_argument('--interval', dest='interval', action='store',
                        type=float, default=0.5,
                        help='How many seconds to sleep between logger checks.')
    parser.add_argument('--state_journal', dest='state_journal',
                        default=DEFAULT_STATE_JOURNAL,
                        help='Path prefix of daily files recording each change '
                        'of mode, logger config and logger state, one DASRecord '
                        'per line, readable by LogfileReader. Use "none" to '
                        'turn the journal off. Default: '
                        f'{DEFAULT_STATE_JOURNAL}')
    parser.add_argument('--snapshot_dir', dest='snapshot_dir', default=None,
                        help='If set, save a snapshot of the cruise definition and '
                        'everything it depends on in this directory each time a '
                        'definition is loaded or a file it depends on changes. '
                        'See server/config_snapshot.py.')
    parser.add_argument('--lock_file', dest='lock_file', default=DEFAULT_LOCK_FILE,
                        help='File to lock while running, so that a second logger '
                        'manager can\'t start on this host. Give separate installs '
                        'on one host separate lock files. Use "none" to turn the '
                        f'check off. Default: {DEFAULT_LOCK_FILE}')
    parser.add_argument('--max_tries', dest='max_tries', action='store', type=int,
                        default=DEFAULT_MAX_TRIES,
                        help='Number of times to retry failed loggers. If '
                        'zero, then never stop retrying.')
    parser.add_argument('--min_uptime', dest='min_uptime', action='store',
                        type=float, default=DEFAULT_MIN_UPTIME,
                        help='How many seconds a logger must run to count as '
                        'having been successfully started and reset its '
                        'restart count.')
    parser.add_argument('--deadman_seconds', dest='deadman_seconds',
                        type=float, default=None,
                        help='Report a running logger as STALE (or NO_DATA) '
                        'when it has read no data for this many seconds. A '
                        'logger\'s own deadman_seconds in the cruise '
                        'definition overrides this. If omitted, only loggers '
                        'that set their own are checked.')

    parser.add_argument('--no-console', dest='no_console', default=False,
                        action='store_true', help='Run without a console '
                        'that reads commands from stdin.')

    parser.add_argument('-v', '--verbosity', dest='verbosity',
                        default=0, action='count',
                        help='Increase output verbosity')
    parser.add_argument('-V', '--logger_verbosity', dest='logger_verbosity',
                        default=0, action='count',
                        help='Increase output verbosity of component loggers')
    args = parser.parse_args()
    if args.deadman_seconds is not None and args.deadman_seconds <= 0:
        parser.error('--deadman_seconds must be a positive number of seconds')

    # Set up logging first of all
    LOG_LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}

    log_level = LOG_LEVELS[min(args.verbosity, max(LOG_LEVELS))]
    logging.basicConfig(format=DEFAULT_LOGGING_FORMAT, level=log_level)

    # What level do we want our component loggers to write?
    logger_log_level = LOG_LEVELS[min(args.logger_verbosity, max(LOG_LEVELS))]

    ############################
    # Refuse to start if another logger manager is running on this host:
    # each would run its own copy of every logger (#686). Keep the lock
    # file open for as long as we run.
    manager_lock = None
    if args.lock_file.lower() != 'none':
        try:
            manager_lock = acquire_lock(args.lock_file)
        except AnotherManagerRunning as e:
            logging.fatal('Another logger manager (pid %s) is already running on '
                          'this host, holding %s. Not starting a second one, which '
                          'would run a second copy of every logger. Stop it first '
                          '("pgrep -fl logger_manager" lists them), or use '
                          '--lock_file none to run anyway.', e.running_pid, args.lock_file)
            journal = None if args.state_journal.lower() == 'none' else args.state_journal
            StateJournal(journal).record('manager_refused', host=HOSTNAME, user=USER,
                                         pid=os.getpid(), running_pid=e.running_pid,
                                         lock_file=args.lock_file)
            sys.exit(1)

    ############################
    # First off, start any servers we're supposed to be running
    logging.info('Preparing to start LoggerManager.')

    # If we're supposed to be running our own CachedDataServer, start it
    # here in its own daemon process (daemon so that it dies when we exit).
    if args.start_data_server:
        data_server_proc = multiprocessing.Process(
            name='openrvdas_data_server',
            target=run_data_server,
            args=(args.data_server_websocket,
                  args.data_server_back_seconds, args.data_server_cleanup_interval,
                  args.data_server_interval),
            daemon=True)
        data_server_proc.start()

    ############################
    # Instantiate API - are we using an in-memory store, SQLite or Django
    # database as our backing store? Do our imports conditionally, so
    # they don't actually have to have Django if they're not using it.
    if args.database == 'django':
        from django_gui.django_server_api import DjangoServerAPI
        api = DjangoServerAPI()
    elif args.database == 'memory':
        from server.in_memory_server_api import InMemoryServerAPI
        api = InMemoryServerAPI()
    elif args.database == 'sqlite':
        from server.sqlite_server_api import SQLiteServerAPI  # noqa F811
        api = SQLiteServerAPI()
    elif args.database == 'fastapi':
        from server.fastapi_server_api import FastAPIServerAPI  # noqa F811
        api = FastAPIServerAPI()
    else:
        raise ValueError('Illegal arg for --database: "%s"' % args.database)

    ############################
    # Create our LoggerManager
    logger_manager = LoggerManager(
        api=api,
        data_server_websocket=args.data_server_websocket,
        stderr_file_pattern=args.stderr_file_pattern,
        stderr_max_bytes=args.stderr_max_bytes,
        stderr_backup_count=args.stderr_backup_count,
        max_tries=args.max_tries,
        min_uptime=args.min_uptime,
        deadman_seconds=args.deadman_seconds,
        interval=args.interval,
        state_journal=None if args.state_journal.lower() == 'none' else args.state_journal,
        snapshot_dir=args.snapshot_dir,
        logger_log_level=logger_log_level)

    # When told to quit, shut down gracefully
    api.on_quit(callback=logger_manager.quit)

    # When an active config changes in the database, update our configs here
    api.on_update(callback=logger_manager.update_configs)

    # When new configs are loaded, update our maps and send the new
    # definition to the cached data server
    api.on_load(callback=logger_manager.load_definition_from_api)

    ############################
    # If they've given us an initial configuration, get and load it.
    if args.config:
        config = read_config(args.config)
        config = expand_cruise_definition(config)

        # Hacky bit: need to stash the config filename for posterity
        if 'cruise' not in config or config['cruise'] is None:
            config['cruise'] = {}

        config['cruise']['config_filename'] = args.config
        api.load_configuration(config)

        active_mode = args.mode or api.get_default_mode()
        api.set_active_mode(active_mode)
        api.message_log(source=SOURCE_NAME, user='(%s@%s)' % (USER, HOSTNAME),
                        log_level=api.INFO,
                        message='started with: %s, mode %s' %
                        (args.config, active_mode))

    ############################
    # Start all the various LoggerManager threads running
    logger_manager.start()

    try:
        # If no console, just wait for the logger supervision thread to
        # end as a signal that we're done.
        if args.no_console:
            logging.warning('--no-console specified; waiting for LoggerManager '
                            'to exit.')
            if logger_manager.run_loggers_thread:
                logger_manager.run_loggers_thread.join()
            else:
                logging.warning('LoggerManager has no run_loggers_thread? '
                                'Exiting...')
        else:
            # Create reader to read/process commands from stdin. Note: this
            # needs to be in main thread for Ctl-C termination to be properly
            # caught and processed, otherwise interrupts go to the wrong places.

            # Set up command line interface to get commands. Start by
            # reading history file, if one exists, to get past commands.
            hist_filename = '.openrvdas_logger_manager_history'
            hist_path = os.path.join(os.path.expanduser('~'), hist_filename)
            try:
                readline.read_history_file(hist_path)
                # default history len is -1 (infinite), which may grow unruly
                readline.set_history_length(1000)
            except (FileNotFoundError, PermissionError, OSError):
                pass
            atexit.register(readline.write_history_file, hist_path)

            command_line_reader = ServerAPICommandLine(api=api)
            command_line_reader.run()

    except KeyboardInterrupt:
        pass
    logging.debug('Done with logger_manager.py - exiting')

    # Shut down all the loggers we're running
    logger_manager.quit()
