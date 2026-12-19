from email.message import Message
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error

from cloud_serial_runner import BatchPaused, SerialClient, retry_after


class FakeClock:
    def __init__(self):
        self.now = 1000

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeService:
    def __init__(self):
        self.events = []
        self.devices = []
        self.polls = []
        self.query_error = None
        self.challenge_loop = False
        self.usage = {'rom_count': 0, 'rom_limit': 2}

    def factory(self, token, device_id, api_base, exe, timeout):
        service = self
        service.devices.append(device_id)

        class Api:
            handshake_token = ''
            session_token = ''

            def handshake(self):
                service.events.append('handshake')
                self.handshake_token = 'authorized-handshake'

            def verify_token(self):
                service.events.append('verify')
                return {'usage': dict(service.usage)}

            def start_session(self):
                service.events.append('session')
                self.session_token = 'authorized-session'

            def auth_headers(self):
                return {}

            def query(self, catalog_id, source_db, combo, task_type):
                service.events.append('query')
                if service.challenge_loop:
                    for _ in range(18):
                        try:
                            return self._request('POST', '/client/query', headers={})
                        except RuntimeError as exc:
                            if 'HTTP 428:' not in str(exc):
                                raise
                if service.query_error:
                    raise service.query_error
                return {'status': 'queued', 'task_id': 'existing-remote-task'}

            def _request(self, method, path, headers):
                if method == 'POST':
                    service.events.append('query_http')
                    raise RuntimeError('POST /client/query -> HTTP 428: verification required')
                service.events.append('poll')
                return service.polls.pop(0) if service.polls else {'status': 'ready', 'payload': {'download_url': 'https://example.invalid/rom.zip'}}

        return Api()

    def helpers(self):
        return SimpleNamespace(core=SimpleNamespace(XRomApi=self.factory, DEFAULT_EXE=None), combo_from_row=lambda task: json.loads(task.get('combo_json', '{}')))


def task(identifier=1):
    return {'id': identifier, 'catalog_id': identifier, 'source_db': 'rom_data', 'task_type': 'rom', 'combo_json': '{}'}


class SerialClientTests(unittest.TestCase):
    def test_pause_does_not_log_session_or_device_values(self):
        with tempfile.TemporaryDirectory() as directory:
            service, clock = FakeService(), FakeClock()
            client = self.make(directory, service, clock)
            client.connect('valid-token', 'https://example.invalid', 20)
            values = [client.state[key] for key in ('session_token', 'handshake_token', 'device_id')]
            output = io.StringIO()
            with redirect_stdout(output), self.assertRaises(BatchPaused):
                client.pause('test_failure', RuntimeError(' '.join(values)))
            for value in values:
                self.assertNotIn(value, output.getvalue())

    def test_legacy_verification_loop_stops_after_one_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            service, clock = FakeService(), FakeClock()
            service.challenge_loop = True
            client = self.make(directory, service, clock)
            with self.assertRaises(BatchPaused):
                self.query(client)
            self.assertEqual(client.stop_reason, 'human_verification_required')
            self.assertEqual(service.events.count('query_http'), 2)
            self.assertNotIn('pending', client.state)

    def test_retry_after_http_date_is_honored(self):
        headers = Message()
        headers['Retry-After'] = 'Thu, 01 Jan 1970 00:30:00 GMT'
        error = RuntimeError('HTTP 429')
        error.__cause__ = urllib.error.HTTPError('https://example.invalid', 429, 'limited', headers, None)
        self.assertEqual(retry_after(error, 1000), 800)

    def make(self, directory, service, clock):
        return SerialClient(Path(directory), service.helpers(), clock=clock.time, monotonic=clock.time, sleep=clock.sleep)

    def query(self, client, row=None, timeout=120):
        return client.query_one(row or task(), 'valid-token', 'unused-random-task-identity', 'https://example.invalid', 20, timeout)

    def test_two_tasks_share_one_identity_and_session(self):
        with tempfile.TemporaryDirectory() as directory:
            service, clock = FakeService(), FakeClock()
            client = self.make(directory, service, clock)
            self.query(client, task(1))
            self.query(client, task(2))
            self.assertEqual(service.events.count('verify'), 1)
            self.assertEqual(service.events.count('session'), 1)
            self.assertEqual(service.events.count('query'), 2)
            self.assertEqual(len(service.devices), 1)
            self.assertGreaterEqual(clock.now, 1015)

    def test_pending_task_is_polled_without_resubmission_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            service, clock = FakeService(), FakeClock()
            service.polls = [{'status': 'running', 'poll_after': 2}]
            first = self.make(directory, service, clock)
            with self.assertRaises(BatchPaused):
                self.query(first, timeout=1)
            second = self.make(directory, service, clock)
            self.query(second)
            self.assertEqual(service.events.count('query'), 1)
            self.assertEqual(service.events.count('verify'), 1)
            self.assertEqual(len(set(service.devices)), 1)
            self.assertNotIn('pending', second.state)

    def test_rate_limit_obeys_retry_after_and_does_not_rotate_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            service, clock = FakeService(), FakeClock()
            headers = Message()
            headers['Retry-After'] = '1200'
            error = RuntimeError('POST /client/query -> HTTP 429: blocked')
            error.__cause__ = urllib.error.HTTPError('https://example.invalid', 429, 'limited', headers, None)
            service.query_error = error
            first = self.make(directory, service, clock)
            with self.assertRaises(BatchPaused):
                self.query(first)
            self.assertEqual(first.state['cooldown_until'], 2200)
            self.assertNotIn('pending', first.state)
            second = self.make(directory, service, clock)
            with self.assertRaises(BatchPaused):
                self.query(second)
            self.assertEqual(service.events.count('query'), 1)
            self.assertEqual(len(service.devices), 1)

    def test_unknown_submission_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as directory:
            service, clock = FakeService(), FakeClock()
            service.query_error = TimeoutError('response lost after submission')
            first = self.make(directory, service, clock)
            with self.assertRaises(BatchPaused):
                self.query(first)
            clock.now += 301
            second = self.make(directory, service, clock)
            with self.assertRaises(BatchPaused):
                self.query(second)
            self.assertEqual(second.stop_reason, 'submission_outcome_unknown')
            self.assertEqual(service.events.count('query'), 1)

    def test_quota_reached_stops_without_submitting(self):
        with tempfile.TemporaryDirectory() as directory:
            service, clock = FakeService(), FakeClock()
            service.usage = {'rom_count': 2, 'rom_limit': 2}
            client = self.make(directory, service, clock)
            with self.assertRaises(BatchPaused):
                self.query(client)
            self.assertEqual(client.stop_reason, 'account_quota_reached')
            self.assertNotIn('query', service.events)

    def test_completed_result_cache_avoids_duplicate_submission(self):
        with tempfile.TemporaryDirectory() as directory:
            service, clock = FakeService(), FakeClock()
            first = self.make(directory, service, clock)
            payload = self.query(first)
            second = self.make(directory, service, clock)
            self.assertEqual(payload, self.query(second))
            self.assertEqual(service.events.count('query'), 1)
            self.assertEqual(service.events.count('verify'), 1)


if __name__ == '__main__':
    unittest.main()
