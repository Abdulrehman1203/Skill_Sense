"""Synthetic native/browser interoperability; no real provider or candidate media."""
import asyncio
import time
from datetime import timedelta
from uuid import uuid4
from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from ai_interview_recruitment.testing import redis_url
from .models import Application, CandidateProfile, Interview, InterviewSession, Job, RecruiterProfile, Resume, User
from .routing import websocket_urlpatterns
from .socket_auth import SocketAuthorizationError, issue_ticket, redeem_ticket
from .socket_security import SecureSocketEntry

class Fixtures:
    def setUp(self):
        self.candidate=User.objects.create(clerk_id='native-monitor-c',email='c@example.test',role='CANDIDATE')
        self.recruiter=User.objects.create(clerk_id='native-monitor-r',email='r@example.test',role='RECRUITER')
        self.other=User.objects.create(clerk_id='native-monitor-other',email='other@example.test',role='RECRUITER')
        cp=CandidateProfile.objects.create(user=self.candidate);rp=RecruiterProfile.objects.create(user=self.recruiter)
        job=Job.objects.create(recruiter=rp,title='Synthetic monitor only',location='QA')
        resume=Resume.objects.create(candidate=cp,file='synthetic-only.pdf')
        app=Application(candidate=cp,job=job,resume=resume);Application.objects.bulk_create([app])
        interview=Interview.objects.create(application=app,status='LIVE')
        self.session=InterviewSession.objects.create(interview=interview,started_at=timezone.now(),video_required=True)
    def claims(self,user):
        return {'sub':user.clerk_id,'sid':'synthetic-only','exp':(timezone.now()+timedelta(minutes=3)).timestamp()}
    def ticket(self,user,purpose,transport):
        return issue_ticket(user.pk,self.session.pk,purpose,self.claims(user),transport=transport)['ticket']

@override_settings(LIVE_MONITOR_ENABLED=True,LIVE_MONITOR_TURN_URLS=['turn:relay.invalid'],LIVE_MONITOR_TURN_SECRET='synthetic-only')
class NativeAuthorizationTests(Fixtures,TestCase):
    def test_native_ticket_binding_ownership_rollout_and_replay_denial(self):
        for user,purpose in [(self.candidate,'camera'),(self.recruiter,'viewer')]:
            ticket=self.ticket(user,purpose,'android')
            with self.assertRaises(SocketAuthorizationError):redeem_ticket(ticket,self.session.pk,purpose,'browser')
            lease=redeem_ticket(ticket,self.session.pk,purpose,'android')
            self.assertEqual(lease.user_id,user.pk)
            with self.assertRaises(SocketAuthorizationError):redeem_ticket(ticket,self.session.pk,purpose,'android')
        for user,purpose in [(self.other,'viewer'),(self.recruiter,'camera'),(self.candidate,'viewer')]:
            with self.assertRaises(SocketAuthorizationError):self.ticket(user,purpose,'android')
        with override_settings(LIVE_MONITOR_ENABLED=False):
            with self.assertRaises(SocketAuthorizationError):self.ticket(self.candidate,'camera','android')
        client=APIClient();client.force_authenticate(self.other,self.claims(self.other))
        self.assertEqual(client.get(f'/api/interviews/{self.session.interview_id}/replay/').status_code,404)
        client.force_authenticate(self.candidate,self.claims(self.candidate))
        self.assertEqual(client.get(f'/api/interviews/{self.session.interview_id}/replay/').status_code,403)

@override_settings(LIVE_MONITOR_ENABLED=True,LIVE_MONITOR_TURN_URLS=['turn:relay.invalid'],LIVE_MONITOR_TURN_SECRET='synthetic-only',
                   ALLOWED_HOSTS=['testserver'],INTERVIEW_ANALYSIS_WS_ALLOWED_ORIGINS=['https://room.example.test'])
