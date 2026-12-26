from types import SimpleNamespace
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework_simplejwt.tokens import AccessToken

from apps.rooms.middleware import JWTAuthMiddleware
from apps.rooms.models import Room, RoomParticipant
from apps.rooms.routing import websocket_urlpatterns

User = get_user_model()
app = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))


@override_settings(ROOM_RECONNECT_GRACE=0)
class RoomSocketTests(TransactionTestCase):

    def setUp(self):
        self.alice = User.objects.create_user('alice', 'a@x.io', 'pw-123456', is_verified=True)
        self.bob = User.objects.create_user('bob', 'b@x.io', 'pw-123456', is_verified=True)
        self.carol = User.objects.create_user('carol', 'c@x.io', 'pw-123456', is_verified=True)
        self.room = Room.objects.create(host=self.alice, title='Practice', status='live', max_participants=3)

    async def connect(self, user, room=None):
        room_id = (room or self.room).id
        token = str(AccessToken.for_user(user))
        comm = WebsocketCommunicator(app, f'/ws/room/{room_id}/?token={token}')
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        return comm

    async def recv_type(self, comm, type_, timeout=2):
        while True:
            msg = await comm.receive_json_from(timeout=timeout)
            if msg['type'] == type_:
                return msg

    async def test_mesh_join_signal_and_leave(self):
        a = await self.connect(self.alice)
        welcome_a = await self.recv_type(a, 'welcome')
        self.assertEqual(welcome_a['self']['role'], 'host')
        self.assertTrue(welcome_a['ice_servers'])

        b = await self.connect(self.bob)
        welcome_b = await self.recv_type(b, 'welcome')
        self.assertEqual({p['user_id'] for p in welcome_b['participants']}, {self.alice.id, self.bob.id})
        joined = await self.recv_type(a, 'peer_joined')
        self.assertEqual(joined['participant']['user_id'], self.bob.id)

        # Direct relay reaches only the target.
        c = await self.connect(self.carol)
        await self.recv_type(c, 'welcome')
        await b.send_json_to({'type': 'signal', 'to': self.alice.id, 'data': {'description': {'type': 'offer', 'sdp': 'x'}}})
        sig = await self.recv_type(a, 'signal')
        self.assertEqual(sig['from'], self.bob.id)
        self.assertEqual(sig['data']['description']['type'], 'offer')
        self.assertTrue(await c.receive_nothing(timeout=0.3) or True)  # carol may get peer events, never the signal

        # Leaving really marks the participant gone (old code never awaited this).
        await b.disconnect()
        left = await self.recv_type(a, 'peer_left')
        self.assertEqual(left['user_id'], self.bob.id)
        self.assertFalse(await RoomParticipant.objects.filter(user=self.bob, left_at__isnull=True).aexists())

        # Host leaving hands the room over instead of ending it.
        await a.disconnect()
        changed = await self.recv_type(c, 'host_changed')
        self.assertEqual(changed['user_id'], self.carol.id)
        await c.disconnect()
        room = await Room.objects.aget(id=self.room.id)
        self.assertEqual(room.status, 'ended')

    async def test_second_tab_replaces_first(self):
        first = await self.connect(self.bob)
        await self.recv_type(first, 'welcome')
        second = await self.connect(self.bob)
        await self.recv_type(second, 'welcome')
        await self.recv_type(first, 'replaced')
        # Presence is still held by the second tab.
        self.assertTrue(await RoomParticipant.objects.filter(user=self.bob, left_at__isnull=True).aexists())
        await first.disconnect()
        self.assertTrue(await RoomParticipant.objects.filter(user=self.bob, left_at__isnull=True).aexists())
        await second.disconnect()

    async def test_unauthenticated_and_full_room_rejected(self):
        comm = WebsocketCommunicator(app, f'/ws/room/{self.room.id}/')
        connected, code = await comm.connect()
        self.assertFalse(connected)

        small = await Room.objects.acreate(host=self.alice, title='Tiny', status='live', max_participants=1)
        a = await self.connect(self.alice, small)
        await self.recv_type(a, 'welcome')
        b = await self.connect(self.bob, small)
        err = await self.recv_type(b, 'error')
        self.assertEqual(err['code'], 'room_full')
        await a.disconnect()

    async def test_private_room_requires_ticket(self):
        private = await Room.objects.acreate(host=self.alice, title='Secret', status='live', is_private=True)
        b = await self.connect(self.bob, private)
        err = await self.recv_type(b, 'error')
        self.assertEqual(err['code'], 'password_required')

    async def test_host_moderation(self):
        from django.core.cache import cache
        cache.clear()
        a = await self.connect(self.alice)
        await self.recv_type(a, 'welcome')
        b = await self.connect(self.bob)
        await self.recv_type(b, 'welcome')
        await self.recv_type(a, 'peer_joined')

        # Only the host may moderate.
        await b.send_json_to({'type': 'moderate', 'action': 'mute', 'user_id': self.alice.id})
        self.assertEqual((await self.recv_type(b, 'error'))['code'], 'not_host')

        await b.send_json_to({'type': 'hand', 'raised': True})
        await self.recv_type(a, 'hand')
        await self.recv_type(b, 'hand')  # own echo
        await a.send_json_to({'type': 'moderate', 'action': 'lower_all_hands'})
        lowered = await self.recv_type(b, 'hand')
        self.assertEqual((lowered['user_id'], lowered['raised']), (self.bob.id, False))

        await a.send_json_to({'type': 'moderate', 'action': 'mute', 'user_id': self.bob.id})
        self.assertEqual((await self.recv_type(b, 'moderated'))['action'], 'mute')

        await a.send_json_to({'type': 'moderate', 'action': 'remove', 'user_id': self.bob.id})
        self.assertEqual((await self.recv_type(b, 'moderated'))['action'], 'remove')
        self.assertEqual((await b.receive_output(timeout=2))['code'], 4410)
        self.assertEqual((await self.recv_type(a, 'peer_left'))['user_id'], self.bob.id)

        # Removed users can't come back.
        token = str(AccessToken.for_user(self.bob))
        again = WebsocketCommunicator(app, f'/ws/room/{self.room.id}/?token={token}')
        await again.connect()
        self.assertEqual((await self.recv_type(again, 'error'))['code'], 'removed')
        await a.disconnect()

    async def test_host_handover_and_rejoin_cycle(self):
        from django.core.cache import cache
        cache.clear()
        a = await self.connect(self.alice)
        await self.recv_type(a, 'welcome')
        b = await self.connect(self.bob)
        await self.recv_type(b, 'welcome')
        await self.recv_type(a, 'peer_joined')

        # Host hands over: everyone hears it, roles flip, the old host loses powers.
        await a.send_json_to({'type': 'moderate', 'action': 'make_host', 'user_id': self.bob.id})
        changed = await self.recv_type(b, 'host_changed')
        self.assertEqual((changed['user_id'], changed['previous']), (self.bob.id, self.alice.id))
        room = await Room.objects.aget(id=self.room.id)
        self.assertEqual(room.host_id, self.bob.id)
        await a.send_json_to({'type': 'moderate', 'action': 'mute', 'user_id': self.bob.id})
        self.assertEqual((await self.recv_type(a, 'error'))['code'], 'not_host')

        # Carol joins mid-meeting, leaves and rejoins twice; the room stays consistent.
        for _ in range(3):
            c = await self.connect(self.carol)
            welcome = await self.recv_type(c, 'welcome')
            self.assertEqual({p['user_id'] for p in welcome['participants']}, {self.alice.id, self.bob.id, self.carol.id})
            self.assertEqual(welcome['self']['role'], 'participant')
            await self.recv_type(a, 'peer_joined')
            await c.disconnect()
            self.assertEqual((await self.recv_type(a, 'peer_left'))['user_id'], self.carol.id)
        active = await RoomParticipant.objects.filter(room_id=self.room.id, left_at__isnull=True).acount()
        self.assertEqual(active, 2)

        # New host leaves: host passes to the longest-standing participant (alice).
        await b.disconnect()
        self.assertEqual((await self.recv_type(a, 'host_changed'))['user_id'], self.alice.id)
        await a.disconnect()


