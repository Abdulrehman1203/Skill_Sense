"""Reusable backend verification settings: manage.py test --settings=...test_settings.

Real Redis fixtures opt in through TEST_REDIS_URL; it never selects the default
broker. Set credentials before importing settings so dotenv cannot load live keys.
"""
import os
from .testing import network_guard

# Protect imports during django.setup as well as test bodies. The settings
# module lives for the test process; child interpreters get the runner guard.
_network_guard = network_guard()
_network_guard.__enter__()

for _name in ('GEMINI_API_KEY', 'RETELL_API_KEY', 'CLERK_SECRET_KEY'):
    os.environ[_name] = 'test-only-' + _name.lower()
for _name in ('CLERK_WEBHOOK_SECRET', 'RETELL_WEBHOOK_SECRET', 'AWS_ACCESS_KEY_ID',
              'AWS_SECRET_ACCESS_KEY', 'EMAIL_HOST_PASSWORD', 'SMTP_KEY'):
    os.environ[_name] = ''
os.environ['STORAGE_BACKEND'] = 'local'
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
# celery.contrib.testing.worker otherwise accepts an independent broker override.
for _name in ('TEST_BROKER', 'CELERY_BROKER_URL', 'CELERY_BROKER_READ_URL',
              'CELERY_BROKER_WRITE_URL', 'CELERY_RESULT_BACKEND'):
    os.environ.pop(_name, None)

# Base configuration still validates six separate endpoints; runner uses memory.
for _role, _port in zip(('BROKER','RESULT','CACHE','CHANNEL','GUARD','PAYLOAD'), range(6380,6386)):
    os.environ[_role + '_REDIS_URL'] = 'redis://127.0.0.1:' + str(_port) + '/0'
for _alias in ('REDIS_URL','INTERVIEW_ANALYSIS_REDIS_URL','INTERVIEW_ANALYSIS_PAYLOAD_REDIS_URL'):
    os.environ.pop(_alias, None)

from .settings import *  # noqa: E402,F403

# dotenv may have reintroduced these; Celery reads them ahead of app.conf.
for _name in ('TEST_BROKER', 'CELERY_BROKER_URL', 'CELERY_BROKER_READ_URL',
              'CELERY_BROKER_WRITE_URL', 'CELERY_RESULT_BACKEND'):
    os.environ.pop(_name, None)

CELERY_BROKER_URL = CELERY_BROKER_READ_URL = CELERY_BROKER_WRITE_URL = 'memory://'
CELERY_BROKER_TRANSPORT = 'memory'
CELERY_BROKER_TRANSPORT_OPTIONS = {}
CELERY_RESULT_BACKEND = 'cache+memory://'
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}
TEST_RUNNER = 'ai_interview_recruitment.testing.IsolatedTestRunner'
