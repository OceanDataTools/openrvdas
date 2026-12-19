#!/usr/bin/env python3

import logging

# paho-mqtt is an optional package (the 'mqtt' extra). Don't fail on import
# if it's missing; only complain if MQTTWriter is actually used (#803). If it
# *is* installed, check which version, so we know how to call it.
try:
    import paho.mqtt.client as mqtt
    PAHO_ENABLED = True

    # Check which paho version is being used, so we know how to call it.
    # importlib.metadata is stdlib; the pkg_resources this used to rely on
    # ships with setuptools, which recent Python versions no longer install
    # into a venv by default. When it was missing, the ModuleNotFoundError
    # landed in the handler below and MQTTWriter reported that paho-mqtt
    # wasn't installed, even though it was.
    from importlib.metadata import version as _package_version  # noqa: E402
    PAHO_VERSION = _package_version('paho-mqtt')
    USE_VERSION_FLAG = int(PAHO_VERSION.split('.')[0]) >= 2
except ModuleNotFoundError:
    PAHO_ENABLED = False

from logger.writers.writer import Writer  # noqa: E402
from logger.utils.optional_package import missing_package_message  # noqa: E402


class MQTTWriter(Writer):
    """Write to paho-mqtt broker channel.

    Requires the optional package paho-mqtt: pip install -e '.[mqtt]'
    """
    # Why this class can't be used here, or None if it can (#803)
    MISSING_PACKAGE = None if PAHO_ENABLED else missing_package_message(
        'MQTTWriter', 'paho-mqtt', 'mqtt')

    def __init__(self, broker, channel, client_name=None, qos=0, **kwargs):
        """
        Write text records to a paho-mqtt broker channel.
        ```
        broker       MQTT broker to connect, broker format[###.###.#.###]
        channel      MQTT channel to read from, channel format[@broker/path_of_subscripton]
        client_name  Deprecated
        qos          Quality of service: 0 = at most once, 1 = at least once, 2 = exactly once

        ```
        See /readers/mqtt_reader.py for info on how to start a broker
        """
        super().__init__(**kwargs)  # processes 'quiet' and type hints

        if self.MISSING_PACKAGE:
            raise ModuleNotFoundError(self.MISSING_PACKAGE)
        if qos not in [0, 1, 2]:
            raise ValueError('MQTTWriter parameter qos must be integer value 0, 1 or 2. '
                             f'Found type "{type(qos).__name__}", value "{qos}".')
        self.broker = broker
        self.channel = channel
        self.client_name = client_name
        self.qos = qos

        try:
            if USE_VERSION_FLAG:
                self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            else:
                self.client = mqtt.Client()

            self.client.connect(broker)
            self.client.subscribe(channel)

            self.client.loop_start()

        except mqtt.WebsocketConnectionError as e:
            logging.error('Unable to connect to broker at %s:%s',
                          self.broker, self.channel)
            raise e

    ############################
    def __del__(self):
        """Clean up the connection once finished"""
        # There's no client if the constructor failed, e.g. without paho-mqtt
        client = getattr(self, 'client', None)
        if client:
            client.loop_stop()
            client.disconnect()

    ############################
    def write(self, record: str):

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
            self.client.publish(self.channel, record, self.qos)
        except mqtt.WebsocketConnectionError as e:
            logging.error('Unable to connect to broker at %s:%d',
                          self.broker, self.channel)
            raise e
