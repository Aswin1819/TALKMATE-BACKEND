"""Create verified throwaway users for local testing.

    python manage.py create_test_users --count 5

Usernames are random; all share TEST_PASSWORD below. DEBUG only.
"""
import random

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

TEST_PASSWORD = 'parley-test-1'
FIRST = ['arjun', 'sofia', 'yuki', 'omar', 'lena', 'diego', 'priya', 'noah', 'mei', 'tariq', 'ines', 'ravi', 'chloe', 'kofi']


class Command(BaseCommand):
    help = 'Create random verified test users.'

    def add_arguments(self, parser):
        parser.add_argument('--count', type=int, default=5)

    def handle(self, *args, count, **opts):
        if not settings.DEBUG:
            raise CommandError('create_test_users only runs with DEBUG=True.')
        User = get_user_model()
        made = []
        for _ in range(count):
            for _attempt in range(20):
                name = f'{random.choice(FIRST)}{random.randint(10, 99)}'
                if not User.objects.filter(username=name).exists():
                    break
            user = User.objects.create_user(
                email=f'{name}@test.parley.local', username=name, password=TEST_PASSWORD, is_verified=True,
            )
            made.append(user.email)
        self.stdout.write(self.style.SUCCESS('Created:\n  ' + '\n  '.join(made)))
        self.stdout.write('Password: see TEST_PASSWORD in create_test_users.py')