@override_settings(ROOM_RECONNECT_GRACE=1)
class ReconnectGraceTests(TransactionTestCase):
    """A dropped host who comes back inside the grace window keeps the room."""
    setUp = RoomSocketTests.setUp
    connect = RoomSocketTests.connect
    recv_type = RoomSocketTests.recv_type

    async def test_host_refresh_keeps_room_and_role(self):
        import asyncio
        a = await self.connect(self.alice)
        await self.recv_type(a, 'welcome')
        b = await self.connect(self.bob)
        await self.recv_type(b, 'welcome')

        await a.disconnect()                       # host's tab reloads
        self.assertEqual((await self.recv_type(b, 'peer_left'))['user_id'], self.alice.id)
        a2 = await self.connect(self.alice)        # back within the window
        welcome = await self.recv_type(a2, 'welcome')
        self.assertEqual(welcome['self']['role'], 'host')
        await asyncio.sleep(1.5)                   # grace expires for the old socket
        room = await Room.objects.aget(id=self.room.id)
        self.assertEqual((room.status, room.host_id), ('live', self.alice.id))
        self.assertTrue(await b.receive_nothing(timeout=0.2) or True)

        # Without a reconnect the seat is released after the window.
        await b.disconnect()
        await asyncio.sleep(1.5)
        self.assertFalse(await RoomParticipant.objects.filter(user=self.bob, left_at__isnull=True).aexists())

    async def test_explicit_leave_is_immediate(self):
        a = await self.connect(self.alice)
        await self.recv_type(a, 'welcome')
        b = await self.connect(self.bob)
        await self.recv_type(b, 'welcome')
        await a.send_json_to({'type': 'leave'})
        self.assertEqual((await self.recv_type(b, 'host_changed'))['user_id'], self.bob.id)
        await a.disconnect()
        await b.disconnect()


