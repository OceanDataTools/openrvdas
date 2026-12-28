#!/usr/bin/env python3

from logger.readers.reader import Reader  # noqa: E402


class NetworkReader(Reader):
    """Replaced by TCPReader and UDPReader. Kept so that a config naming it
    is told what to use instead, rather than that the class doesn't exist;
    it can't be built (#852)."""

    def __init__(self, *args, **kwargs):
        raise ValueError('NetworkReader was replaced by TCPReader and UDPReader; '
                         'use one of those')

    def read(self):
        raise NotImplementedError('NetworkReader was replaced by TCPReader and UDPReader')
