"""Run in a NEW web process; fail before any prohibited framework can import."""
import importlib.abc
import os
import sys

PROHIBITED = {'torch', 'mediapipe', 'ultralytics', 'onnxruntime', 'sentence_transformers'}


class NoWorkerFrameworks(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in PROHIBITED:
            raise AssertionError('Web attempted worker framework import: ' + fullname)


sys.meta_path.insert(0, NoWorkerFrameworks())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ai_interview_recruitment.container_settings')
from ai_interview_recruitment.asgi import application  # noqa: E402,F401
from django.test import Client  # noqa: E402

client = Client()
assert client.get('/api/health/', HTTP_HOST='localhost').status_code == 200
assert client.get('/api/health/ready/', HTTP_HOST='localhost').status_code in (200, 503)
assert client.get('/api/users/me/', HTTP_HOST='localhost').status_code == 401
assert not PROHIBITED.intersection(name.split('.')[0] for name in sys.modules)
print('PASS: fresh ASGI initialization and HTTP routing load no worker frameworks')
