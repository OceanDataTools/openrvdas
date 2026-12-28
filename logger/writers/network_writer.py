#!/usr/bin/env python3

from logger.writers.writer import Writer  # noqa: E402


class NetworkWriter(Writer):
    """Replaced by TCPWriter and UDPWriter. Kept so that a config naming it
    is told what to use instead, rather than that the class doesn't exist;
    it can't be built (#852). (It used to fail with a NameError instead.)"""

    def __init__(self, *args, **kwargs):
        raise ValueError('NetworkWriter was replaced by TCPWriter and UDPWriter; '
                         'use one of those')

    def write(self, record):
        raise NotImplementedError('NetworkWriter was replaced by TCPWriter and UDPWriter')
