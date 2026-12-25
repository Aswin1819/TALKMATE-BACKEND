from django.db import models
from django.contrib.auth import get_user_model
from apps.users.models import Language
import uuid
from django.contrib.auth.hashers import make_password, check_password


User = get_user_model()

# Create your models here.
class Tag(models.Model):
    name = models.CharField(max_length=30)
    color = models.CharField(max_length=7, default='#ffffff')

class RoomType(models.Model):
    name = models.CharField(max_length=30)
    description = models.TextField(blank=True)
    
# Full mesh: each person uploads to everyone else, so rooms stay small.
ROOM_MIN_SIZE = 2
ROOM_MAX_SIZE = 8


class Room(models.Model):
    STATUS_CHOICES = [
        ('live', 'Live'),
        ('ended', 'Ended'),
        ('scheduled', 'Scheduled')
    ]

    uuid = models.UUIDField(default=uuid.uuid4, unique=True)
    host = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='hosted_rooms')
    title = models.CharField(max_length=100)
    description = models.TextField(blank=True)

    room_type = models.ForeignKey(RoomType, on_delete=models.SET_NULL, null=True)
    language = models.ForeignKey(Language, on_delete=models.SET_NULL, null=True)
    tags = models.ManyToManyField(Tag, blank=True)

    max_participants = models.IntegerField(default=6)
    is_private = models.BooleanField(default=False)
    password = models.CharField(max_length=250, blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='live', db_index=True)
    is_deleted = models.BooleanField(default=False, db_index=True)
    
    class Meta:
        indexes = [
            models.Index(fields=['status', 'is_deleted']),
        ]
    
    def set_password(self,raw_password):
        self.password = make_password(raw_password)
        
    def check_password(self, raw_password):
        return check_password(raw_password,self.password)


class RoomParticipant(models.Model):
    class Role(models.TextChoices):
        HOST = 'host', 'Host'
        COHOST = 'cohost', 'Co-host'
        PARTICIPANT = 'participant', 'Participant'

    
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='participants')
    role = models.CharField(max_length=20, choices=Role.choices, default='participant', db_index=True)

    joined_at = models.DateTimeField(auto_now_add=True, db_index=True)
    left_at = models.DateTimeField(null=True, blank=True, db_index=True)

    is_muted = models.BooleanField(default=False)
    hand_raised = models.BooleanField(default=False)
    video_enabled = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=['room', 'user']),
        ]

class Message(models.Model):
    MESSAGE_TYPES = [
        ('text', 'Text'),
        ('emoji', 'Emoji'),
        ('system', 'System')
    ]

    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='messages')
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    content = models.TextField()
    message_type = models.CharField(max_length=10, choices=MESSAGE_TYPES, default='text')
    sent_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_deleted = models.BooleanField(default=False, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=['room', 'sent_at']),
        ]
    
    
class ReportedRoom(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('resolved', 'Resolved'),
        ('dismissed', 'Dismissed'),
        ('suspend', 'suspend'),
    ]
    
    REASON_CHOICES = [
        ('spam', 'Spam or unwanted messages'),
        ('misbehavior', 'Inappropriate behavior'),
        ('harassment', 'Harassment or bullying'),
        ('inappropriate_content', 'Inappropriate content'),
        ('fake_identity', 'Fake identity or impersonation'),
        ('disruptive', 'Disrupting conversations'),
        ('hate_speech', 'Hate speech or discrimination'),
        ('other', 'Other (please specify)')
    ]

    room = models.ForeignKey(Room, on_delete=models.CASCADE)
    reported_by = models.ForeignKey(User, related_name='reports_made', on_delete=models.SET_NULL, null=True)
    reported_user = models.ForeignKey(User, related_name='reports_received', on_delete=models.SET_NULL, null=True)
    reason = models.CharField(max_length=50, choices=REASON_CHOICES)  # Changed from TextField
    custom_description = models.TextField(blank=True, null=True)  # New field
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True)

    def __str__(self):
        return f"Report on {self.reported_user} by {self.reported_by} in {self.room}"


class UserActivity(models.Model):
    user = models.ForeignKey(User,on_delete=models.CASCADE)
    date = models.DateField()
    xp_earned = models.IntegerField(default=0)
    practice_minutes = models.IntegerField(default=0)
    
    class Meta:
        unique_together = ('user','date')