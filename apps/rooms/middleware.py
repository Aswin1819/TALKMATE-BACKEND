from http.cookies import SimpleCookie
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware


def _token_from_scope(scope):
    """Prefer the httpOnly auth cookie; fall back to ?token= for cross-site clients."""
    for name, value in scope.get('headers', []):
        if name == b'cookie':
            jar = SimpleCookie()
            jar.load(value.decode('latin-1'))
            if 'access_token' in jar:
                return jar['access_token'].value
    query = parse_qs(scope.get('query_string', b'').decode())
    return query.get('token', [None])[0]


class JWTAuthMiddleware(BaseMiddleware):
    async def __call__(self, scope, receive, send):
        from django.contrib.auth.models import AnonymousUser
        from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
        from rest_framework_simplejwt.tokens import AccessToken

        scope = dict(scope)
        scope['user'] = AnonymousUser()
        token = _token_from_scope(scope)
        if token:
            try:
                scope['user'] = await self._get_user(AccessToken(token)['user_id'])
            except (InvalidToken, TokenError, KeyError):
                pass
        return await super().__call__(scope, receive, send)

    @database_sync_to_async
    def _get_user(self, user_id):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import AnonymousUser

        user = get_user_model().objects.filter(id=user_id, is_active=True).first()
        return user or AnonymousUser()
