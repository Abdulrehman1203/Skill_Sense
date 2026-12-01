"""Local test infrastructure; not imported by application processes."""
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from functools import partial
import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import traceback
import unittest
from unittest.mock import patch
from uuid import uuid4
from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.test.runner import DiscoverRunner


def reload_celery():
    from .celery import app
    from kombu import pools
    # Closing a registered pool without removing it leaves a closed resource
    # under the same connection hash on the next override.
    pools.reset()
    app._pool = None
    app.__dict__.pop('amqp', None)
    app._backend_cache = None
    app._local.backend = None
    app.config_from_object('django.conf:settings', namespace='CELERY', force=True)


@contextmanager
def celery_settings(**values):
    """Restore settings, runtime changes, caches and current/default app on exit."""
    from celery import _state
    from .celery import app
    previous = deepcopy(dict(app.conf.changes))
    current, default = getattr(_state._tls, 'current_app', None), _state.default_app
    join_will_block = _state.task_join_will_block()
    try:
        with override_settings(**values):
            reload_celery()
            yield app
    finally:
        reload_celery()
        app.conf.changes.clear()
        app.conf.changes.update(previous)
        _state._set_current_app(current)
        _state.set_default_app(default)
        _state._set_task_join_will_block(join_will_block)


def redis_url(test):
    """Explicit opt-in; unavailable requested Redis fails instead of skipping."""
    url = os.environ.get('TEST_REDIS_URL')
    if not url:
        test.skipTest('Requires TEST_REDIS_URL pointing to local Redis; unique test keys/queues only.')
    from urllib.parse import urlsplit
    parsed = urlsplit(url)
    if parsed.scheme not in ('redis', 'rediss') or parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('TEST_REDIS_URL must select a local Redis service')
    from redis import Redis
    with Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1) as client:
        client.ping()
    return url


@contextmanager
def redis_broker(test, queue):
    url = redis_url(test)
    with celery_settings(
        CELERY_BROKER_URL=url, CELERY_BROKER_READ_URL=url, CELERY_BROKER_WRITE_URL=url,
        CELERY_BROKER_TRANSPORT='interview_system.vision_transport:Transport',
        CELERY_BROKER_TRANSPORT_OPTIONS={'global_keyprefix': queue + ':broker:',
                                      'socket_timeout': 1, 'socket_connect_timeout': 1},
        CELERY_RESULT_BACKEND='cache+memory://', CELERY_TASK_ALWAYS_EAGER=False,
        CELERY_TASK_DEFAULT_QUEUE=queue, CELERY_TASK_DEFAULT_EXCHANGE=queue,
        CELERY_TASK_DEFAULT_ROUTING_KEY=queue, CELERY_TASK_QUEUES=None,
        CELERY_TASK_ROUTES={}, CELERY_WORKER_ENABLE_REMOTE_CONTROL=False,
    ) as app:
        try:
            for connection_factory in (app.connection_for_read, app.connection_for_write):
                with connection_factory() as connection:
                    if connection.transport.driver_type != 'redis':
                        raise RuntimeError('Opt-in Redis publisher and worker must use Redis transport')
            if app.conf.broker_read_url != url or app.conf.broker_write_url != url:
                raise RuntimeError('Opt-in Redis publisher and worker must use TEST_REDIS_URL')
            yield app
        finally:
            from redis import Redis
            with Redis.from_url(url, socket_timeout=1) as client:
                keys = list(client.scan_iter(match=queue + ':broker:*'))
                if keys:
                    client.delete(*keys)


@contextmanager
def network_guard():
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex
    def check(address):
        if isinstance(address, tuple):
            host = address[0]
            try:
                local = host == 'localhost' or ipaddress.ip_address(host).is_loopback
            except ValueError:
                local = False
            if not local:
                raise OSError('External network blocked by isolated test runner')
    def guarded_connect(sock, address):
        check(address)
        return connect(sock, address)
    def guarded_connect_ex(sock, address):
        check(address)
        return connect_ex(sock, address)
    with patch.object(socket.socket, 'connect', guarded_connect), patch.object(socket.socket, 'connect_ex', guarded_connect_ex):
        yield


def clear_local_caches():
    from celery.backends.cache import _DUMMY_CLIENT_CACHE
    from django.core.cache import caches
    from django.core.cache.backends.locmem import LocMemCache
    for cache in caches.all():
        if isinstance(cache, LocMemCache):
            cache.clear()
    # Celery's cache+memory client shares this cache across backend instances.
    # Resetting app.backend alone does not discard completed task results.
    _DUMMY_CLIENT_CACHE.clear()


