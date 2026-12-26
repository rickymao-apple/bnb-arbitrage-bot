"""Worker, network isolation and market-data regressions."""
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backend.app import create_app
from backend.database import Database


class MonitorTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'config.ini'
        self.path.write_text('[trading]\nmin_funding_rate=0.03\n')
        self.app = self.make_app()
        self.engine = self.app.extensions['engine']
        self.client = self.app.test_client()
        self.headers = {'Authorization': 'Bearer unit'}
        self.marks = [dict(symbol='AAAUSDT', lastFundingRate='0.001',
                           markPrice='0.0000123', nextFundingTime=1800000000000)]
        self.spots = [dict(symbol='AAAUSDT', price='0.000012')]
        self.intervals = [dict(symbol='AAAUSDT', fundingIntervalHours=4)]
        self.bind_market()

    def make_app(self):
        app = create_app(self.path, access_token='unit')
        self.addCleanup(app.extensions['database'].engine.dispose)
        self.addCleanup(app.extensions['engine'].stop)
        return app

    def bind_market(self):
        client = self.engine.client
        def futures(method, path):
            return self.marks if path.endswith('premiumIndex') else self.intervals
        for obj, name, kwargs in [(client, '_symbols', dict(return_value={'AAAUSDT','BBBUSDT'})),
                                   (client, '_spot', dict(side_effect=lambda path: self.spots)),
                                   (client.futures_client, '_request', dict(side_effect=futures))]:
            mock = patch.object(obj, name, **kwargs)
            mock.start()
            self.addCleanup(mock.stop)

    def get(self, path='opportunities'):
        return self.client.get('/api/' + path, headers=self.headers)

    def post(self, path, **kwargs):
        return self.client.post('/api/' + path, headers=self.headers, json=kwargs)

    def test_snapshot_requires_auth_and_never_fetches_market_data(self):
        self.assertEqual(self.client.get('/api/opportunities/latest').status_code, 401)
        self.assertIsNone(self.get('opportunities/latest').json['last_scan'])
        self.assertEqual(self.get().status_code, 200)
        with patch.object(self.engine.client, 'scan_opportunities_sync') as scan:
            for _ in range(3):
                data = self.get('opportunities/latest').json
                self.assertEqual(data['data'][0]['spot_price'], 0.000012)
                self.assertEqual(data['min_rate'], 0.03)
            scan.assert_not_called()
        self.assertEqual(len(self.get('opportunities/history').json['data']), 1)

    def test_network_isolation_and_settlement_fields(self):
        self.get()
        history = self.get('opportunities/history').json['data']
        self.assertEqual(history[0]['network'], 'testnet')
        self.assertEqual(history[0]['funding_interval_hours'], 4)
        self.assertTrue(history[0]['next_funding_time'].endswith('+00:00'))
        session = self.get('status').json['data']['session_id']
        self.assertEqual(self.post('credentials', testnet=False).status_code, 200)
        self.assertNotEqual(session, self.get('status').json['data']['session_id'])
        self.assertEqual(self.get('opportunities/latest').json['data'], [])
        self.assertEqual(self.get('opportunities/history').json['data'], [])
        self.bind_market()
        self.get()
        self.assertEqual([x['network'] for x in self.get('opportunities/history').json['data']], ['mainnet'])
        self.post('credentials', testnet=True)
        self.assertEqual(self.get('opportunities/history').json['data'], history)

    def test_pre_migration_history_is_retained_and_not_attributed(self):
        path = self.path.parent / 'v1.db'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE opportunities (id INTEGER PRIMARY KEY, symbol TEXT, spot_price FLOAT,'
                       ' futures_price FLOAT, funding_rate FLOAT, annualized_rate FLOAT, premium FLOAT,'
                       ' spread FLOAT, confidence FLOAT, timestamp DATETIME)')
            db.execute("INSERT INTO opportunities (symbol,timestamp) VALUES ('OLD',datetime('now'))")
        for _ in range(2):
            legacy = Database(str(path))
            self.addCleanup(legacy.engine.dispose)
            self.assertEqual(legacy.get_recent_opportunities()[0]['network'], 'unknown')
            for testnet in (True, False):
                self.assertEqual(legacy.get_recent_opportunities(testnet=testnet), [])

    def test_malformed_rows_do_not_erase_good_quotes(self):
        self.marks.extend([self.marks[0] | {'lastFundingRate': ''},
                           self.marks[0] | {'nextFundingTime': 'bad'}, None,
                           self.marks[0] | {'symbol': 'BBBUSDT'}])
        self.spots.append(dict(symbol='BBBUSDT', price='nan'))
        result = self.get()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json['count'], 1)
        self.assertEqual(result.json['skipped_rows'], 4)
        self.assertEqual(self.get('opportunities/latest').json['skipped_rows'], 4)

    def test_bad_interval_and_failure_keep_last_known_time(self):
        self.get()
        before = self.get('opportunities/latest').json
        self.intervals[0]['fundingIntervalHours'] = ''
        self.assertEqual(self.get().status_code, 502)
        after = self.get('opportunities/latest').json
        self.assertTrue(after['last_error'])
        self.assertEqual(after['last_scan'], before['last_scan'])
        self.assertEqual(after['data'], before['data'])

    def test_unavailable_provider_is_not_an_empty_success(self):
        self.marks = {'code': 0, 'msg': 'unavailable'}
        self.assertEqual(self.get().status_code, 502)
        self.assertIsNone(self.get('opportunities/latest').json['last_scan'])

    def test_rate_precedence_and_restore_saved_rate(self):
        self.post('strategy', min_funding_rate=0.04)
        with patch.dict(os.environ, {'MIN_FUNDING_RATE':'0.09'}):
            c = self.make_app().test_client()
            data = c.get('/api/strategy', headers=self.headers).json
            self.assertEqual(data['data']['min_funding_rate'], 0.09)
            self.assertIn('min_funding_rate', data['environment_fields'])
            self.assertEqual(c.post('/api/strategy', headers=self.headers,
                                    json={'min_funding_rate':0.07}).status_code, 409)
            self.assertEqual(c.post('/api/strategy', headers=self.headers,
                                    json={'max_positions':3}).status_code, 200)
        strategy = self.make_app().extensions['engine'].strategy
        self.assertEqual(strategy.min_funding_rate, 0.04)
        self.assertEqual(strategy.max_positions, 3)
