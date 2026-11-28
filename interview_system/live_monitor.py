"""Session-scoped, ephemeral signaling. Media never enters Channels."""
import asyncio
import base64
from contextlib import suppress
import hashlib
import hmac
import json
from ai_interview_recruitment.safe_logging import emit_event
import time
import uuid

from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.utils import timezone

from .consumers import io
from .monitor_configuration import monitor_configuration_status, relay_configured
from .socket_auth import SocketAuthorizationError, check_lease_async, redeem_ticket_async
from .socket_guard import SocketGuard

INTERVAL = 2
MAX_BYTES = 32768


def ice_configuration():
    if monitor_configuration_status() != 'available':
        raise ValueError('relay_unavailable')
    servers = []
    if relay_configured():
        username = f'{int(time.time()) + 600}:{uuid.uuid4().hex}'
        credential = base64.b64encode(hmac.digest(settings.LIVE_MONITOR_TURN_SECRET.encode(),
                                                   username.encode(), 'sha1')).decode()
        servers.append({'urls': settings.LIVE_MONITOR_TURN_URLS, 'username': username, 'credential': credential})
    if settings.LIVE_MONITOR_STUN_URLS:
        servers.append({'urls': settings.LIVE_MONITOR_STUN_URLS})
    return {'iceServers': servers, 'iceTransportPolicy': 'relay' if settings.LIVE_MONITOR_RELAY_ONLY else 'all'}


def validate_description(message, role):
    expected = 'offer' if role == 'camera' else 'answer'
    direction = 'a=sendonly' if role == 'camera' else 'a=recvonly'
    if set(message) != {'type', 'generation', 'sdp'} or message['type'] != expected:
        raise ValueError('invalid_signal')
    sections = message['sdp'].replace('\r\n', '\n').split('\nm=')
    if len(sections) != 3 or {s.split(' ', 1)[0] for s in sections[1:]} != {'audio', 'video'}:
        raise ValueError('invalid_media')
    for section in sections[1:]:
        directions = [line for line in section.splitlines() if line in
                      ('a=sendonly', 'a=recvonly', 'a=sendrecv', 'a=inactive')]
        if directions != [direction]:
            raise ValueError('invalid_direction')


