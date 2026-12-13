"""Match Linear and Plane people to MLAI accounts for the work-tracking import.

Someone's Linear or Plane email can differ from their MLAI email. An operator
records the other address as a verified ``UserEmailAlias``, and this lookup
counts it, so the importer attributes their history to them instead of to an
anonymous ``linear:<id>``. Each matched person also needs a verified MLAI Chat
device key before cutover; ``device_keys`` is empty until they sign in.
"""

from dataclasses import dataclass, field
from typing import Optional

from core.models import User, UserEmailAlias

from .models import CommunityChatDevice, DeviceBindingStatus


@dataclass
class TrackerPerson:
    email: str
    user_id: Optional[int] = None
    profile_id: Optional[str] = None
    via_alias: bool = False
    device_keys: list[str] = field(default_factory=list)

    @property
    def matched(self) -> bool:
        return self.user_id is not None


def resolve_tracker_people(emails):
    """Resolve each email to an active MLAI account, counting verified aliases."""
    people = []
    for raw in emails:
        email = User.objects.normalize_email(str(raw or "").strip())
        person = TrackerPerson(email=email)
        people.append(person)
        if not email:
            continue
        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user is None:
            alias = (
                UserEmailAlias.objects.select_related("user")
                .filter(email__iexact=email, verified_at__isnull=False, user__is_active=True)
                .first()
            )
            user = alias.user if alias else None
            person.via_alias = user is not None
        if user is None:
            continue
        person.user_id = user.pk
        person.profile_id = str(user.community_chat_profile_id)
        person.device_keys = list(
            CommunityChatDevice.objects.filter(
                user=user,
                status=DeviceBindingStatus.VERIFIED,
                revoked_at__isnull=True,
            )
            .order_by("created_at")
            .values_list("public_key", flat=True)
        )
    return people
