from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from django.contrib.auth.models import AnonymousUser
import logging

logger = logging.getLogger(__name__)

class CookieJWTAuthentication(JWTAuthentication):

    
    def authenticate(self, request):
        # First try the default method (Authorization header)
        header_auth = super().authenticate(request)
        if header_auth is not None:
            return header_auth
        
        # If no header auth, try cookie auth
        # One browser can hold a user and an admin session at once; admin
        # endpoints must act as the admin, everything else as the user.
        names = ('access_token', 'admin_access_token')
        if request.path.startswith('/api/admin/'):
            names = names[::-1]
        raw_token = next((request.COOKIES[n] for n in names if request.COOKIES.get(n)), None)
        if raw_token is None:
            logger.info("No access_token or admin_access_token cookie found")
            return None
            
            
        try:
            # Validate the token
            validated_token = self.get_validated_token(raw_token)
            user = self.get_user(validated_token)
            logger.info(f"Cookie auth successful for user: {user}")
            return (user, validated_token)
        except Exception as e:
            logger.info(f"Cookie auth failed: {e}")
            return None
        