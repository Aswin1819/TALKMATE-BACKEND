# rooms/views.py
from rest_framework import generics, status,viewsets
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.db.models import Q
from rest_framework.exceptions import ValidationError as DRFValidationError
from .models import Room, RoomParticipant, Message, Tag, RoomType
from .serializers import (
    RoomSerializer, CreateRoomSerializer, RoomParticipantSerializer,
    MessageSerializer, TagSerializer, RoomTypeSerializer,ReportedRoomSerializer,
    EditRoomSerializer

)
import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from . import services
logger = logging.getLogger(__name__)

User = get_user_model()


def with_active_participants(queryset):
    """Prefetch live participants so room cards don't cost a query each."""
    from django.db.models import Prefetch
    return queryset.prefetch_related(Prefetch(
        'participants',
        queryset=RoomParticipant.objects.filter(left_at__isnull=True)
        .select_related('user__userprofile').order_by('joined_at'),
        to_attr='active_participants',
    ))


def broadcast(room_id, type_, **fields):
    async_to_sync(get_channel_layer().group_send)(
        f'room_{room_id}',
        {'type': 'evt.forward', 'exclude': None, 'payload': {'type': type_, **fields}},
    )

class LiveRoomsListView(generics.ListAPIView):
    """
    Get all live rooms visible to users
    """
    serializer_class = RoomSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        logger.info(f"Fetching live rooms for user %s",self.request.user)
        queryset = Room.objects.filter(
            status='live',
            # is_private=False,
            is_deleted=False
        ).select_related('host', 'host__userprofile', 'room_type', 'language').prefetch_related('tags')
        queryset = with_active_participants(queryset)
        
        # Filter by language if provided
        language = self.request.query_params.get('language')
        if language:
            queryset = queryset.filter(language_id=language)
        
        # Filter by room type if provided
        room_type = self.request.query_params.get('room_type')
        if room_type:
            queryset = queryset.filter(room_type_id=room_type)
        
        # Search by title
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search) | Q(description__icontains=search)
            )
        
        return queryset.order_by('-created_at')



class CreateRoomView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        create_serializer = CreateRoomSerializer(data=request.data)
        create_serializer.is_valid(raise_exception=True)
        room = create_serializer.save(host=request.user, started_at=timezone.now(), status='live')
        services.join(request.user, room.id)  # also leaves any other room
        return Response(RoomSerializer(room).data, status=status.HTTP_201_CREATED)


class EditRoomView(generics.UpdateAPIView):
    serializer_class = EditRoomSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        room_id = self.kwargs['room_id']
        room = get_object_or_404(Room,id=room_id,host=self.request.user)
        return room
    
    def perform_update(self, serializer):
        user = self.request.user
        is_private = self.request.data.get('is_private', None)
        if is_private and not user.userprofile.is_premium:
            raise DRFValidationError("Only premium users can create private rooms")
        serializer.save()

    def patch(self, request, *args, **kwargs):
        response = super().patch(request, *args, **kwargs)
        room = self.get_object()
        return Response(RoomSerializer(room).data)


class RoomDetailView(generics.RetrieveAPIView):
    """
    Get room details
    """
    serializer_class = RoomSerializer
    permission_classes = [IsAuthenticated]
    
    def get_object(self):
        room_id = self.kwargs['room_id']
        return get_object_or_404(Room, id=room_id, status='live')

class JoinRoomView(APIView):
    """Admission ticket: checks the password; the WebSocket does the live join."""
    permission_classes = [IsAuthenticated]

    def post(self, request, room_id):
        room = get_object_or_404(Room, id=room_id, status='live', is_deleted=False)
        if room.is_private and room.host_id != request.user.id:
            password = request.data.get('password')
            if not password or not room.check_password(password):
                return Response({'error': 'Invalid password'}, status=403)
            RoomParticipant.objects.get_or_create(
                user=request.user, room=room,
                defaults={'role': 'participant', 'left_at': timezone.now()},
            )
        admission = services.check_admission(request.user, room.id)
        if not admission.ok:
            return Response({'error': admission.reason.replace('_', ' ').capitalize()}, status=403)
        return Response({'message': 'Admitted', 'room_id': room.id})


