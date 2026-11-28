"""Synthetic native admission contracts; no provider calls or candidate evidence."""
import asyncio
from datetime import timedelta
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Application, CandidateProfile, Interview, InterviewSession, Job, RecruiterProfile, Resume, SocketTicket, User
from .socket_auth import SocketAuthorizationError, issue_ticket, redeem_ticket
from .socket_security import SecureSocketEntry


@override_settings(ALLOWED_HOSTS=['localhost'], INTERVIEW_ANALYSIS_WS_ALLOWED_ORIGINS=['https://room.example.test'])
class NativeEntryTests(SimpleTestCase):
    def entry(self, headers, bounded=True):
        async def run():
            reached = []
            async def app(scope, receive, send):
                reached.append(scope)
            async def receive():
                return {'type': 'websocket.connect'}
            async def send(message):
                self.assertEqual(message['type'], 'websocket.close')
            await SecureSocketEntry(app)({'type': 'websocket',
                'path': '/ws/analysis/00000000-0000-0000-0000-000000000001/',
                'headers': [(b'host', b'localhost'), *headers],
                'query_string': b'ticket=' + b'A' * 43,
                'interview_analysis_bounded_input': bounded}, receive, send)
            return reached
        return asyncio.run(run())

    def test_explicit_native_admission_scrubs_credentials(self):
        scope = self.entry([(b'x-skillsense-transport', b'android')])[0]
        self.assertEqual(scope['interview_analysis_transport'], 'android')
        self.assertEqual(scope['query_string'], b'')
        self.assertEqual(scope['headers'], [(b'host', b'localhost')])

    def test_marker_does_not_relax_browser_origin_or_bounded_entry(self):
        for headers in [[], [(b'origin', b'https://evil.test')],
            [(b'origin', b'https://room.example.test'), (b'x-skillsense-transport', b'android')],
            [(b'x-skillsense-transport', b'android')] * 2]:
            self.assertFalse(self.entry(headers))
        self.assertFalse(self.entry([(b'x-skillsense-transport', b'android')], bounded=False))
        self.assertEqual(self.entry([(b'origin', b'https://room.example.test')])[0]['interview_analysis_transport'], 'browser')


class NativeTicketTests(TestCase):
    def setUp(self):
        self.candidate = User.objects.create(clerk_id='android-media-candidate', email='android-media@example.test', role='CANDIDATE')
        self.recruiter = User.objects.create(clerk_id='android-media-recruiter', email='android-media-hr@example.test', role='RECRUITER')
        candidate = CandidateProfile.objects.create(user=self.candidate)
        recruiter = RecruiterProfile.objects.create(user=self.recruiter, company_name='Synthetic')
        job = Job.objects.create(recruiter=recruiter, title='Synthetic', description='Synthetic', requirements='Python', location='Remote', job_type='REMOTE', experience_level='ENTRY')
        resume = Resume.objects.create(candidate=candidate, file='synthetic-only.pdf')
        application = Application(candidate=candidate, job=job, resume=resume, status='INTERVIEWED')
        Application.objects.bulk_create([application])
        interview = Interview.objects.create(application=application, status='LIVE')
        self.session = InterviewSession.objects.create(interview=interview, started_at=timezone.now(), video_required=True)

    def issue(self, user, purpose, transport='android'):
        claims = {'sub': user.clerk_id, 'sid': 'synthetic', 'exp': (timezone.now() + timedelta(minutes=2)).timestamp()}
        return issue_ticket(user.pk, self.session.pk, purpose, claims, transport=transport)['ticket']

    def test_transport_binding_session_purpose_replay_and_fresh_reconnect(self):
        for user, purpose in [(self.candidate, 'publisher'), (self.recruiter, 'observer')]:
            secret = self.issue(user, purpose)
            for session, requested, transport in [(uuid4(), purpose, 'android'),
                    (self.session.pk, 'observer' if purpose == 'publisher' else 'publisher', 'android'),
                    (self.session.pk, purpose, 'browser')]:
                with self.assertRaises(SocketAuthorizationError):
                    redeem_ticket(secret, session, requested, transport)
            self.assertEqual(redeem_ticket(secret, self.session.pk, purpose, 'android').user_id, user.pk)
            with self.assertRaises(SocketAuthorizationError):
                redeem_ticket(secret, self.session.pk, purpose, 'android')
            fresh = self.issue(user, purpose)
            self.assertNotEqual(secret, fresh)
            redeem_ticket(fresh, self.session.pk, purpose, 'android')

    def test_http_transport_is_additive_strict_and_rejects_origin_ambiguity(self):
        client = APIClient()
        claims = {'sub': self.candidate.clerk_id, 'sid': 'synthetic',
                  'exp': (timezone.now() + timedelta(minutes=2)).timestamp()}
        client.force_authenticate(self.candidate, token=claims)
        path = f'/api/interview-sessions/{self.session.pk}/ws-ticket/'
        legacy = client.post(path, {'purpose': 'publisher'}, format='json')
        self.assertEqual(legacy.status_code, 200)
        native = client.post(path, {'purpose': 'publisher', 'transport': 'android'}, format='json')
        self.assertEqual(native.status_code, 200)
        self.assertEqual(set(native.data), set(legacy.data))
        for body in [{'purpose': 'publisher', 'transport': 'unknown'},
                     {'purpose': 'publisher', 'transport': 'android', 'user_id': 'fake'}]:
            self.assertEqual(client.post(path, body, format='json').status_code, 400)
        self.assertEqual(client.post(path, {'purpose': 'publisher', 'transport': 'android'},
                                    format='json', HTTP_ORIGIN='https://room.example.test').status_code, 400)

    def test_expired_and_wrong_role_denied_browser_tickets_compatible(self):
        secret = self.issue(self.candidate, 'publisher')
        SocketTicket.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(SocketAuthorizationError):
            redeem_ticket(secret, self.session.pk, 'publisher', 'android')
        other = User.objects.create(clerk_id='android-media-other', email='android-other@example.test', role='CANDIDATE')
        for user, purpose in [(self.candidate, 'observer'), (self.recruiter, 'publisher'),
                              (other, 'publisher'), (self.candidate, 'camera')]:
            with self.assertRaises(SocketAuthorizationError):
                self.issue(user, purpose)
        legacy = self.issue(self.candidate, 'publisher', 'browser')
        redeem_ticket(legacy, self.session.pk, 'publisher')
