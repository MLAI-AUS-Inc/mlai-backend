"""Attendee identities for the Roo coworking batch API and its receipts."""

import re
from uuid import UUID

from core.models import User

from .services import CoworkingBatchBookingError

PROFILE_PREFIX = 'profile:'


def _profile_target_key(profile_id: str | UUID) -> str:
    return f'{PROFILE_PREFIX}{profile_id}'


def profile_id_from_target_key(key: str) -> str | None:
    if key.startswith(PROFILE_PREFIX):
        return key.removeprefix(PROFILE_PREFIX)
    return None


def target_key_from_result(row: dict) -> str:
    return row.get('slack_user_id') or _profile_target_key(row['profile_id'])


def result_identity_for_target(key: str) -> dict[str, str]:
    profile_id = profile_id_from_target_key(key)
    if profile_id is not None:
        return {'profile_id': profile_id}
    return {'slack_user_id': key}


def parse_target_keys(raw_keys: object) -> list[str]:
    if not isinstance(raw_keys, list) or not raw_keys:
        raise ValueError('target_user_keys must be a nonempty list')
    keys = []
    for key in raw_keys:
        if not isinstance(key, str):
            raise ValueError('Use valid Slack user IDs or MLAI profile IDs')
        profile_id = profile_id_from_target_key(key)
        if profile_id is not None:
            try:
                key = _profile_target_key(UUID(profile_id))
            except ValueError:
                raise ValueError('Use valid MLAI profile IDs') from None
        elif not re.fullmatch(r'[UW][A-Z0-9]+', key):
            raise ValueError('Use valid Slack user IDs or MLAI profile IDs')
        keys.append(key)
    return list(dict.fromkeys(keys))


def resolve_batch_attendees(target_keys: list[str]) -> dict[str, User]:
    """Resolve every key to an active account before any booking writes."""
    slack_ids = []
    profile_ids = []
    for key in target_keys:
        profile_id = profile_id_from_target_key(key)
        if profile_id is None:
            slack_ids.append(key)
        else:
            profile_ids.append(profile_id)

    users_by_key = {
        user.slack_id: user
        for user in User.objects.filter(slack_id__in=slack_ids, is_active=True)
    }
    missing_slack_ids = [slack_id for slack_id in slack_ids if slack_id not in users_by_key]
    if missing_slack_ids:
        raise CoworkingBatchBookingError(
            'One or more target users need to link their Slack account first',
            errors=[
                {'slack_user_id': slack_id, 'error': 'Please link your Slack account first'}
                for slack_id in missing_slack_ids
            ],
        )

    users_by_key.update({
        _profile_target_key(user.community_chat_profile_id): user
        for user in User.objects.filter(community_chat_profile_id__in=profile_ids, is_active=True)
    })
    if users_by_key.keys() != set(target_keys):
        raise CoworkingBatchBookingError('No active MLAI account matches one or more attendees')
    if len({user.pk for user in users_by_key.values()}) != len(users_by_key):
        raise CoworkingBatchBookingError('Select each attendee using only one identity')
    return users_by_key
