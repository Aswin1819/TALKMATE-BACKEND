"""ASGI entrypoint: HTTP via Django, WebSockets via Channels."""

import os

from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

from django.core.asgi import get_asgi_application  # noqa: E402

# Set up Django before importing anything that touches models.
django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import AllowedHostsOriginValidator  # noqa: E402

from apps.rooms.middleware import JWTAuthMiddleware  # noqa: E402
from apps.rooms.routing import websocket_urlpatterns as room_ws  # noqa: E402
from apps.users.routing import websocket_urlpatterns as user_ws  # noqa: E402

application = ProtocolTypeRouter({
    'http': django_asgi_app,
    'websocket': AllowedHostsOriginValidator(
        JWTAuthMiddleware(URLRouter(room_ws + user_ws))
    ),
})