class NativeSignalingTests(Fixtures,TransactionTestCase):
    def test_renewal_rejects_replacement_from_another_login(self):
        url = redis_url(self)
        tickets = [
            issue_ticket(self.recruiter.pk, self.session.pk, 'viewer',
                         {**self.claims(self.recruiter), 'sid': sid})['ticket']
            for sid in ('existing-login', 'different-login')
        ]

        async def exercise():
            viewer = WebsocketCommunicator(URLRouter(websocket_urlpatterns),
                                           f'/ws/monitor/{self.session.pk}/viewer/')
            viewer.scope['interview_analysis_ticket'] = tickets[0]
            self.assertTrue((await viewer.connect())[0])
            await viewer.receive_json_from()  # ready
            await viewer.receive_json_from()  # presence
            self.assertEqual(await viewer.receive_json_from(), {'type': 'renew'})
            await viewer.send_json_to({'type': 'renew', 'ticket': tickets[1]})
            await viewer.receive_json_from()  # presence before renewal validation
            closed = await viewer.receive_output()
            self.assertEqual((closed['type'], closed['code']), ('websocket.close', 4403))
            await viewer.disconnect()

        with override_settings(INTERVIEW_ANALYSIS_REDIS_URL=url,
                               INTERVIEW_ANALYSIS_REDIS_PREFIX=uuid4().hex,
                               INTERVIEW_ANALYSIS_SOCKET_LEASE_SECONDS=10):
            async_to_sync(exercise)()

    def test_renewal_keeps_the_socket_and_peer_generation(self):
        url = redis_url(self)
        initial = issue_ticket(
            self.recruiter.pk, self.session.pk, 'viewer',
            {'sub': self.recruiter.clerk_id, 'sid': 'same-session',
             'exp': (timezone.now() + timedelta(seconds=4)).timestamp()},
        )['ticket']
        replacement = issue_ticket(
            self.recruiter.pk, self.session.pk, 'viewer',
            {**self.claims(self.recruiter), 'sid': 'same-session'},
        )['ticket']
        camera_ticket = self.ticket(self.candidate, 'camera', 'browser')

        async def exercise():
            def socket(role, ticket):
                sock = WebsocketCommunicator(URLRouter(websocket_urlpatterns),
                                             f'/ws/monitor/{self.session.pk}/{role}/')
                sock.scope['interview_analysis_ticket'] = ticket
                return sock
            camera = socket('camera', camera_ticket)
            viewer = socket('viewer', initial)
            self.assertTrue((await camera.connect())[0])
            await camera.receive_json_from()
            await camera.receive_json_from()
            self.assertTrue((await viewer.connect())[0])
            await viewer.receive_json_from()
            generation = (await viewer.receive_json_from())['generation']
            self.assertTrue(generation)
            self.assertEqual(await viewer.receive_json_from(), {'type': 'renew'})
            await viewer.send_json_to({'type': 'renew', 'ticket': replacement})
            await asyncio.sleep(4.2)
            for _ in range(2):
                self.assertEqual(await viewer.receive_json_from(), {
                    'type': 'presence', 'generation': generation,
                })
            self.assertEqual(await viewer.receive_json_from(timeout=5), {
                'type': 'presence', 'generation': generation,
            })
            await viewer.disconnect()
            await camera.disconnect()

        with override_settings(INTERVIEW_ANALYSIS_REDIS_URL=url,
                               INTERVIEW_ANALYSIS_REDIS_PREFIX=uuid4().hex):
            async_to_sync(exercise)()

    def test_three_transport_pairs_generation_and_active_viewer_terminal_cutoff(self):
        url=redis_url(self);prefix=uuid4().hex
        async def open_socket(role,ticket,transport):
            marker=(b'x-skillsense-transport',b'android') if transport=='android' else (b'origin',b'https://room.example.test')
            ws=WebsocketCommunicator(SecureSocketEntry(URLRouter(websocket_urlpatterns)),
                f'/ws/monitor/{self.session.pk}/{role}/?ticket={ticket}',headers=[(b'host',b'testserver'),marker])
            ws.scope['interview_analysis_bounded_input']=True
            self.assertTrue((await ws.connect())[0]);self.assertEqual((await ws.receive_json_from())['type'],'ready')
            return ws
        async def exercise(ct,vt,camera_ticket,viewer_ticket):
            camera=await open_socket('camera',camera_ticket,ct);await camera.receive_json_from()
            viewer=await open_socket('viewer',viewer_ticket,vt);generation=(await viewer.receive_json_from())['generation']
            for _ in range(4):
                message=await camera.receive_json_from(timeout=4)
                if message.get('generation')==generation:break
            for sender,receiver,kind,direction in [(camera,viewer,'offer','sendonly'),(viewer,camera,'answer','recvonly')]:
                data={'type':kind,'generation':generation,'sdp':f'v=0\r\nm=video 9 RTP 96\r\na={direction}\r\nm=audio 9 RTP 97\r\na={direction}\r\n'}
                await sender.send_json_to(data)
                for _ in range(6):
                    message=await receiver.receive_json_from(timeout=4)
                    if message['type']!='presence':break
                self.assertEqual(message,data)
            cutoff_started=time.monotonic()
            await database_sync_to_async(InterviewSession.objects.filter(pk=self.session.pk).update)(ended_at=timezone.now())
            for _ in range(5):
                message=await viewer.receive_output(timeout=4)
                if message['type']=='websocket.close':break
            self.assertEqual(message,{'type':'websocket.close','code':4410})
            cutoff=time.monotonic()-cutoff_started
            self.assertLess(cutoff,4.5)
            print('NATIVE_MONITOR_TERMINAL_CUTOFF',ct,vt,round(cutoff,3))
            await viewer.disconnect();await camera.disconnect()
        with override_settings(INTERVIEW_ANALYSIS_REDIS_URL=url,INTERVIEW_ANALYSIS_REDIS_PREFIX=prefix,
                CHANNEL_LAYERS={'default':{'BACKEND':'channels_redis.core.RedisChannelLayer','CONFIG':{'hosts':[url],'prefix':prefix+'channels'}}}):
            for ct,vt in [('android','android'),('android','browser'),('browser','android')]:
                InterviewSession.objects.filter(pk=self.session.pk).update(ended_at=None)
                async_to_sync(exercise)(ct,vt,self.ticket(self.candidate,'camera',ct),self.ticket(self.recruiter,'viewer',vt))


