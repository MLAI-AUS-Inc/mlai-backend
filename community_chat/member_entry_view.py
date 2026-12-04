from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from django.views.decorators.vary import vary_on_headers

from .account_cookies import REFRESH_COOKIE
from .account_sessions import browser_entry_initial


@never_cache
@vary_on_headers("Cookie", "Origin")
@require_safe
def member_entry_status(request):
    public_origin = settings.DEFAULT_FRONTEND_URL.rstrip("/")
    allowed = {public_origin}
    if public_origin in {"https://mlai.au", "https://www.mlai.au"}:
        allowed.update({"https://mlai.au", "https://www.mlai.au"})
    if request.headers.get("Origin") not in allowed:
        return JsonResponse({"signedIn": False}, status=403)
    initial = browser_entry_initial(request.COOKIES.get(REFRESH_COOKIE))
    if initial is None:
        return JsonResponse({"signedIn": False})
    return JsonResponse({"signedIn": True, "initial": initial})