class RecentlyJoinedRoomsView(APIView):
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        user = request.user

        recent = RoomParticipant.objects.filter(
            user=user, room__status='live', room__is_deleted=False,
        ).order_by('-joined_at').values_list('room_id', flat=True)[:20]
        room_ids = list(dict.fromkeys(recent))[:3]
        rooms = with_active_participants(
            Room.objects.filter(id__in=room_ids).select_related('host__userprofile', 'room_type', 'language').prefetch_related('tags')
        )
        serializer = RoomSerializer(sorted(rooms, key=lambda r: room_ids.index(r.id)), many=True)
        return Response(serializer.data)



class SuggestedRoomsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        # Exclude rooms the user is already a participant in
        joined_room_ids = RoomParticipant.objects.filter(
            user=user
            ).values_list('room_id', flat=True)
        rooms = with_active_participants(Room.objects.filter(
            status='live',
            is_deleted=False
        ).exclude(id__in=joined_room_ids).select_related('host__userprofile', 'room_type', 'language')
            .prefetch_related('tags').order_by('-created_at'))[:6]
        serializer = RoomSerializer(rooms, many=True)
        return Response(serializer.data)



class LeaveRoomView(APIView):
    """Fallback for clients that cannot close the socket cleanly. Idempotent."""
    permission_classes = [IsAuthenticated]

    def post(self, request, room_id):
        result = services.leave(request.user, room_id)
        broadcast(room_id, 'peer_left', user_id=request.user.id)
        if result['new_host_id']:
            broadcast(room_id, 'host_changed', user_id=result['new_host_id'])
        return Response({'message': 'Left room.'})


class RoomParticipantsView(generics.ListAPIView):
    """
    Get room participants
    """
    serializer_class = RoomParticipantSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        room_id = self.kwargs['room_id']
        return RoomParticipant.objects.filter(
            room_id=room_id,
            left_at__isnull=True
        ).select_related('user', 'user__userprofile')

class RoomMessagesView(generics.ListAPIView):
    """
    Get room messages
    """
    serializer_class = MessageSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        room_id = self.kwargs['room_id']
        return Message.objects.filter(
            room_id=room_id,
            is_deleted=False
        ).select_related('user').order_by('-sent_at')[:50]

class MyRoomsView(generics.ListAPIView):
    """
    Get user's hosted rooms
    """
    serializer_class = RoomSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        return with_active_participants(
            Room.objects.filter(host=self.request.user)
            .select_related('host__userprofile', 'room_type', 'language')
            .prefetch_related('tags')
            .order_by('-created_at')
        )

class EndRoomView(APIView):
    """End a room (host only) and tell everyone in it."""
    permission_classes = [IsAuthenticated]

    def post(self, request, room_id):
        room = get_object_or_404(Room, id=room_id, host=request.user)
        if room.status != 'live':
            return Response({'error': 'Room is not live'}, status=status.HTTP_400_BAD_REQUEST)
        now = timezone.now()
        room.status, room.ended_at = 'ended', now
        room.save(update_fields=['status', 'ended_at'])
        for p in RoomParticipant.objects.filter(room=room, left_at__isnull=True).select_related('user'):
            services.leave(p.user, room.id)
        broadcast(room.id, 'room_ended')
        return Response({'message': 'Room ended successfully'})


class IceServersView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({'ice_servers': services.ice_servers(request.user.id)})


class TagViewSet(viewsets.ModelViewSet):
    queryset = Tag.objects.all()
    serializer_class = TagSerializer
    permission_classes = [IsAuthenticated]

class RoomTypeViewSet(viewsets.ModelViewSet):
    queryset = RoomType.objects.all()
    serializer_class = RoomTypeSerializer
    permission_classes = [IsAuthenticated]


class ReportUserView(generics.CreateAPIView):
    serializer_class = ReportedRoomSerializer
    permission_classes = [IsAuthenticated]

    def perform_create(self, serializer):
        room_id = self.kwargs['room_id']
        reported_user_id = self.kwargs['user_id']
        
        try:
            room = Room.objects.get(id=room_id)
            reported_user = User.objects.get(id=reported_user_id)
            
            # Check if reported user is actually in the room
            if not room.participants.filter(user_id=reported_user_id).exists():
                raise DRFValidationError("Reported user is not in this room")
                
            # Check if user is reporting themselves
            if reported_user_id == self.request.user.id:
                raise DRFValidationError("You cannot report yourself")
                
        except Room.DoesNotExist:
            raise DRFValidationError("Room not found")
        except User.DoesNotExist:
            raise DRFValidationError("Reported user not found")
        
        serializer.save(
            room=room,
            reported_by=self.request.user,
            reported_user=reported_user,  # Use the User object, not ID
            status='pending'
        )

