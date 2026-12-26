"""Room WebSocket: presence, chat and WebRTC signaling for a full-mesh call.

Groups
  room_<id>          everyone in the room (broadcasts)
  room_<id>_u_<uid>  one user's socket (direct signaling)

Signaling is a dumb relay: ``{"type": "signal", "to": <user_id>, "data": {...}}``
is forwarded to that user as ``{"type": "signal", "from": <sender>, "data": ...}``.

Leaving vs dropping
  An explicit ``leave`` frees the seat at once. A dropped socket (refresh,
  network blip) only hides the person from the others; their seat, host role
  and the room itself are held for ROOM_RECONNECT_GRACE seconds, and a
  reconnect inside that window continues the session as if nothing happened.
The browsers run the "perfect negotiation" pattern on top of it, so the
server never needs to understand SDP.

Client -> server
  signal {to, data} | media {audio, video} | hand {raised} | chat {message}
  reaction {emoji} | screen {sharing} | ping | leave   (explicit "I'm leaving")
  moderate {action: lower_hand|lower_all_hands|mute|remove|make_host, user_id}   (host only)
Server -> client
  welcome {self, participants, ice_servers} | peer_joined {participant}
  peer_left {user_id} | signal {from, data} | media {user_id, is_muted, video_enabled}
  hand {user_id, raised} | chat {...} | reaction {user_id, emoji}
  screen {user_id, sharing} | host_changed {user_id} | room_ended
  replaced | error {code} | pong
  moderated {action, by}      (sent to the target: mute request / removal)
"""

import asyncio
import json
import logging
import time

from channels.db import database_sync_to_async
from django.conf import settings
from django.core.cache import cache
from channels.generic.websocket import AsyncWebsocketConsumer

from . import services

logger = logging.getLogger(__name__)

MAX_FRAME_BYTES = 64 * 1024        # SDP for a few tracks is well under this
MAX_CHAT_CHARS = 1000
CHAT_BURST, CHAT_REFILL_PER_SEC = 5, 1.0
REACTIONS = {'👍', '👏', '😂', '❤️', '🎉', '🤔', '😮', '🙌'}

CLOSE_UNAUTHENTICATED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_REPLACED = 4409
CLOSE_REMOVED = 4410
MODERATION = {'lower_hand', 'lower_all_hands', 'mute', 'remove', 'make_host'}


