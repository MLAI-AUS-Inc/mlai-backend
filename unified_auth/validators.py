"""Project authorization policy layered on Django OAuth Toolkit."""
from django.contrib.auth import get_user_model
from django.db import transaction
from oauthlib.oauth2 import AccessDeniedError, InvalidGrantError
from oauth2_provider.oauth2_validators import OAuth2Validator

from .redirects import valid_redirect


class UnifiedOAuthValidator(OAuth2Validator):
    """Project policy only; DOT owns protocol, PKCE, replay and token lifecycle."""
    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        return valid_redirect(redirect_uri) and super().validate_redirect_uri(
            client_id, redirect_uri, request, *args, **kwargs)

    def get_default_redirect_uri(self, client_id, request, *args, **kwargs):
        uri = super().get_default_redirect_uri(client_id, request, *args, **kwargs)
        return uri if valid_redirect(uri) else None

    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        return grant_type in {'authorization_code', 'refresh_token'} and super().validate_grant_type(
            client_id, grant_type, client, request, *args, **kwargs)

    def validate_response_type(self, client_id, response_type, client, request, *args, **kwargs):
        return response_type == 'code' and super().validate_response_type(
            client_id, response_type, client, request, *args, **kwargs)

    def validate_bearer_token(self, token, scopes, request):
        return (super().validate_bearer_token(token, scopes, request)
                and request.user is not None and request.user.is_active)

    @staticmethod
    def _locked_account(user):
        # Compare the authenticated request with the account after any concurrent
        # change has committed. Keep the row locked through the toolkit write.
        current = get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        if (current is None or not current.is_active or
                current.get_session_auth_hash() != user.get_session_auth_hash()):
            return None
        return current

    @transaction.atomic
    def save_authorization_code(self, client_id, code, request, *args, **kwargs):
        current = self._locked_account(request.user)
        if current is None:
            raise AccessDeniedError(state=request.state, description='Account authorization changed.')
        request.user = current
        return super().save_authorization_code(client_id, code, request, *args, **kwargs)

    @transaction.atomic
    def save_bearer_token(self, token, request, *args, **kwargs):
        current = self._locked_account(request.user)
        if current is None:
            raise InvalidGrantError(description='Account authorization changed.')
        request.user = current
        return super().save_bearer_token(token, request, *args, **kwargs)