class LiveMonitorSocket(AsyncWebsocketConsumer):
    guard = timer = peer = generation = None
    closed = sent_description = accepted = False

    async def connect(self):
        self.lock = asyncio.Lock()
        params = self.scope['url_route']['kwargs']
        self.role = params['role']
        try:
            if self.role not in ('camera', 'viewer'):
                raise ValueError('invalid_role')
            self.lease = await io(redeem_ticket_async(self.scope.pop('interview_analysis_ticket', None),
                                                     params['session_id'], self.role,
                                                     self.scope.get('interview_analysis_transport', 'browser')))
            if self.role == 'viewer':
                emit_event('monitor_attempt')
            self.guard = SocketGuard(self.lease, self.role, self.channel_name)
            self.mode_key = self.guard.prefix + ':mode'
            other = 'viewer' if self.role == 'camera' else 'camera'
            self.other_key = f'{self.guard.prefix}:connections:session:{self.lease.session_id}:{other}'
            config = ice_configuration()
            mode = await io(self.guard.redis.get(self.mode_key))
            if mode == b'off' or (self.role == 'viewer' and mode == b'drain'):
                raise SocketAuthorizationError('monitor_unavailable')
            if not await io(self.guard.reserve()):
                raise SocketAuthorizationError('connection_limit', 409)
            await self.accept()
            self.accepted = True
            if self.role == 'viewer':
                emit_event('monitor_join')
            await self.emit({'type': 'ready', 'config': config})
            await self.refresh()
            self.timer = asyncio.create_task(self.watch())
        except Exception as error:
            await self.fail(error)

    async def emit(self, message):
        await io(self.send(text_data=json.dumps(message, separators=(',', ':'))))

    async def refresh(self):
        await io(check_lease_async(self.lease))
        if not await io(self.guard.reserve(refresh=True)) or await io(self.guard.redis.get(self.mode_key)) == b'off':
            raise SocketAuthorizationError('monitor_unavailable')
        seconds, micros = await io(self.guard.redis.time())
        peers = await io(self.guard.redis.zrangebyscore(self.other_key, seconds * 1000 + micros / 1000, '+inf'))
        peer = peers[0].decode() if peers else None
        if peer != self.peer:
            self.peer = peer
            self.sent_description = self.measured = False
            members = sorted((self.channel_name, peer)) if peer else []
            self.generation = hashlib.sha256('|'.join(members).encode()).hexdigest() if peer else None
        await self.emit({'type': 'presence', 'generation': self.generation})
        remaining = (self.lease.expires_at - timezone.now()).total_seconds()
        if remaining <= 12 and not getattr(self, 'renewal_requested', False):
            self.renewal_requested = True
            await self.emit({'type': 'renew'})

    async def renew(self, message):
        if not self.renewal_requested or set(message) != {'type', 'ticket'}:
            raise ValueError('invalid_renewal')
        previous = self.lease
        replacement = await io(redeem_ticket_async(
            message['ticket'], previous.session_id, self.role,
            self.scope.get('interview_analysis_transport', 'browser'),
        ))
        if (replacement.user_id, replacement.clerk_subject, replacement.clerk_session_id) != (
                previous.user_id, previous.clerk_subject, previous.clerk_session_id):
            raise SocketAuthorizationError('access_denied')
        if replacement.expires_at <= previous.expires_at:
            return
        # Recheck the old lease and retain the original connection reservation.
        # A redeemed ticket cannot revive a connection that already expired.
        await io(check_lease_async(previous))
        self.guard.lease = replacement
        if not await io(self.guard.reserve(refresh=True)):
            raise SocketAuthorizationError('monitor_unavailable')
        self.lease = replacement
        self.renewal_requested = False

    async def watch(self):
        try:
            while True:
                await asyncio.sleep(INTERVAL)
                async with self.lock:
                    if self.closed:
                        return
                    await self.refresh()
        except Exception as error:
            await self.fail(error)

    async def receive(self, text_data=None, bytes_data=None):
        async with self.lock:
            if self.closed:
                return
            try:
                if text_data is None or len(text_data.encode()) > MAX_BYTES or not await io(self.guard.allow('signal')):
                    raise ValueError('invalid_signal')
                message = json.loads(text_data)
                await self.refresh()
                if not isinstance(message, dict):
                    raise ValueError('invalid_signal')
                if message.get('type') == 'renew':
                    await self.renew(message)
                    return
                if self.role == 'viewer' and message.get('type') == 'metric':
                    ms, relay = message.get('milliseconds'), message.get('relay')
                    if type(ms) is not int or not 0 <= ms <= 86400000 or type(relay) is not bool:
                        raise ValueError('invalid_metric')
                    if not self.peer or message.get('generation') != self.generation or self.measured:
                        return
                    if not self.sent_description:
                        return
                    self.measured = True
                    emit_event('monitor_media', duration_ms=ms)
                    if relay:
                        emit_event('monitor_relay')
                    if message.get('reconnect') is True:
                        emit_event('monitor_reconnect')
                    return
                validate_description(message, self.role)
                if not self.peer or message.get('generation') != self.generation or self.sent_description:
                    return
                self.sent_description = True
                await io(self.channel_layer.send(self.peer, {'type': 'monitor.signal', 'message': message}))
            except Exception as error:
                await self.fail(error)

    async def monitor_signal(self, event):
        async with self.lock:
            if self.closed:
                return
            try:
                await self.refresh()
                if self.generation and self.generation == event['message']['generation']:
                    await self.emit(event['message'])
            except Exception as error:
                await self.fail(error)

    async def fail(self, error):
        self.closed = True
        reason = error.reason if isinstance(error, SocketAuthorizationError) else 'unavailable'
        if self.guard and not self.accepted and reason in ('monitor_unavailable', 'connection_limit'):
            # Browsers hide pre-upgrade denial codes. Only a redeemed owner ticket reaches this path.
            await self.accept()
            self.accepted = True
        await self.close(code={'monitor_unavailable': 4403, 'session_not_publishable': 4410, 'access_denied': 4403,
                               'connection_limit': 4409, 'lease_expired': 4401}.get(reason, 4500))

    async def disconnect(self, code):
        self.closed = True
        if self.role == 'viewer' and self.guard:
            emit_event('monitor_closed')
        if self.timer:
            self.timer.cancel()
            await asyncio.gather(self.timer, return_exceptions=True)
        if self.guard:
            with suppress(Exception):
                await io(self.guard.release())
            await self.guard.aclose()