class RoomConsumer(AsyncWebsocketConsumer):

    # ---- lifecycle ---------------------------------------------------------
    async def connect(self):
        self.user = self.scope.get('user')
        self.room_id = int(self.scope['url_route']['kwargs']['room_id'])
        self.room_group = f'room_{self.room_id}'
        self.joined = False
        self.replaced = False
        self._chat_tokens, self._chat_ts = float(CHAT_BURST), time.monotonic()

        if not self.user or not self.user.is_authenticated:
            await self.close(code=CLOSE_UNAUTHENTICATED)
            return

        self.user_group = f'{self.room_group}_u_{self.user.id}'
        admission = await database_sync_to_async(services.check_admission)(self.user, self.room_id)
        await self.accept()
        if not admission.ok:
            await self._send('error', code=admission.reason)
            await self.close(code=CLOSE_FORBIDDEN)
            return

        try:
            me = await database_sync_to_async(services.join)(self.user, self.room_id)
        except services.RoomFull:
            await self._send('error', code='room_full')
            await self.close(code=CLOSE_FORBIDDEN)
            return

        # The same account in a second tab takes over; the old tab is told why.
        await self.channel_layer.group_send(
            self.user_group, {'type': 'evt.replaced', 'by': self.channel_name}
        )
        await self.channel_layer.group_add(self.room_group, self.channel_name)
        await self.channel_layer.group_add(self.user_group, self.channel_name)
        await database_sync_to_async(cache.set)(self._conn_key(), self.channel_name, 24 * 3600)
        participants = await database_sync_to_async(services.active_participants)(self.room_id)
        self.joined = True

        await self.send(text_data=json.dumps({
            'type': 'welcome',
            'self': me,
            'participants': participants,
            'ice_servers': services.ice_servers(self.user.id),
        }))
        await self._broadcast('peer_joined', participant=me, exclude=self.channel_name)

    async def disconnect(self, code):
        if not getattr(self, 'joined', False):
            return
        await self.channel_layer.group_discard(self.room_group, self.channel_name)
        await self.channel_layer.group_discard(self.user_group, self.channel_name)
        if self.replaced:
            return  # the newer socket owns this user's presence
        grace = getattr(settings, 'ROOM_RECONNECT_GRACE', 20)
        if getattr(self, 'explicit_leave', False) or grace <= 0:
            await self._leave()
            return
        if getattr(self, 'left', False):
            return
        # Hide them now; settle the seat later unless they come back.
        await self._broadcast('peer_left', user_id=self.user.id)
        asyncio.ensure_future(self._leave_after(grace))

    def _conn_key(self):
        return f'room:{self.room_id}:conn:{self.user.id}'

    async def _leave_after(self, grace):
        await asyncio.sleep(grace)
        current = await database_sync_to_async(cache.get)(self._conn_key())
        if current != self.channel_name:
            return  # they reconnected on a newer socket
        await self._leave(announce=False)

    async def _leave(self, announce=True):
        if getattr(self, 'left', False):
            return
        self.left = True
        await database_sync_to_async(cache.delete)(self._conn_key())
        result = await database_sync_to_async(services.leave)(self.user, self.room_id)
        if announce:
            await self._broadcast('peer_left', user_id=self.user.id)
        if result['new_host_id']:
            await self._broadcast('host_changed', user_id=result['new_host_id'])
        if result.get('room_ended'):
            await self._broadcast('room_ended')

    # ---- inbound -----------------------------------------------------------
    async def receive(self, text_data=None, bytes_data=None):
        if not self.joined or text_data is None:
            return
        if len(text_data) > MAX_FRAME_BYTES:
            await self._send('error', code='frame_too_large')
            return
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            await self._send('error', code='bad_json')
            return

        handler = self.HANDLERS.get(data.get('type'))
        if handler is None:
            await self._send('error', code='unknown_type')
            return
        try:
            await handler(self, data)
        except Exception:
            logger.exception('room %s: handler %s failed', self.room_id, data.get('type'))
            await self._send('error', code='server_error')

    async def on_signal(self, data):
        try:
            to = int(data.get('to'))
        except (TypeError, ValueError):
            return
        if to == self.user.id or not isinstance(data.get('data'), dict):
            return
        await self.channel_layer.group_send(
            f'{self.room_group}_u_{to}',
            {'type': 'evt.forward', 'payload': {'type': 'signal', 'from': self.user.id, 'data': data['data']}},
        )

    async def on_media(self, data):
        is_muted = not bool(data.get('audio'))
        video_enabled = bool(data.get('video'))
        await database_sync_to_async(services.set_flags)(
            self.user, self.room_id, is_muted=is_muted, video_enabled=video_enabled
        )
        await self._broadcast('media', user_id=self.user.id, is_muted=is_muted, video_enabled=video_enabled)

    async def on_hand(self, data):
        raised = bool(data.get('raised'))
        await database_sync_to_async(services.set_flags)(self.user, self.room_id, hand_raised=raised)
        await self._broadcast('hand', user_id=self.user.id, raised=raised)

    async def on_chat(self, data):
        text = str(data.get('message', '')).strip()[:MAX_CHAT_CHARS]
        if not text:
            return
        if not self._take_chat_token():
            await self._send('error', code='slow_down')
            return
        msg = await database_sync_to_async(services.save_chat_message)(self.user, self.room_id, text)
        await self._broadcast('chat', **msg)

    async def on_reaction(self, data):
        emoji = data.get('emoji')
        if emoji in REACTIONS:
            await self._broadcast('reaction', user_id=self.user.id, emoji=emoji)

    async def on_screen(self, data):
        await self._broadcast('screen', user_id=self.user.id, sharing=bool(data.get('sharing')))

    async def on_moderate(self, data):
        action = data.get('action')
        if action not in MODERATION:
            return
        if not await database_sync_to_async(services.is_host)(self.user, self.room_id):
            await self._send('error', code='not_host')
            return

        if action == 'lower_all_hands':
            raised = await database_sync_to_async(self._raised_hands)()
            for uid in raised:
                await self._lower_hand(uid)
            return

        try:
            target = int(data.get('user_id'))
        except (TypeError, ValueError):
            return
        if target == self.user.id:
            return
        if action == 'lower_hand':
            await self._lower_hand(target)
        elif action == 'mute':
            # Browsers own their microphones: ask the target's client to mute.
            await self._send_to(target, 'evt.forward', payload={'type': 'moderated', 'action': 'mute', 'by': self.user.id})
        elif action == 'make_host':
            if await database_sync_to_async(services.transfer_host)(self.room_id, self.user.id, target):
                await self._broadcast('host_changed', user_id=target, previous=self.user.id)
            else:
                await self._send('error', code='cannot_transfer')
        elif action == 'remove':
            await database_sync_to_async(services.mark_removed)(self.room_id, target)
            await self._send_to(target, 'evt.removed', by=self.user.id)

    def _raised_hands(self):
        from .models import RoomParticipant
        return list(RoomParticipant.objects.filter(
            room_id=self.room_id, left_at__isnull=True, hand_raised=True,
        ).values_list('user_id', flat=True))

    async def _lower_hand(self, user_id):
        await database_sync_to_async(services.set_flags)(user_id, self.room_id, hand_raised=False)
        await self._broadcast('hand', user_id=user_id, raised=False)

    async def on_leave(self, data):
        self.explicit_leave = True
        await self._leave()

    async def on_ping(self, data):
        await self._send('pong', t=data.get('t'))

    HANDLERS = {
        'signal': on_signal,
        'media': on_media,
        'hand': on_hand,
        'chat': on_chat,
        'reaction': on_reaction,
        'screen': on_screen,
        'ping': on_ping,
        'moderate': on_moderate,
        'leave': on_leave,
    }

    # ---- channel-layer events ----------------------------------------------
    async def evt_forward(self, event):
        if event.get('exclude') == self.channel_name:
            return
        await self.send(text_data=json.dumps(event['payload']))

    async def evt_replaced(self, event):
        if event['by'] == self.channel_name:
            return
        self.replaced = True
        await self._send('replaced')
        await self.close(code=CLOSE_REPLACED)

    async def evt_removed(self, event):
        await self._send('moderated', action='remove', by=event.get('by'))
        await self._leave()
        await self.close(code=CLOSE_REMOVED)

    # ---- helpers -----------------------------------------------------------
    async def _send_to(self, user_id, type_, **fields):
        await self.channel_layer.group_send(f'{self.room_group}_u_{user_id}', {'type': type_, **fields})

    async def _send(self, type_, **fields):
        await self.send(text_data=json.dumps({'type': type_, **fields}))

    async def _broadcast(self, type_, exclude=None, **fields):
        await self.channel_layer.group_send(
            self.room_group,
            {'type': 'evt.forward', 'exclude': exclude, 'payload': {'type': type_, **fields}},
        )

    def _take_chat_token(self) -> bool:
        now = time.monotonic()
        self._chat_tokens = min(CHAT_BURST, self._chat_tokens + (now - self._chat_ts) * CHAT_REFILL_PER_SEC)
        self._chat_ts = now
        if self._chat_tokens < 1:
            return False
        self._chat_tokens -= 1
        return True
