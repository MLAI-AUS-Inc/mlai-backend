"""Select the existing purchase-link policy without discarding Chat credentials."""

from rest_framework.exceptions import AuthenticationFailed

from community_chat.account_cookies import ACCESS_COOKIE
from community_chat.account_sessions import ACCESS_TOKEN_PREFIX
from community_chat.authentication import CommunityChatAccountAuthentication
from core.authentication import CustomJWTAuthentication


class RequiredChatPurchaseAuthentication(CommunityChatAccountAuthentication):
    """An explicitly selected Chat credential must never become anonymous access."""

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            raise AuthenticationFailed("Use a valid MLAI Chat account session.")
        return result


def purchase_link_authenticators(request):
    """Keep explicit JWT precedence; gate present Chat cookies even when empty.

    Anonymous and legacy website purchase links retain their existing policy.
    Chat callers use standard community admission, never the pending-founder
    exception. Once authenticated, views scope those purchases to the account.
    """
    header = request.headers.get("Authorization", "")
    chat_bearer = header.startswith(f"Bearer {ACCESS_TOKEN_PREFIX}")
    if header.startswith("Bearer ") and not chat_bearer:
        return [CustomJWTAuthentication()]
    if chat_bearer or ACCESS_COOKIE in request.COOKIES:
        return [RequiredChatPurchaseAuthentication()]
    return [CustomJWTAuthentication()]
