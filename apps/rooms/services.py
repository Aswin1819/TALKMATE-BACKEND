"""Room membership logic shared by the REST views and the WebSocket consumer.

All functions here are synchronous and touch the database; the consumer
wraps them with ``database_sync_to_async``.
"""

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Message, Room, RoomParticipant, UserActivity

XP_PER_MINUTE = 20
XP_PER_LEVEL = 1000


@dataclass
class Admission:
    ok: bool
    reason: str = ''


def turn_credentials(user_id, now=None):
    """Short-lived TURN login in coturn's ``use-auth-secret`` format.

    The TURN server recomputes the password from the shared secret, so
    nothing is stored and a leaked login stops working at its expiry.
    """
    expiry = int((now or time.time()) + settings.TURN_TTL)
    username = f'{expiry}:{user_id}'
    digest = hmac.new(settings.TURN_SECRET.encode(), username.encode(), hashlib.sha1).digest()
    return username, base64.b64encode(digest).decode()


def ice_servers(user_id=None):
    servers = [{'urls': list(settings.STUN_URLS)}] if settings.STUN_URLS else []
    turn_urls = [u.strip() for u in settings.TURN_URL.split(',') if u.strip()]
    if turn_urls and settings.TURN_SECRET and user_id is not None:
        username, credential = turn_credentials(user_id)
        servers.append({'urls': turn_urls, 'username': username, 'credential': credential})
    elif turn_urls and settings.TURN_USERNAME:
        servers.append({'urls': turn_urls, 'username': settings.TURN_USERNAME,
                        'credential': settings.TURN_CREDENTIAL})
    return servers


def participant_payload(p: RoomParticipant) -> dict:
    profile = getattr(p.user, 'userprofile', None)
    return {
        'user_id': p.user_id,
        'username': p.user.username,
        'avatar': getattr(profile, 'avatar', None),
        'role': p.role,
        'is_muted': p.is_muted,
        'video_enabled': p.video_enabled,
        'hand_raised': p.hand_raised,
        'joined_at': p.joined_at.isoformat(),
    }


def active_participants(room_id) -> list[dict]:
    qs = (
        RoomParticipant.objects
        .filter(room_id=room_id, left_at__isnull=True)
        .select_related('user', 'user__userprofile')
        .order_by('joined_at')
    )
    return [participant_payload(p) for p in qs]


def check_admission(user, room_id) -> Admission:
    room = Room.objects.filter(id=room_id, status='live', is_deleted=False).first()
    if room is None:
        return Admission(False, 'room_not_found')
    if was_removed(room.id, user.id):
        return Admission(False, 'removed')

    already_in = RoomParticipant.objects.filter(room=room, user=user).exists()
    # Private rooms: the REST join endpoint checks the password and creates
    # the participant row; the socket only admits people who passed it.
    if room.is_private and not already_in and room.host_id != user.id:
        return Admission(False, 'password_required')

    active = (
        RoomParticipant.objects
        .filter(room=room, left_at__isnull=True)
        .exclude(user=user)
        .count()
    )
    if active >= room.max_participants:
        return Admission(False, 'room_full')
    return Admission(True)


@transaction.atomic
def leave_other_rooms(user, keep_room_id=None):
    """One room at a time: close any other active participation."""
    others = RoomParticipant.objects.select_for_update().filter(user=user, left_at__isnull=True)
    if keep_room_id is not None:
        others = others.exclude(room_id=keep_room_id)
    for p in others:
        _close_participation(p)
        _maybe_hand_over_host(p.room, user)


class RoomFull(Exception):
    pass


@transaction.atomic
def join(user, room_id) -> dict:
    room = Room.objects.select_for_update().get(id=room_id)
    # check_admission ran before this lock; two people racing for the last
    # seat could both have passed it, so count again while holding the room.
    others = RoomParticipant.objects.filter(room=room, left_at__isnull=True).exclude(user=user).count()
    if others >= room.max_participants:
        raise RoomFull()
    leave_other_rooms(user, keep_room_id=room.id)

    participant = (
        RoomParticipant.objects
        .filter(user=user, room=room)
        .order_by('-joined_at')
        .first()
    )
    now = timezone.now()
    if participant is None:
        participant = RoomParticipant.objects.create(user=user, room=room)
    if participant.left_at is not None or participant.joined_at is None:
        participant.joined_at = now
    participant.left_at = None
    participant.is_muted = True
    participant.video_enabled = False
    participant.hand_raised = False
    participant.role = 'host' if room.host_id == user.id else (
        participant.role if participant.role != 'host' else 'participant'
    )
    participant.save()
    return participant_payload(participant)


