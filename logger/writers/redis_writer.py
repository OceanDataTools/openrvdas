#!/usr/bin/env python3

import logging

# redis is an optional package (the 'redis' extra). Don't fail on import
# if it's missing; only complain if RedisWriter is actually used (#803).
try:
    import redis
    REDIS_ENABLED = True
except ModuleNotFoundError:
    REDIS_ENABLED = False

from logger.writers.writer import Writer  # noqa: E402
from logger.utils.optional_package import missing_package_message  # noqa: E402

DEFAULT_HOST = 'localhost'
DEFAULT_PORT = '6379'


class RedisWriter(Writer):
    """Write to redis server pubsub channel.

    Requires the optional package redis: pip install -e '.[redis]'
    """
    # Why this class can't be used here, or None if it can (#803)
    MISSING_PACKAGE = None if REDIS_ENABLED else missing_package_message(
        'RedisWriter', 'redis', 'redis')

    def __init__(self, channel, password=None, **kwargs):
        """
        Write text records to a Redis pubsub server channel.
        ```
        channel      Redis channel to write to, format channel[@hostname[:port]]
        ```
        """
        super().__init__(**kwargs)  # processes 'quiet' and type hints

        if self.MISSING_PACKAGE:
            raise ModuleNotFoundError(self.MISSING_PACKAGE)
        self.channel = channel
        self.hostname = DEFAULT_HOST
        self.port = DEFAULT_PORT

        if channel.find('@') > 0:
            (self.channel, self.hostname) = channel.split(sep='@', maxsplit=1)
        if self.hostname.find(':') > 0:
            (self.hostname, self.port) = self.hostname.split(sep=':', maxsplit=1)
        self.port = int(self.port)

        # Connect to the specified server
        try:
            self.redis = redis.StrictRedis(host=self.hostname, port=self.port,
                                           password=password, decode_responses=True)
            self.redis.ping()
            self.pubsub = self.redis.pubsub()
        except redis.exceptions.ConnectionError as e:
            logging.error('Unable to connect to server at %s:%d',
                          self.hostname, self.port)
            raise e

    ############################
    def write(self, record):
        """Write the record to the pubsub channel."""

        # See if it's something we can process, and if not, try digesting
        if not self.can_process_record(record):  # inherited from BaseModule()
            self.digest_record(record)  # inherited from BaseModule()
            return

        # If record is not a string, try converting to JSON. If we don't know
        # how, throw a hail Mary and force it into str format
        # if not type(record) is str:
        #  if type(record) in [int, float, bool, list, dict]:
        #    record = json.dumps(record)
        #  else:
        #    record = str(record)

        try:
            self.redis.publish(self.channel, record)
        except redis.exceptions.ConnectionError as e:
            logging.error('Unable to connect to server at %s:%d',
                          self.hostname, self.port)
            raise e
