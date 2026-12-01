"""Operator smoke for a CLEAN disposable Compose project; no provider calls.

Creates synthetic session rows and uses the real one-use ticket issuer locally.
This verifies ticket-authenticated proxy upgrade, not external Clerk issuance.
"""
import asyncio
import json
import os
import secrets
import socket
import time
from urllib.error import HTTPError
from urllib.request import urlopen

import django
django.setup()
from django.conf import settings
from django.utils import timezone
from interview_system.models import (Application, CandidateProfile, Interview,
    InterviewSession, Job, RecruiterProfile, Resume, User)
from interview_system.socket_auth import issue_ticket
from interview_system.tasks.deployment import ping
from ai_interview_recruitment.celery import app as celery_app


def http_checks():
    for path, expected in (('/api/health/', 200), ('/api/health/ready/', 200),
                           ('/static/admin/css/base.css', 200), ('/media/resumes/private.pdf', 404)):
        try:
            with urlopen('http://nginx:8080' + path, timeout=15) as response:
                status = response.status
        except HTTPError as error:
            status = error.code
        assert status == expected, (path, status)
    print('PASS: nginx liveness/readiness/static/private-media HTTP checks')


async def websocket_checks(session_id, ticket):
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus, ConnectionClosed
    url = f'ws://nginx:8080/ws/analysis/{session_id}/?ticket={ticket}'
    origin = settings.INTERVIEW_ANALYSIS_WS_ALLOWED_ORIGINS[0]
    try:
        async with connect(url, origin='https://denied.example.invalid', proxy=None):
            raise AssertionError('Invalid origin accepted')
    except InvalidStatus as error:
        assert error.response.status_code == 403
    async with connect(url, origin=origin, compression=None, proxy=None) as ws:
        ready = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert ready['type'] == 'ready' and ready['max_message_bytes'] == 307200
        await ws.send(json.dumps({'type': 'ping'}))
        assert json.loads(await asyncio.wait_for(ws.recv(), 5))['type'] == 'pong'
        # Confirm actual wire cap through nginx, not just an HTTP body-size cap.
        await ws.send('x' * 307201)
        try:
            await asyncio.wait_for(ws.recv(), 5)
            raise AssertionError('Oversize message accepted')
        except ConnectionClosed:
            pass
    try:
        async with connect(url, origin=origin, proxy=None):
            raise AssertionError('Ticket replay accepted')
    except InvalidStatus as error:
        assert error.response.status_code == 403
    print('PASS: authenticated ticket upgrade, origin denial, replay denial and wire cap')


def main():
    if os.environ.get('ALLOW_DISPOSABLE_STACK_SMOKE') != '1':
        raise SystemExit('Set ALLOW_DISPOSABLE_STACK_SMOKE=1 only in a clean disposable Compose project.')
    http_checks()
    result = ping.apply_async(queue='celery')
    evidence = result.get(timeout=30)
    assert evidence['status'] == 'pong' and evidence['hostname'] != socket.gethostname()
    assert evidence['task_id'] == result.id
    print('WORKER_EVIDENCE ' + json.dumps(evidence))
    result.forget()
    queues = celery_app.control.inspect(timeout=5).active_queues() or {}
    general = {name: items for name, items in queues.items() if name.startswith('general@')}
    assert general, 'General worker did not answer subscription inspection'
    for name, items in general.items():
        assert {item['name'] for item in items} == {'celery'}
        print('WORKER_SUBSCRIPTION ' + name + ' celery')
    prefix = 'container-smoke-' + secrets.token_hex(8)
    users = []
    application = None
    try:
        candidate = User.objects.create(clerk_id=prefix + '-c', email=prefix + '-c@example.test', role='CANDIDATE')
        users.append(candidate)
        recruiter = User.objects.create(clerk_id=prefix + '-r', email=prefix + '-r@example.test', role='RECRUITER')
        users.append(recruiter)
        cp = CandidateProfile.objects.create(user=candidate)
        rp = RecruiterProfile.objects.create(user=recruiter)
        job = Job.objects.create(recruiter=rp, title=prefix, description='Synthetic smoke', requirements='Python',
                                 location='Remote', job_type='REMOTE', experience_level='ENTRY')
        resume = Resume.objects.create(candidate=cp, file=prefix + '.pdf')
        application = Application(candidate=cp, job=job, resume=resume, status='INTERVIEWED')
        # Avoid dispatching the screening workflow: only socket transport is under test.
        Application.objects.bulk_create([application])
        interview = Interview.objects.create(application=application, status='LIVE')
        session = InterviewSession.objects.create(interview=interview, started_at=timezone.now(), video_required=True)
        claims = {'sub': candidate.clerk_id, 'exp': int(time.time()) + 120, 'sid': prefix}
        ticket = issue_ticket(candidate.pk, session.pk, 'publisher', claims)['ticket']
        asyncio.run(websocket_checks(session.pk, ticket))
    finally:
        # Only synthetic rows created by this invocation; no keyspace-wide cleanup.
        if application is not None and application.pk:
            Application.objects.filter(pk=application.pk).delete()
        for user in users:
            user.delete()


if __name__ == '__main__':
    main()
