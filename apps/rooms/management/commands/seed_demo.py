"""Local dev data: languages, room types, tags, demo accounts and a live room.

    python manage.py seed_demo

Idempotent. Demo accounts are verified so they can sign in without OTP.
These are throwaway local credentials; never run this against production.
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.rooms.models import Room, RoomType, Tag
from apps.users.models import Language

DEMO_PASSWORD = 'parley-demo-1'
ADMIN_PASSWORD = 'parley-admin-1'
DEMO_USERS = ['maya', 'kenji', 'anaya', 'lucas']

LANGUAGES = [('English', 'en'), ('Spanish', 'es'), ('French', 'fr'), ('German', 'de'), ('Japanese', 'ja'),
             ('Korean', 'ko'), ('Hindi', 'hi'), ('Malayalam', 'ml'), ('Tamil', 'ta'), ('Arabic', 'ar'),
             ('Portuguese', 'pt'), ('Italian', 'it'), ('Mandarin', 'zh')]
ROOM_TYPES = [('Casual chat', 'Free conversation, any topic'), ('Practice drills', 'Structured speaking practice'),
              ('Debate', 'Pick a side and argue it'), ('Exam prep', 'IELTS, DELE, JLPT and friends')]
TAGS = [('Beginner', '#4BC58E'), ('Intermediate', '#FFB030'), ('Advanced', '#FF5B2E'), ('Slow speakers welcome', '#7AB8FF')]


class Command(BaseCommand):
    help = 'Seed local development data.'

    def handle(self, *args, **opts):
        if not settings.DEBUG:
            raise CommandError('seed_demo only runs with DEBUG=True.')
        User = get_user_model()

        for name, code in LANGUAGES:
            Language.objects.get_or_create(code=code, defaults={'name': name})
        for name, desc in ROOM_TYPES:
            RoomType.objects.get_or_create(name=name, defaults={'description': desc})
        for name, color in TAGS:
            Tag.objects.get_or_create(name=name, defaults={'color': color})

        if not User.objects.filter(email='admin@parley.local').exists():
            User.objects.create_superuser(email='admin@parley.local', username='admin', password=ADMIN_PASSWORD, is_verified=True)

        users = []
        for name in DEMO_USERS:
            user, created = User.objects.get_or_create(
                email=f'{name}@parley.local', defaults={'username': name, 'is_verified': True},
            )
            if created:
                user.set_password(DEMO_PASSWORD)
                user.save()
            users.append(user)

        if not Room.objects.filter(title='Café con charla', status='live').exists():
            Room.objects.create(
                host=users[0], title='Café con charla', description='Relaxed Spanish practice. All levels welcome.',
                room_type=RoomType.objects.get(name='Casual chat'), language=Language.objects.get(code='es'),
                max_participants=6, status='live', started_at=timezone.now(),
            )

        self.stdout.write(self.style.SUCCESS(
            f'Seeded. Demo logins: {", ".join(u.email for u in users)} / password in seed_demo.py'
        ))