@override_settings(REPLAY_CAPTURE_ENABLED=True, REPLAY_PLAYBACK_ENABLED=True,
    REPLAY_R2_ENDPOINT='https://storage.example.test',REPLAY_R2_BUCKET='synthetic-only',
    REPLAY_R2_ACCESS_KEY='synthetic-only',REPLAY_R2_SECRET_KEY='synthetic-only')
class NativeCaptureHeartbeatTests(Fixtures,TestCase):
    def setUp(self):
        super().setUp()
        from .models import RetellCall
        self.call=RetellCall.objects.create(call_id='native-replay-synthetic',session=self.session)
        Interview.objects.filter(pk=self.session.interview_id).update(retell_session_id=self.call.pk)
        self.client=APIClient();self.client.force_authenticate(self.candidate,self.claims(self.candidate))
        self.path=f'/api/interview-sessions/{self.session.pk}/replay/'
        self.body={'nonce':str(uuid4()),'acknowledged':True,'call_id':self.call.pk,'mime':'video/mp4',
                   'start_ms':int(timezone.now().timestamp()*1000),'uncertainty_ms':20}
    def test_heartbeat_requires_registered_nonce_and_preserves_idempotency(self):
        from .models import InterviewReplay
        self.assertEqual(self.client.post(self.path,{**self.body,'heartbeat':True},format='json').status_code,409)
        first=self.client.post(self.path,self.body,format='json');self.assertEqual(first.status_code,201)
        replay=InterviewReplay.objects.get(session=self.session)
        old=timezone.now()-timedelta(seconds=70)
        InterviewReplay.objects.filter(pk=replay.pk).update(last_activity=old)
        retry=self.client.post(self.path,self.body,format='json');self.assertEqual(retry.data,first.data)
        replay.refresh_from_db();self.assertEqual(replay.last_activity,old)
        beat=self.client.post(self.path,{**self.body,'heartbeat':True},format='json')
        self.assertEqual(beat.data,first.data);replay.refresh_from_db()
        self.assertGreater(replay.last_activity,old);self.assertEqual(replay.segments.count(),1)
        self.assertEqual(self.client.post(self.path,{**self.body,'heartbeat':True,'start_ms':self.body['start_ms']+1},format='json').status_code,409)
    def test_heartbeat_cannot_extend_sealed_terminal_or_maximum_capture(self):
        from .models import InterviewReplay
        self.assertEqual(self.client.post(self.path,self.body,format='json').status_code,201)
        replay=InterviewReplay.objects.get(session=self.session)
        for changes in [{'capture_until':timezone.now()-timedelta(seconds=1)},{'state':'processing'}]:
            InterviewReplay.objects.filter(pk=replay.pk).update(**changes)
            self.assertEqual(self.client.post(self.path,{**self.body,'heartbeat':True},format='json').status_code,409)
            InterviewReplay.objects.filter(pk=replay.pk).update(state='recording',capture_until=timezone.now()+timedelta(minutes=5))
        self.session.ended_at=timezone.now();self.session.save(update_fields=['ended_at'])
        self.assertFalse(self.client.get(self.path).data['enabled'])
        self.assertEqual(self.client.post(self.path,{**self.body,'nonce':str(uuid4())},format='json').status_code,409)
        self.assertEqual(self.client.post(self.path,{**self.body,'heartbeat':True},format='json').status_code,409)
        self.session.ended_at=None;self.session.save(update_fields=['ended_at'])
        replay.segments.update(ended_ms=1000)
        self.assertEqual(self.client.post(self.path,{**self.body,'heartbeat':True},format='json').status_code,409)
        with override_settings(REPLAY_CAPTURE_ENABLED=False):
            self.assertEqual(self.client.post(self.path,{**self.body,'heartbeat':True},format='json').status_code,409)
