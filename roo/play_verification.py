"""Server-only Play Publisher requests. Never persist/log raw purchase tokens."""
import hashlib
import re
from dataclasses import dataclass
from urllib.parse import quote

from django.conf import settings
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

from mlai.staging_integrations import is_isolated_staging

BASE = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications/au.mlai.chat/purchases"
PRODUCTS = {f"au.mlai.chat.roo.digital.{n}": n * 1_000_000 for n in (10, 20, 50)}
TOKEN = re.compile(r"[A-Za-z0-9_.~+=/-]{10,4096}")


class Unavailable(Exception):
    """Retry later without changing the purchase."""


class InvalidPurchase(Exception):
    """The receipt cannot be accepted for this account."""


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def binding(user):
    return digest(f"au.mlai.chat:play:v1:{user.community_chat_profile_id}")


def configured():
    return bool(settings.MLAI_PLAY_CREDENTIALS_FILE) and not is_isolated_staging()


def _call(path, *, post=False, params=None):
    if not configured():
        raise Unavailable
    try:
        creds = Credentials.from_service_account_file(
            settings.MLAI_PLAY_CREDENTIALS_FILE,
            scopes=["https://www.googleapis.com/auth/androidpublisher"],
        )
        with AuthorizedSession(creds) as session:
            response = session.request(
                "POST" if post else "GET", BASE + path, params=params,
                timeout=(4, 12), allow_redirects=False,
            )
            if response.status_code in (400, 404, 410) and not post:
                raise InvalidPurchase("play_invalid_token")
            if response.status_code not in (200, 204):
                raise Unavailable
            if post:
                return None
            result = response.json()
            if not isinstance(result, dict):
                raise Unavailable
            return result
    except InvalidPurchase:
        raise
    except Exception:
        # Transport exceptions can contain the entire token-bearing URL.
        raise Unavailable from None


def _path(product, token):
    if product not in PRODUCTS or not TOKEN.fullmatch(token):
        raise InvalidPurchase("play_invalid_request")
    return f"/products/{product}/tokens/{quote(token, safe='')}"


@dataclass(frozen=True)
class Receipt:
    fingerprint: str
    product: str
    owner: str
    test: bool
    consumed: bool


def verify(product, token):
    data = _call(_path(product, token))
    if data.get("productId", product) != product or data.get("purchaseToken", token) != token:
        raise InvalidPurchase("play_receipt_mismatch")
    if type(data.get("purchaseState")) is not int or data["purchaseState"] != 0:
        raise InvalidPurchase("play_not_purchased")
    consumption = data.get("consumptionState")
    if type(consumption) is not int or consumption not in (0, 1):
        raise InvalidPurchase("play_invalid_state")
    for key in ("quantity", "refundableQuantity"):
        count = data.get(key, 1)
        if type(count) is not int or count != 1:
            raise InvalidPurchase("play_invalid_quantity")
    if "purchaseType" in data and (type(data["purchaseType"]) is not int or data["purchaseType"] != 0):
        raise InvalidPurchase("play_invalid_type")
    owner = data.get("obfuscatedExternalAccountId")
    if not isinstance(owner, str) or not re.fullmatch("[0-9a-f]{64}", owner):
        raise InvalidPurchase("play_account_mismatch")
    return Receipt(digest(token), product, owner, "purchaseType" in data, bool(consumption))


def consume(product, token):
    _call(_path(product, token) + ":consume", post=True)


def voided_tokens():
    """Read the full rolling 30-day window, following all server pages."""
    params = {"type": 0, "maxResults": 1000}
    while True:
        data = _call("/voidedpurchases", params=params)
        for item in data.get("voidedPurchases", []):
            token = item.get("purchaseToken")
            if not token:
                raise Unavailable
            yield digest(token)
        page = data.get("tokenPagination", {}).get("nextPageToken")
        if not page:
            break
        params = {"token": page}
