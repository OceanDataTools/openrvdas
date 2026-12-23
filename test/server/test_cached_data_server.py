#!/usr/bin/env python3

from os import environ
import asyncio
import json
import logging
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import warnings
import websockets

from server.cached_data_server import (CachedDataServer, RecordCache,  # noqa: E402
                                       STATUS_FIELD_MAX_RECORDS,
                                       _WEBSOCKETS_HAS_HTTP11)

# Django 3 doesn't play nicely when mixing sync and async, so when we
# try to run the Django 'manage.py test' command, it gets unhappy
# unless we explicitly tell it to chill.
environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"


class TestCachedDataServer(unittest.TestCase):

    ############################
    # To suppress resource warnings about unclosed files
    def setUp(self):
        warnings.simplefilter("ignore", ResourceWarning)

    ############################
    def test_basic(self):
        WEBSOCKET_PORT = 8767
        cds = CachedDataServer(port=WEBSOCKET_PORT)
        cds.cache_record({'fields': {'basic_field_1': 'value_11',
                                     'basic_field_2': 'value_21',
                                     'basic_field_3': 'value_31'}})

        # We call this in ensure_future, below
        async def run_test():
            await asyncio.sleep(0.05)
            async with websockets.connect('ws://localhost:%d' % WEBSOCKET_PORT) as ws:
                #####
                to_send = {'type': 'fields'}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got fields result: %s', result)
                response = json.loads(result)
                self.assertEqual(response.get('data'),
                                 ['basic_field_1', 'basic_field_2', 'basic_field_3'])
                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'basic_field_1': 'value_12',
                                               'basic_field_2': 'value_22'}}}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'subscribe', 'interval': 0.2,
                           'fields': {'basic_field_1': {'seconds': 1555507118},
                                      'basic_field_2': {'seconds': 0},
                                      'basic_field_3': {'seconds': -1}}}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got subscribe result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 1 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 2)
                self.assertEqual(len(response['data']['basic_field_1']), 2)
                self.assertEqual(response['data']['basic_field_1'][0][1], 'value_11')
                self.assertEqual(response['data']['basic_field_1'][1][1], 'value_12')
                self.assertEqual(len(response['data']['basic_field_3']), 1)
                self.assertEqual(response['data']['basic_field_3'][0][1], 'value_31')

                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'basic_field_1': 'value_13',
                                               'basic_field_2': 'value_23'}}}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 2 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 2)
                self.assertEqual(len(response['data']['basic_field_1']), 1)
                self.assertEqual(response['data']['basic_field_1'][0][1], 'value_13')
                self.assertEqual(len(response['data']['basic_field_2']), 1)
                self.assertEqual(response['data']['basic_field_2'][0][1], 'value_23')

                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'basic_field_3': 'value_33'}}}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 3 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 1)
                self.assertEqual(len(response['data']['basic_field_3']), 1)
                self.assertEqual(response['data']['basic_field_3'][0][1], 'value_33')

        asyncio.new_event_loop().run_until_complete(run_test())
        time.sleep(1)

    ############################
    def test_wildcard(self):
        WEBSOCKET_PORT = 8768
        cds = CachedDataServer(port=WEBSOCKET_PORT)
        cds.cache_record({'fields': {'wild_field_1': 'value_11',
                                     'wild_field_2': 'value_21',
                                     'wild_field_3': 'value_31',
                                     'wild_field_4': 'value_11',
                                     'wild_field_51': 'value_21',
                                     'wild_field_61': 'value_31'}})

        # We call this in ensure_future, below
        async def run_test():
            await asyncio.sleep(0.1)
            async with websockets.connect('ws://localhost:%d' % WEBSOCKET_PORT) as ws:
                #####
                to_send = {'type': 'fields'}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got fields result: %s', result)
                response = json.loads(result)
                self.assertEqual(response.get('data'),
                                 ['wild_field_1', 'wild_field_2', 'wild_field_3',
                                  'wild_field_4', 'wild_field_51', 'wild_field_61'])
                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'wild_field_1': 'value_12',
                                               'wild_field_2': 'value_22'}}}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'subscribe', 'interval': 0.2,
                           'fields': {'wild_field_*': {'seconds': 1555507118}}}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got subscribe result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 1 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 6)
                self.assertEqual(len(response['data']['wild_field_1']), 2)
                self.assertEqual(response['data']['wild_field_1'][0][1], 'value_11')
                self.assertEqual(response['data']['wild_field_1'][1][1], 'value_12')
                self.assertEqual(len(response['data']['wild_field_3']), 1)
                self.assertEqual(response['data']['wild_field_3'][0][1], 'value_31')

                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'wild_field_1': 'value_13',
                                               'wild_field_2': 'value_23'}}}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 2 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 2)
                self.assertEqual(len(response['data']['wild_field_1']), 1)
                self.assertEqual(response['data']['wild_field_1'][0][1], 'value_13')
                self.assertEqual(len(response['data']['wild_field_2']), 1)
                self.assertEqual(response['data']['wild_field_2'][0][1], 'value_23')

                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'wild_field_3': 'value_33'}}}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 3 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 1)
                self.assertEqual(len(response['data']['wild_field_3']), 1)
                self.assertEqual(response['data']['wild_field_3'][0][1], 'value_33')

        asyncio.new_event_loop().run_until_complete(run_test())
        time.sleep(1)

    ############################
    def test_wildcard_back_seconds(self):
        """Wildcard subscriptions should respect 'seconds' of 0 and -1 rather
        than sending all cached back data for every matching field."""
        WEBSOCKET_PORT = 8772
        cds = CachedDataServer(port=WEBSOCKET_PORT)
        now = time.time()
        for i in range(10):
            cds.cache_record({'timestamp': now - 10 + i,
                              'fields': {'back_field_1': i,
                                         'back_field_2': i,
                                         'other_field': i}})

        async def subscribe_and_ready(fields):
            async with websockets.connect('ws://localhost:%d' % WEBSOCKET_PORT) as ws:
                await ws.send(json.dumps({'type': 'subscribe', 'interval': 0.2,
                                          'fields': fields}))
                result = await ws.recv()
                logging.info('got subscribe result: %s', result)

                await ws.send(json.dumps({'type': 'ready'}))
                result = await ws.recv()
                logging.info('got ready 1 result: %s', result)
                first = json.loads(result)['data']

                cds.cache_record({'timestamp': time.time(),
                                  'fields': {'back_field_1': 'new_1',
                                             'other_field': 'new_other'}})
                await ws.send(json.dumps({'type': 'ready'}))
                result = await ws.recv()
                logging.info('got ready 2 result: %s', result)
                second = json.loads(result)['data']
                return first, second

        async def run_test():
            await asyncio.sleep(0.1)

            # seconds == 0: no back data, then only new values
            first, second = await subscribe_and_ready({'back_field_*': {'seconds': 0}})
            self.assertEqual(first, {})
            self.assertEqual(list(second), ['back_field_1'])
            self.assertEqual([v for ts, v in second['back_field_1']], ['new_1'])

            # seconds == -1: most recent value only, then only new values
            first, second = await subscribe_and_ready({'back_field_*': {'seconds': -1}})
            self.assertEqual(sorted(first), ['back_field_1', 'back_field_2'])
            self.assertEqual([v for ts, v in first['back_field_1']], ['new_1'])
            self.assertEqual([v for ts, v in first['back_field_2']], [9])
            self.assertEqual(list(second), ['back_field_1'])
            self.assertEqual([v for ts, v in second['back_field_1']], ['new_1'])

        asyncio.new_event_loop().run_until_complete(run_test())
        time.sleep(1)

    ############################
    def test_back_records_and_seconds(self):
        """A subscription's first reply holds the records from the last
        'seconds' seconds, and at least the last 'back_records' of them,
        including when that reaches the oldest cached record (#787)."""
        WEBSOCKET_PORT = 8775
        cds = CachedDataServer(port=WEBSOCKET_PORT)
        now = time.time()
        for age in (40, 30, 20, 2, 1):
            cds.cache_record({'timestamp': now - age, 'fields': {'f': age}})

        async def first_reply(spec):
            async with websockets.connect('ws://localhost:%d' % WEBSOCKET_PORT) as ws:
                await ws.send(json.dumps({'type': 'subscribe', 'interval': 0.2,
                                          'fields': {'f': spec}}))
                await ws.recv()
                await ws.send(json.dumps({'type': 'ready'}))
                data = json.loads(await ws.recv())['data']
                return [value for ts, value in data.get('f', [])]

        async def run_test():
            await asyncio.sleep(0.1)
            cases = [
                # The window alone
                ({'seconds': 10}, [2, 1]),
                ({'seconds': 25}, [20, 2, 1]),
                # back_records reaches further back than the window...
                ({'seconds': 10, 'back_records': 3}, [20, 2, 1]),
                # ...to the oldest record, and no further
                ({'seconds': 10, 'back_records': 5}, [40, 30, 20, 2, 1]),
                ({'seconds': 10, 'back_records': 9}, [40, 30, 20, 2, 1]),
                # The window is wider than back_records asks for
                ({'seconds': 25, 'back_records': 1}, [20, 2, 1]),
                # Exactly back_records when the window holds none
                ({'seconds': 0.5, 'back_records': 4}, [30, 20, 2, 1]),
                # seconds 0 sends back_records, if any; -1 the latest
                ({'seconds': 0}, []),
                ({'seconds': 0, 'back_records': 2}, [2, 1]),
                ({'seconds': -1}, [1]),
                ({'seconds': -1, 'back_records': 3}, [20, 2, 1]),
            ]
            for spec, expected in cases:
                with self.subTest(spec=spec):
                    self.assertEqual(await first_reply(spec), expected)

        asyncio.new_event_loop().run_until_complete(run_test())
        time.sleep(1)

    ############################
    def test_cache_list_values(self):
        """A list-valued field caches each element: (timestamp, value) pairs
        as given, and bare values with the record's timestamp (#795)."""
        cache = RecordCache()
        cache.cache_record({'timestamp': 100,
                            'fields': {'scalars': [1, 2, 3],
                                       'pairs': [(90, 'a'), (95, 'b')],
                                       'mixed': [(90, 'a'), 'b']}})
        self.assertEqual(cache.data['scalars'], [(100, 1), (100, 2), (100, 3)])
        self.assertEqual(cache.data['pairs'], [(90, 'a'), (95, 'b')])
        self.assertEqual(cache.data['mixed'], [(90, 'a'), (100, 'b')])

    ############################
    def test_status_fields_trimmed_on_arrival(self):
        """status:* fields keep only their latest few values; others keep
        everything until cleanup() trims them (#814)."""
        cache = RecordCache()
        count = STATUS_FIELD_MAX_RECORDS * 3
        for i in range(count):
            cache.cache_record({'timestamp': 1000 + i,
                                'fields': {'status:logger_status': {'n': i},
                                           'status:activity:gyr1': {'records': i},
                                           'S330Speed': i}})
        for field in ('status:logger_status', 'status:activity:gyr1'):
            kept = cache.data[field]
            self.assertEqual(len(kept), STATUS_FIELD_MAX_RECORDS)
            self.assertEqual(kept[0][0], 1000 + count - STATUS_FIELD_MAX_RECORDS)
            self.assertEqual(kept[-1][0], 1000 + count - 1)
        self.assertEqual(len(cache.data['S330Speed']), count)

    ############################
    def test_list_of_status_values_trimmed(self):
        """A list of values for a status:* field is trimmed too."""
        cache = RecordCache()
        values = [(1000 + i, i) for i in range(STATUS_FIELD_MAX_RECORDS + 5)]
        cache.cache_record({'fields': {'status:file_update': values}})
        self.assertEqual(cache.data['status:file_update'],
                         values[-STATUS_FIELD_MAX_RECORDS:])

    ############################
    def test_latest_status_still_served(self):
        """A seconds -1 subscriber still gets the latest status:* value."""
        WEBSOCKET_PORT = 8776
        cds = CachedDataServer(port=WEBSOCKET_PORT)
        for i in range(STATUS_FIELD_MAX_RECORDS * 2):
            cds.cache_record({'timestamp': 1000 + i,
                              'fields': {'status:cruise_mode': {'mode': i}}})

        async def run_test():
            await asyncio.sleep(0.1)
            async with websockets.connect('ws://localhost:%d' % WEBSOCKET_PORT) as ws:
                await ws.send(json.dumps({
                    'type': 'subscribe', 'interval': 0.2,
                    'fields': {'status:cruise_mode': {'seconds': -1}}}))
                await ws.recv()
                await ws.send(json.dumps({'type': 'ready'}))
                data = json.loads(await ws.recv())['data']
                self.assertEqual(data['status:cruise_mode'],
                                 [[1000 + STATUS_FIELD_MAX_RECORDS * 2 - 1,
                                   {'mode': STATUS_FIELD_MAX_RECORDS * 2 - 1}]])

        asyncio.new_event_loop().run_until_complete(run_test())
        time.sleep(1)

    ############################
    def test_disk_cache(self):
        WEBSOCKET_PORT = 8770
        tmpdir = tempfile.TemporaryDirectory()
        disk_cache = tmpdir.name + '/disk_cache'
        cds = CachedDataServer(port=WEBSOCKET_PORT, disk_cache=disk_cache)
        cds.cache_record({'fields': {'field_1': 'value_11a',
                                     'field_2': 'value_21a',
                                     'field_3': 'value_31a'}})

        # We call this in ensure_future, below
        async def run_test():
            await asyncio.sleep(0.15)
            async with websockets.connect('ws://localhost:%d' % WEBSOCKET_PORT) as ws:
                #####
                to_send = {'type': 'fields'}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got fields result: %s', result)
                response = json.loads(result)
                self.assertEqual(response.get('data'),
                                 ['field_1', 'field_2', 'field_3'])
                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'field_1': 'value_12a',
                                               'field_2': 'value_22a'}}}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'subscribe', 'interval': 0.2,
                           'fields': {'field_1': {'seconds': 1555507118},
                                      'field_2': {'seconds': 0},
                                      'field_3': {'seconds': -1}}}
                await ws.send(json.dumps(to_send))
                result = await ws.recv()
                logging.info('got subscribe result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 1 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 2)
                self.assertEqual(len(response['data']['field_1']), 2)
                self.assertEqual(response['data']['field_1'][0][1], 'value_11a')
                self.assertEqual(response['data']['field_1'][1][1], 'value_12a')
                self.assertEqual(len(response['data']['field_3']), 1)
                self.assertEqual(response['data']['field_3'][0][1], 'value_31a')

                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'field_1': 'value_13a',
                                               'field_2': 'value_23a'}}}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 2 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 2)
                self.assertEqual(len(response['data']['field_1']), 1)
                self.assertEqual(response['data']['field_1'][0][1], 'value_13a')
                self.assertEqual(len(response['data']['field_2']), 1)
                self.assertEqual(response['data']['field_2'][0][1], 'value_23a')

                #####
                to_send = {'type': 'publish',
                           'data': {'timestamp': time.time(),
                                    'fields': {'field_3': 'value_33a'}}}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got publish result: %s', result)

                #####
                to_send = {'type': 'ready'}
                await ws.send(json.dumps(to_send))
                await asyncio.sleep(0.1)
                result = await ws.recv()
                logging.info('got ready 3 result: %s', result)

                response = json.loads(result)
                self.assertEqual(len(response['data']), 1)
                self.assertEqual(len(response['data']['field_3']), 1)
                self.assertEqual(response['data']['field_3'][0][1], 'value_33a')

        asyncio.new_event_loop().run_until_complete(run_test())
        time.sleep(1)

    ############################
    @unittest.skipUnless(_WEBSOCKETS_HAS_HTTP11, 'requires websockets >= 12')
    def test_http_get(self):
        WEBSOCKET_PORT = 8771
        cds = CachedDataServer(port=WEBSOCKET_PORT)

        ts = time.time()
        cds.cache_record({'timestamp': ts,
                          'fields': {'http_field_1': 'value_1',
                                     'http_field_2': 42.0}})
        time.sleep(0.1)  # allow server thread to start

        base = 'http://localhost:%d' % WEBSOCKET_PORT

        # GET /fields — returns sorted list of all cached field names
        with urllib.request.urlopen(base + '/fields') as resp:
            data = json.loads(resp.read())
        self.assertEqual(data['fields'], ['http_field_1', 'http_field_2'])

        # GET /latest/<field> — returns timestamp and value for a single field
        with urllib.request.urlopen(base + '/latest/http_field_1') as resp:
            data = json.loads(resp.read())
        self.assertIsNotNone(data['http_field_1'])
        self.assertEqual(data['http_field_1']['value'], 'value_1')
        self.assertAlmostEqual(data['http_field_1']['timestamp'], ts, places=1)

        # GET /latest/<field1>,<field2> — returns values for multiple fields
        with urllib.request.urlopen(base + '/latest/http_field_1,http_field_2') as resp:
            data = json.loads(resp.read())
        self.assertEqual(data['http_field_1']['value'], 'value_1')
        self.assertEqual(data['http_field_2']['value'], 42.0)

        # GET /latest/<unknown> — returns null for fields not in cache
        with urllib.request.urlopen(base + '/latest/no_such_field') as resp:
            data = json.loads(resp.read())
        self.assertIsNone(data['no_such_field'])

        # Unknown path — returns 400 Bad Request
        try:
            urllib.request.urlopen(base + '/unknown')
            self.fail('Expected HTTPError for unrecognised path')
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)

        time.sleep(1)

    ############################
    def test_proxied_connection_cannot_publish(self):
        # A connection marked by a proxy with X-OpenRVDAS-Proxied (as the
        # nginx /cds-ws location is) can read but not publish (#748).
        WEBSOCKET_PORT = 8773
        cds = CachedDataServer(port=WEBSOCKET_PORT)
        cds.cache_record({'fields': {'proxy_field': 'original'}})
        url = 'ws://localhost:%d' % WEBSOCKET_PORT

        # The client argument for extra handshake headers was renamed in
        # websockets 14.
        major = int(websockets.version.version.split('.')[0])
        header_kwarg = 'additional_headers' if major >= 14 else 'extra_headers'
        proxied = {header_kwarg: {'X-OpenRVDAS-Proxied': '1'}}

        async def publish(ws, value):
            await ws.send(json.dumps({'type': 'publish',
                                      'data': {'timestamp': time.time(),
                                               'fields': {'proxy_field': value}}}))
            return json.loads(await ws.recv())

        async def run_test():
            await asyncio.sleep(0.05)
            async with websockets.connect(url, **proxied) as ws:
                # Reading still works
                await ws.send(json.dumps({'type': 'fields'}))
                self.assertIn('proxy_field', json.loads(await ws.recv())['data'])

                response = await publish(ws, 'from proxy')
                self.assertEqual(response['status'], 403)

            # A direct connection can still publish
            async with websockets.connect(url) as ws:
                response = await publish(ws, 'direct')
                self.assertEqual(response['status'], 200)

        with self.assertLogs(level='WARNING') as logs:
            asyncio.new_event_loop().run_until_complete(run_test())
        self.assertTrue(any('Refused publish' in line for line in logs.output))

        values = [value for _, value in cds.cache.data['proxy_field']]
        self.assertEqual(values, ['original', 'direct'])
        time.sleep(1)

    ############################
    def test_host_localhost(self):
        # With host='localhost', the server listens only on loopback addresses.
        WEBSOCKET_PORT = 8774
        cds = CachedDataServer(port=WEBSOCKET_PORT, host='localhost')
        cds.cache_record({'fields': {'local_field': 'value'}})

        async def run_test():
            await asyncio.sleep(0.05)
            async with websockets.connect('ws://localhost:%d' % WEBSOCKET_PORT) as ws:
                await ws.send(json.dumps({'type': 'fields'}))
                self.assertEqual(json.loads(await ws.recv())['data'], ['local_field'])

        asyncio.new_event_loop().run_until_complete(run_test())

        addresses = [sock.getsockname()[0] for sock in cds.websocket_server.sockets]
        self.assertTrue(addresses)
        self.assertTrue(all(address in ('127.0.0.1', '::1') for address in addresses),
                        addresses)
        time.sleep(1)


############################
if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('-v', '--verbosity', dest='verbosity',
                        default=0, action='count',
                        help='Increase output verbosity')
    args = parser.parse_args()

    LOGGING_FORMAT = '%(asctime)-15s %(message)s'
    logging.basicConfig(format=LOGGING_FORMAT)

    LOG_LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}
    args.verbosity = min(args.verbosity, max(LOG_LEVELS))
    logging.getLogger().setLevel(LOG_LEVELS[args.verbosity])
    unittest.main(warnings='ignore')