class RecordedResult(unittest.TextTestResult):
    def __init__(self, *args, checkpoint=None, isolate=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.checkpoint = checkpoint
        self.durations = {}
        self.outcomes = {}
        self.problem_details = {}
        self.isolate = isolate
    def startTest(self, test):
        self.started = time.monotonic()
        super().startTest(test)
        if self.isolate:
            self.test_resources = ExitStack()
            media = self.test_resources.enter_context(tempfile.TemporaryDirectory(dir=settings.MEDIA_ROOT))
            self.test_resources.enter_context(celery_settings(MEDIA_ROOT=media))
            clear_local_caches()
    def stopTest(self, test):
        if self.isolate:
            try:
                from kombu.transport.memory import Channel, Transport
                clear_local_caches()
                # Only the process-local test broker; never purge Redis queues.
                Channel.queues.clear()
                Transport.global_state.clear()
            except Exception:
                self.addError(test, sys.exc_info())
            finally:
                try:
                    self.test_resources.close()
                except Exception:
                    self.addError(test, sys.exc_info())
        self.durations[test.id()] = round(time.monotonic() - self.started, 3)
        super().stopTest(test)
        if self.checkpoint:
            self.checkpoint(self)
    def addFailure(self, test, err):
        self.outcomes[test.id()] = 'failed'
        self.problem_details[test.id()] = self._exc_info_to_string(err, test)
        super().addFailure(test, err)
    def addError(self, test, err):
        self.outcomes[test.id()] = 'error'
        self.problem_details[test.id()] = self._exc_info_to_string(err, test)
        super().addError(test, err)
    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.outcomes[test.id()] = 'failed' if issubclass(err[0], test.failureException) else 'error'
            self.problem_details[test.id()] = self._exc_info_to_string(err, test)
        super().addSubTest(test, subtest, err)
    def _exc_info_to_string(self, err, test):
        # Locations and exception class are useful without logging private payloads.
        frames = traceback.extract_tb(err[2])
        return '\n'.join(f'{f.filename}:{f.lineno} in {f.name}' for f in frames) + '\n' + err[0].__name__


def test_ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_ids(test)
        else:
            yield test.id()


class IsolatedTestRunner(DiscoverRunner):
    """Disposable PostgreSQL/media, memory tasks/cache, opt-in Redis fixtures."""
    def setup_test_environment(self, **kwargs):
        self.resources = ExitStack()
        self.run_id = 'backend-test-' + uuid4().hex
        try:
            guard = str(Path(settings.BASE_DIR) / 'verification' / 'isolated_site')
            self.resources.enter_context(patch.dict(os.environ, {
                'BACKEND_TEST_NETWORK_GUARD': '1',
                'PYTHONPATH': os.pathsep.join((guard, str(settings.BASE_DIR), os.environ.get('PYTHONPATH', ''))),
                'GEMINI_API_KEY': 'test-only-gemini-key', 'RETELL_API_KEY': 'test-only-retell-key',
                'CLERK_SECRET_KEY': 'test-only-clerk-key',
                'CLERK_WEBHOOK_SECRET': '', 'RETELL_WEBHOOK_SECRET': '',
                'AWS_ACCESS_KEY_ID': '', 'AWS_SECRET_ACCESS_KEY': '', 'EMAIL_HOST_PASSWORD': '',
                'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1',
                'INTERVIEW_ANALYSIS_CONTRACT_EXPORT_DIR': '',
            }))
            for name in ('TEST_BROKER', 'CELERY_BROKER_URL', 'CELERY_BROKER_READ_URL',
                         'CELERY_BROKER_WRITE_URL', 'CELERY_RESULT_BACKEND'):
                os.environ.pop(name, None)
            resource_root = Path(settings.BASE_DIR) / 'verification' / 'tmp'
            resource_root.mkdir(parents=True, exist_ok=True)
            media = self.resources.enter_context(tempfile.TemporaryDirectory(prefix=self.run_id, dir=resource_root))
            # django.setup may already have cached ConnectionHandler settings.
            # Mutate the actual connection's TEST config, never override DATABASES.
            self.test_databases = {}
            for alias in connections:
                config = connections[alias].settings_dict
                previous = deepcopy(config['TEST'])
                self.resources.callback(config.__setitem__, 'TEST', previous)
                name = 'test_' + self.run_id.replace('-', '_') + '_' + alias
                config['TEST'] = {**previous, 'NAME': name}
                self.test_databases[alias] = name
            queue = self.run_id + ':general'
            self.resources.enter_context(celery_settings(
                MEDIA_ROOT=media,
                STORAGES={'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                          'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}},
                CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': self.run_id}},
                CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
                INTERVIEW_ANALYSIS_REDIS_PREFIX=self.run_id + ':guard',
                INTERVIEW_ANALYSIS_CHANNEL_PREFIX=self.run_id + ':channels',
                INTERVIEW_ANALYSIS_PAYLOAD_PREFIX=self.run_id + ':payload',
                INTERVIEW_ANALYSIS_VISION_QUEUE=self.run_id + ':vision',
                INTERVIEW_ANALYSIS_VISION_ENABLED=False,
                CELERY_BROKER_URL='memory://', CELERY_BROKER_READ_URL='memory://',
                CELERY_BROKER_WRITE_URL='memory://', CELERY_BROKER_TRANSPORT='memory',
                CELERY_BROKER_TRANSPORT_OPTIONS={}, CELERY_RESULT_BACKEND='cache+memory://',
                CELERY_TASK_DEFAULT_QUEUE=queue, CELERY_TASK_DEFAULT_EXCHANGE=queue,
                CELERY_TASK_DEFAULT_ROUTING_KEY=queue, CELERY_TASK_QUEUES=None,
                CELERY_TASK_ROUTES={'interview_system.tasks.vision.process_frame': {'queue': self.run_id + ':vision'}},
                CELERY_TASK_ALWAYS_EAGER=False, CELERY_WORKER_ENABLE_REMOTE_CONTROL=False,
                EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
                GEMINI_API_KEY='test-only-gemini-key', RETELL_API_KEY='test-only-retell-key',
                CLERK_SECRET_KEY='test-only-clerk-key',
                CLERK_WEBHOOK_SECRET='', RETELL_WEBHOOK_SECRET='',
            ))
            self.resources.enter_context(network_guard())
            from .celery import app
            with app.connection_for_write() as connection:
                if connection.transport.driver_type != 'memory' or app.conf.result_backend != 'cache+memory://':
                    raise RuntimeError('Ordinary tests require memory broker and results')
            super().setup_test_environment(**kwargs)
        except BaseException:
            self.resources.close()
            raise

    def get_resultclass(self):
        return partial(RecordedResult, checkpoint=self.write_report, isolate=True)

    def setup_databases(self, **kwargs):
        for alias, name in self.test_databases.items():
            if connections[alias].settings_dict['TEST']['NAME'] != name:
                raise RuntimeError('Disposable test database configuration changed before setup')
        old_config = super().setup_databases(**kwargs)
        for alias in kwargs.get('aliases', self.test_databases):
            if connections[alias].settings_dict['NAME'] != self.test_databases[alias]:
                raise RuntimeError('Active connection is not the owned disposable test database')
        return old_config

    def run_suite(self, suite, **kwargs):
        self.discovered_ids = list(test_ids(suite))
        self.used_aliases = set(getattr(suite, 'used_aliases', ()))
        self.suite_started = time.monotonic()
        result = super().run_suite(suite, **kwargs)
        report = self.write_report(result)
        print('BACKEND_TEST_RESULT ' + json.dumps({k: v for k, v in report.items() if k != 'tests'}))
        return result

    def write_report(self, result):
        ids = self.discovered_ids
        errors = {test.id(): detail for test, detail in result.errors}
        skipped = {test.id(): reason for test, reason in result.skipped}
        expected = {test.id() for test, _ in result.expectedFailures}
        unexpected = {test.id() for test in result.unexpectedSuccesses}
        records = []
        for name in ids:
            status = (result.outcomes[name] if name in result.outcomes else 'skipped' if name in skipped
                      else 'expected_failure' if name in expected else 'unexpected_success' if name in unexpected
                      else 'passed' if name in result.durations else 'unrun')
            records.append({'id': name, 'status': status, 'seconds': result.durations.get(name),
                            **({'reason': skipped[name]} if name in skipped else {}),
                            **({'traceback': result.problem_details[name]} if name in result.problem_details else {})})
        report = {'discovered': len(ids), 'executed': result.testsRun,
                  'counts': {status: sum(row['status'] == status for row in records) for status in
                             ('passed', 'failed', 'error', 'skipped', 'expected_failure', 'unexpected_success', 'unrun')},
                  'seconds': round(time.monotonic() - self.suite_started, 3), 'tests': records,
                  'suite_errors': [{'id': name, 'traceback': detail} for name, detail in errors.items() if name not in ids],
                  'redis_enabled': bool(os.environ.get('TEST_REDIS_URL')),
                  'evidence': 'Synthetic provider/model boundaries; outbound network blocked; opt-in local Redis; worker execution mode is recorded by each integration case',
                  'run_id': self.run_id}
        report['test_databases'] = {alias: self.test_databases[alias] for alias in self.used_aliases}
        output = os.environ.get('BACKEND_TEST_REPORT')
        if output:
            Path(output).write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        return report

    def teardown_test_environment(self, **kwargs):
        try:
            super().teardown_test_environment(**kwargs)
        finally:
            self.resources.close()

    def run_tests(self, *args, **kwargs):
        try:
            return super().run_tests(*args, **kwargs)
        finally:
            # DiscoverRunner does not tear down the environment if discovery or
            # database setup raises. ExitStack.close is safe after normal teardown.
            if hasattr(self, 'resources'):
                self.resources.close()
