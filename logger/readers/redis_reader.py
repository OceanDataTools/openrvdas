#!/usr/bin/env python3

import logging

# redis is an optional package (the 'redis' extra). Don't fail on import
# if it's missing; only complain if RedisReader is actually used (#803).
try:
    import redis
    REDIS_ENABLED = True
except ModuleNotFoundError:
    REDIS_ENABLED = False

from logger.readers.reader import Reader  # noqa: E402
from logger.utils.optional_package import missing_package_message  # noqa: E402

DEFAULT_HOST = 'localhost'
DEFAULT_PORT = '6379'


################################################################################
class RedisReader(Reader):
    """Read messages from a redis pubsub channel.

    Requires the optional package redis: pip install -e '.[redis]'
    """
    # The web UI's Test Connection page may build this reader from a
    # request: see connection_test_allowed() in logger/listener/listen.py
    TEST_CONNECTION_OK = True

    # Why this class can't be used here, or None if it can (#803)
    MISSING_PACKAGE = None if REDIS_ENABLED else missing_package_message(
        'RedisReader', 'redis', 'redis')

    def __init__(self, channel, password=None, **kwargs):
        """
        Read text records from a Redis pubsub server channel.
        ```
        channel      Redis channel to read from, format channel[@hostname[:port]]
        ```
        """
        super().__init__(**kwargs)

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

        # Connect to the specified server and subscribe to channel
        try:
            self.redis = redis.StrictRedis(host=self.hostname, port=self.port,
                                           password=password, decode_responses=True)
            self.pubsub = self.redis.pubsub()
            self.pubsub.subscribe(self.channel)
        except redis.exceptions.ConnectionError as e:
            logging.error('Unable to connect to server at %s:%d',
                          self.hostname, self.port)
            raise e

    ############################
    def read(self):
        """Read/wait for message from pubsub channel."""

        while True:
            message = next(iter(self.pubsub.listen()))
            logging.debug('Got message "%s"', message)
            if message.get('type') == 'message':
                data = message.get('data')
                if data:
                    return data

        # Alternatively, we could use
        # while True:
        #  message = self.pubsub.get_message(timeout=10)
        #  if message:
        #    record = message.get('data')
        #    if record:
        #      return record