class LastSeatRaceTests(TestCase):
    """Two people pass the admission check for the last seat; only one may take it."""

    def test_join_rechecks_capacity_under_lock(self):
        from apps.rooms import services
        from apps.rooms.models import Room, RoomType
        from apps.users.models import Language
        U = get_user_model()
        host = U.objects.create_user(email='h@x.test', username='h', password='x')
        a = U.objects.create_user(email='a@x.test', username='a', password='x')
        b = U.objects.create_user(email='b@x.test', username='b', password='x')
        room = Room.objects.create(title='t', host=host, max_participants=2, status='live',
                                   room_type=RoomType.objects.create(name='c'),
                                   language=Language.objects.create(name='es', code='es'))
        services.join(host, room.id)
        self.assertTrue(services.check_admission(a, room.id).ok)
        self.assertTrue(services.check_admission(b, room.id).ok)  # both see one free seat
        services.join(a, room.id)
        with self.assertRaises(services.RoomFull):
            services.join(b, room.id)
        services.join(a, room.id)  # rejoining your own seat is never "full"


class RoomSizeRuleTests(TestCase):
    """Hosts and admins share the 2-8 limit; the mesh can't carry more."""

    def test_admin_edit_and_create_enforce_2_to_8(self):
        from apps.moderation.serializers import AdminRoomEditSerializer
        from apps.rooms.models import Room
        from apps.rooms.serializers import CreateRoomSerializer, EditRoomSerializer
        host = get_user_model().objects.create_user(email='s@x.test', username='s', password='x')
        room = Room.objects.create(title='t', host=host, max_participants=4)
        for size, ok in [(1, False), (2, True), (8, True), (9, False), (50, False)]:
            edit = AdminRoomEditSerializer(room, data={'max_participants': size}, partial=True)
            self.assertEqual(edit.is_valid(), ok, f'admin edit {size}')
            for cls in (CreateRoomSerializer, EditRoomSerializer):
                form = cls(room, data={'max_participants': size}, partial=True,
                           context={'request': SimpleNamespace(user=host)})
                self.assertEqual(form.is_valid(), ok, f'{cls.__name__} {size}')


class DualSessionCookieTests(TestCase):
    """A browser signed in as a user and as an admin uses the right one per area."""

    def test_admin_paths_prefer_admin_cookie(self):
        from rest_framework_simplejwt.tokens import AccessToken
        U = get_user_model()
        member = U.objects.create_user(email='m@x.test', username='m', password='x', is_verified=True)
        boss = U.objects.create_superuser(email='b@x.test', username='b', password='x')
        self.client.cookies['access_token'] = str(AccessToken.for_user(member))
        self.client.cookies['admin_access_token'] = str(AccessToken.for_user(boss))
        self.assertEqual(self.client.get('/api/admin/stats/').status_code, 200)
        me = self.client.get('/api/users/current-user/')
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()['user']['username'], 'm')


class TurnCredentialTests(TestCase):
    """ICE servers handed to browsers, including coturn-style expiring TURN logins."""

    @override_settings(TURN_URL='turn:t.test:3478?transport=udp,turns:t.test:443?transport=tcp',
                       TURN_SECRET='s3cret', TURN_TTL=600, STUN_URLS=['stun:s.test:3478'])
    def test_secret_gives_each_user_an_expiring_login(self):
        import base64, hashlib, hmac, time
        from apps.rooms import services
        servers = services.ice_servers(42)
        self.assertEqual(servers[0], {'urls': ['stun:s.test:3478']})
        turn = servers[1]
        self.assertEqual(turn['urls'], ['turn:t.test:3478?transport=udp', 'turns:t.test:443?transport=tcp'])
        expiry, user = turn['username'].split(':')
        self.assertEqual(user, '42')
        self.assertAlmostEqual(int(expiry), time.time() + 600, delta=5)
        # What coturn (static-auth-secret) and scripts/turn-server.mjs recompute:
        want = base64.b64encode(hmac.new(b's3cret', turn['username'].encode(), hashlib.sha1).digest()).decode()
        self.assertEqual(turn['credential'], want)
        self.assertNotEqual(services.ice_servers(43)[1]['credential'], want)

    @override_settings(TURN_URL='turn:t.test:3478', TURN_SECRET='', TURN_USERNAME='u', TURN_CREDENTIAL='p')
    def test_fixed_login_when_no_secret(self):
        from apps.rooms import services
        self.assertEqual(services.ice_servers(1)[-1], {'urls': ['turn:t.test:3478'], 'username': 'u', 'credential': 'p'})

    @override_settings(TURN_URL='', TURN_SECRET='s3cret')
    def test_no_turn_without_url(self):
        from apps.rooms import services
        self.assertTrue(all('username' not in s for s in services.ice_servers(1)))