@transaction.atomic
def leave(user, room_id) -> dict:
    """Mark the user as gone. Returns {'new_host_id': id|None, 'room_ended': bool}."""
    participant = (
        RoomParticipant.objects.select_for_update()
        .filter(user=user, room_id=room_id, left_at__isnull=True)
        .first()
    )
    if participant is None:
        return {'new_host_id': None, 'room_ended': False}
    _close_participation(participant)
    return _maybe_hand_over_host(participant.room, user)


def _close_participation(participant: RoomParticipant):
    now = timezone.now()
    participant.left_at = now
    participant.hand_raised = False
    participant.save(update_fields=['left_at', 'hand_raised'])

    minutes = max(1, int((now - participant.joined_at).total_seconds() // 60))
    xp = minutes * XP_PER_MINUTE

    profile = getattr(participant.user, 'userprofile', None)
    if profile is not None:
        profile.total_speak_time = (profile.total_speak_time or timedelta()) + timedelta(minutes=minutes)
        profile.xp = (profile.xp or 0) + xp
        profile.level = profile.xp // XP_PER_LEVEL + 1
        profile.total_rooms_joined = (profile.total_rooms_joined or 0) + 1
        profile.save(update_fields=['total_speak_time', 'xp', 'level', 'total_rooms_joined'])

    activity, _ = UserActivity.objects.get_or_create(user=participant.user, date=now.date())
    activity.xp_earned += xp
    activity.practice_minutes += minutes
    activity.save(update_fields=['xp_earned', 'practice_minutes'])


@transaction.atomic
def transfer_host(room_id, from_user_id, to_user_id) -> bool:
    """Host hands the room to another active participant. False if not allowed."""
    room = Room.objects.select_for_update().filter(id=room_id, status='live', is_deleted=False).first()
    if room is None or room.host_id != from_user_id or from_user_id == to_user_id:
        return False
    target = RoomParticipant.objects.filter(room=room, user_id=to_user_id, left_at__isnull=True).first()
    if target is None:
        return False
    RoomParticipant.objects.filter(room=room, user_id=from_user_id).update(role='participant')
    target.role = 'host'
    target.save(update_fields=['role'])
    room.host_id = to_user_id
    room.save(update_fields=['host'])
    return True


def _maybe_hand_over_host(room: Room, leaving_user) -> dict:
    result = {'new_host_id': None, 'room_ended': False}
    if room.host_id != leaving_user.id:
        return result

    successor = (
        RoomParticipant.objects
        .filter(room=room, left_at__isnull=True)
        .exclude(user=leaving_user)
        .order_by('joined_at')
        .first()
    )
    if successor:
        room.host = successor.user
        room.save(update_fields=['host'])
        successor.role = 'host'
        successor.save(update_fields=['role'])
        RoomParticipant.objects.filter(room=room, user=leaving_user).update(role='participant')
        result['new_host_id'] = successor.user_id
    else:
        room.status = 'ended'
        room.ended_at = timezone.now()
        room.save(update_fields=['status', 'ended_at'])
        result['room_ended'] = True
    return result


def set_flags(user, room_id, **flags):
    """``user`` may be a User or a user id."""
    user_id = getattr(user, 'id', user)
    allowed = {k: bool(v) for k, v in flags.items() if k in {'is_muted', 'video_enabled', 'hand_raised'}}
    if allowed:
        RoomParticipant.objects.filter(user_id=user_id, room_id=room_id, left_at__isnull=True).update(**allowed)


def is_host(user, room_id) -> bool:
    return RoomParticipant.objects.filter(
        user=user, room_id=room_id, left_at__isnull=True, role='host'
    ).exists()


# Removal lasts for the life of the room (rooms are short-lived), so the
# cache is the right home: no migration, and Redis shares it across workers.
REMOVAL_TTL = 6 * 60 * 60


def _removed_key(room_id):
    return f'room:{room_id}:removed'


def mark_removed(room_id, user_id):
    from django.core.cache import cache
    removed = set(cache.get(_removed_key(room_id), ()))
    removed.add(int(user_id))
    cache.set(_removed_key(room_id), removed, REMOVAL_TTL)


def was_removed(room_id, user_id) -> bool:
    from django.core.cache import cache
    return int(user_id) in cache.get(_removed_key(room_id), ())


def save_chat_message(user, room_id, content: str) -> dict:
    message = Message.objects.create(room_id=room_id, user=user, content=content, message_type='text')
    return {
        'message_id': message.id,
        'user_id': user.id,
        'username': user.username,
        'message': content,
        'timestamp': message.sent_at.isoformat(),
    }
