"""
Query budgets for the screens people open most.

Each endpoint is measured with a small and a larger data set. The count must
not grow with the number of rows (an N+1 query), and must stay under a fixed
budget, so a future change that adds a query per row fails here first.
"""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.rooms.models import Message, Room, RoomParticipant, RoomType, UserActivity
from apps.users.models import ChatMessage, ChatRoom, Language, Notification

User = get_user_model()

# endpoint -> max queries, independent of data size
BUDGETS = {
    '/api/users/current-user/': 6,
    '/api/users/profile/': 10,
    '/api/users/notifications/': 6,
    '/api/users/social/followers/': 8,
    '/api/users/social/following/': 8,
    '/api/users/social/friends/': 8,
    '/api/rooms/live/': 6,
    '/api/rooms/recently-joined/': 8,
    '/api/rooms/suggested/': 8,
    '/api/rooms/my-rooms/': 8,
}


class QueryBudgetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lang = Language.objects.create(name='Spanish', code='es')
        cls.rtype = RoomType.objects.create(name='Casual')
        cls.me = User.objects.create_user(email='me@x.test', username='me', password='x', is_verified=True)
        cls.counter = 0

    def grow(self, n):
        """Add n of everything the measured screens list."""
        me = self.me
        for _ in range(n):
            QueryBudgetTests.counter += 1
            i = QueryBudgetTests.counter
            u = User.objects.create_user(email=f'u{i}@x.test', username=f'u{i}', password='x', is_verified=True)
            me.userprofile.following.add(u.userprofile)
            u.userprofile.following.add(me.userprofile)
            room = Room.objects.create(title=f'r{i}', host=u, room_type=self.rtype, language=self.lang,
                                       max_participants=6, status='live')
            RoomParticipant.objects.create(room=room, user=u, role='host')
            RoomParticipant.objects.create(room=room, user=me)
            mine = Room.objects.create(title=f'm{i}', host=me, room_type=self.rtype, language=self.lang,
                                       max_participants=6, status='live')
            RoomParticipant.objects.create(room=mine, user=me, role='host')
            Message.objects.create(room=room, user=u, content='hola')
            Notification.objects.create(user=me, title=f'n{i}', related_user=u, related_room=room)
            chat = ChatRoom.objects.create()
            chat.participants.add(me, u)
            ChatMessage.objects.create(chat_room=chat, sender=u, content='hey')
            # one more day of streak per row
            from datetime import date, timedelta
            UserActivity.objects.get_or_create(user=me, date=date.today() - timedelta(days=i - 1),
                                               defaults={'xp_earned': 10, 'practice_minutes': 15})

    def count(self, url):
        cache.clear()  # measure the worst case: nothing cached
        client = APIClient()
        client.force_authenticate(self.me)
        with CaptureQueriesContext(connection) as ctx:
            res = client.get(url)
        return res.status_code, len(ctx.captured_queries)

    def test_query_counts_do_not_grow_with_rows(self):
        self.grow(2)
        small = {url: self.count(url) for url in BUDGETS}
        self.grow(10)
        large = {url: self.count(url) for url in BUDGETS}
        for url, budget in BUDGETS.items():
            (_, s), (l_status, l) = small[url], large[url]
            with self.subTest(url=url):
                if l_status == 404:
                    continue  # route not mounted in this build
                self.assertLess(l_status, 400, url)
                self.assertLessEqual(l, s, f'{url} runs a query per row ({s} -> {l})')
                self.assertLessEqual(l, budget, f'{url} uses {l} queries')

    def test_profile_cache_sees_new_follow(self):
        client = APIClient()
        client.force_authenticate(self.me)
        before = client.get('/api/users/profile/').json()
        other = User.objects.create_user(email='f@x.test', username='f', password='x')
        other.userprofile.following.add(self.me.userprofile)
        after = client.get('/api/users/profile/').json()
        key = next(k for k in ('followers_count', 'followers') if k in after)
        self.assertNotEqual(before[key], after[key])
