"""Durable account cursor exports, with confirmed/permanent causal settlement."""
import hmac
import re
import time
import uuid
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from integrations.services.slack_dm_mirror import SlackDmMirrorAuthorizationError

KEY = 'message_sync_inbox_exports_v1'
ANCHOR_RETRY_SECONDS = 30
I64_MAX = 2**63 - 1
HEX = re.compile(r'^[0-9a-f]{64}$')


class _AnchorPending(RuntimeError):
    """A known native create still needs its exact Slack timestamp."""


def parse_export(payload):
    """Validate the authenticated callback without trusting IDs as authority."""
    if set(payload) != {'type', 'community_id', 'account_key', 'channel_id', 'op',
                        'read_through_event', 'read_through_us', 'revision'}:
        raise ValueError('invalid_read_cursor')
    if payload['type'] != 'read_cursor' or payload['op'] not in {'read', 'unread'}:
        raise ValueError('invalid_read_cursor')
    result = dict(payload)
    for field in ('community_id', 'channel_id'):
        result[field] = str(uuid.UUID(str(payload[field])))
    if not isinstance(result['account_key'], str) or not HEX.fullmatch(result['account_key']):
        raise ValueError('invalid_read_cursor')
    if result['read_through_event'] is not None and (
        not isinstance(result['read_through_event'], str) or not HEX.fullmatch(result['read_through_event'])
    ):
        raise ValueError('invalid_read_cursor')
    for field in ('revision', 'read_through_us'):
        value = payload[field]
        if not isinstance(value, str) or not re.fullmatch(r'-?[0-9]+', value):
            raise ValueError('invalid_read_cursor')
        result[field] = int(value)
    if not 1 <= result['revision'] <= I64_MAX or not -I64_MAX - 1 <= result['read_through_us'] <= I64_MAX:
        raise ValueError('invalid_read_cursor')
    return result


def room_key(community_id, channel_id):
    return f'{community_id}/{channel_id}'


def coalesce(state, export, *, now):
    """Newest relay revision wins, including explicit unread over an older read."""
    result = dict(state or {})
    key = room_key(export['community_id'], export['channel_id'])
    previous = result.get(key) or {}
    if export['revision'] <= int(previous.get('received') or 0):
        return result, False
    result[key] = {'received': export['revision'], 'applied': int(previous.get('applied') or 0),
                   'pending': {**export, 'requested_at': now, 'due': now}}
    return result, True


def settle(state, key, revision, *, confirmation=None):
    """Release the fence only after confirmation or a permanent give-up."""
    result = dict(state or {})
    previous = dict(result.get(key) or {})
    old_applied = int(previous.get('applied') or 0)
    previous['applied'] = max(int(previous.get('applied') or 0), revision)
    if revision > old_applied:
        previous.pop('confirmed_native', None)
    if confirmation is not None and revision == previous['applied']:
        previous['confirmed_native'] = confirmation
    for field in ('pending', 'waiting_anchor'):
        pending = previous.get(field) or {}
        if int(pending.get('revision') or 0) <= revision:
            previous.pop(field, None)
    previous['received'] = max(int(previous.get('received') or 0), revision)
    result[key] = previous
    return result


def save(connection, state):
    connection.sync_cursor = {**(connection.sync_cursor or {}), KEY: state}
    connection.save(update_fields=['sync_cursor', 'updated_at'])


def give_up_on_disconnect(cursor):
    """Preserve revision fences only; erase source IDs, times and pending work."""
    state = dict((cursor or {}).get(KEY) or {})
    for key, value in list(state.items()):
        state = settle(state, key, int(value.get('received') or 0))
        state[key] = {name: state[key][name] for name in ('received', 'applied')}
    from .inbox_observations import REVISION_KEY
    result = {KEY: state} if state else {}
    revision = (cursor or {}).get(REVISION_KEY)
    if type(revision) is int and 0 < revision <= I64_MAX:
        result[REVISION_KEY] = revision
    return result


def confirmed_read(connection, target, source_ts, *, authority=None):
    """Settle pending exported reads covered by the confirmed Slack frontier."""
    from integrations.services import slack_chat_read_state as reads
    confirmed = reads._timestamp(source_ts)
    if confirmed is None:
        return
    state = dict((connection.sync_cursor or {}).get(KEY) or {})
    changed = False
    for key, value in list(state.items()):
        pending = value.get('pending') or {}
        if (pending.get('op') == 'read' and pending.get('channel_id') == target.channel_id
                and reads._timestamp(pending.get('source_ts')) is not None
                and reads._timestamp(pending['source_ts']) <= confirmed):
            confirmation = native_confirmation(pending, source_ts, authority, target)
            state = settle(state, key, pending['revision'], confirmation=confirmation)
            changed = True
    if changed:
        save(connection, state)


def native_confirmation(pending, source_ts, authority, target):
    """Retain a native boundary only after its exact Slack write is confirmed."""
    from .inbox_observations import timestamp
    if (authority is None or not pending.get('native_source_ts')
            or timestamp(source_ts) != timestamp(pending.get('source_ts'))):
        return None
    native_ts = timestamp(pending['native_source_ts'])
    confirmed_ts = timestamp(source_ts)
    if native_ts is None or confirmed_ts is None:
        return None
    from integrations.services import slack_chat_read_state as reads
    return {'revision': pending['revision'], 'account_key': pending['account_key'],
            'authority': reads._cache_key(authority, target),
            'consent': authority.consent_generation,
            'anchor_slack_us': int(Decimal(native_ts) * 1_000_000),
            'anchor_display_us': pending['read_through_us'] + (pending['op'] == 'unread'),
            'source_us': int(Decimal(confirmed_ts) * 1_000_000)}


def native_source_frontier(state, context, last_read):
    """Map only the confirmed native anchor/before-anchor pair under the probe fence."""
    from .inbox_observations import timestamp
    stamp = timestamp(last_read)
    row = (state or {}).get(room_key(context['community_id'], context['channel_id'])) or {}
    receipt = row.get('confirmed_native') or {}
    revision = receipt.get('revision')
    if (stamp is None or type(revision) is not int
            or revision != row.get('received') or revision != row.get('applied')
            or revision != context['applied_revision']
            or receipt.get('account_key') != context['account_key']
            or receipt.get('authority') != context['authority']
            or receipt.get('consent') != context['consent']
            or any(type(receipt.get(name)) is not int for name in
                   ('anchor_slack_us', 'anchor_display_us', 'source_us'))):
        return stamp, False
    source_us = int(Decimal(stamp) * 1_000_000)
    offset = source_us - receipt['anchor_slack_us']
    display_us = receipt['anchor_display_us'] + offset
    if offset not in (-1, 0) or not 0 <= display_us <= I64_MAX:
        return stamp, False
    return format(Decimal(display_us) / 1_000_000, '.6f'), source_us == receipt['source_us']


def resolve_link_timestamp(links, event_id, frontier_us, *, unread=False):
    """Resolve inbound/native links first, then latest inbound at/before F."""
    candidates = []
    for link in links:
        if getattr(link, 'source_deleted_at', None) or getattr(link, 'destination_deleted_at', None):
            continue
        inbound = link.source_platform == 'slack' and link.destination_platform == 'buzz'
        outgoing = link.source_platform == 'buzz' and link.destination_platform == 'slack'
        if not (inbound or outgoing):
            continue
        stamp = link.source_message_id if inbound else link.destination_message_id
        try:
            value = Decimal(str(stamp))
            if not value.is_finite() or value < 0:
                continue
        except (InvalidOperation, ValueError, TypeError):
            continue
        anchor = link.destination_message_id if inbound else link.source_message_id
        if event_id and anchor == event_id:
            return format(max(Decimal(0), value - (Decimal('0.000001') if unread else 0)), '.6f')
        if inbound and int(value * 1_000_000) <= frontier_us:
            candidates.append(value)
    return format(max(candidates), '.6f') if candidates else '0.000000'


def _candidates(export):
    from integrations.models import CommunityBridgeChannel, SlackDmMirrorConversation, SlackDmMirrorGrant
    private = SlackDmMirrorConversation.objects.select_related('grant__connection').filter(
        mlai_channel_id=export['channel_id']).first()
    if private is not None:
        return [(private.grant, private, None)]
    mapped = CommunityBridgeChannel.objects.filter(
        destination_platform='buzz', destination_channel_id=export['channel_id'], enabled=True).first()
    if mapped is None:
        return []
    return [(grant, None, mapped) for grant in SlackDmMirrorGrant.objects.select_related('connection').filter(
        slack_workspace_id=mapped.slack_workspace_id).order_by('user_id', 'id')]


def _locked_owner_connection(grant):
    """User->all grants->connection lock order also permits permanent settlement."""
    from integrations.models import SlackDmMirrorGrant, ExternalServiceConnection
    get_user_model().objects.select_for_update().get(pk=grant.user_id)
    list(SlackDmMirrorGrant.objects.select_for_update().filter(user_id=grant.user_id).order_by('id'))
    return ExternalServiceConnection.objects.select_for_update().get(pk=grant.connection_id, user_id=grant.user_id)


def public_anchor_resolution(mapped, anchor, frontier_us, *, unread=False, require_native=False):
    """Wait for retryable native deliveries; permanently dead anchors use history."""
    from django.db.models import Q
    from .inbox_observations import timestamp
    from integrations.models import (
        CommunityBridgeDelivery, CommunityBridgeDeliveryStatus, CommunityBridgeMessageLink,
    )
    links = CommunityBridgeMessageLink.objects.filter(
        channel=mapped, source_deleted_at__isnull=True, destination_deleted_at__isnull=True)
    direct = list(links.filter(Q(source_platform='buzz', source_message_id=anchor)
                             | Q(destination_platform='buzz', destination_message_id=anchor))) if anchor else []
    if require_native:
        # Once an outgoing create is known, losing or deleting its link must
        # never turn a deferred read into a write at an unrelated frontier.
        direct = [link for link in direct if link.source_platform == 'buzz'
                  and link.destination_platform == 'slack' and link.source_message_id == anchor
                  and timestamp(link.destination_message_id) is not None]
        if not direct:
            raise _AnchorPending('inbox_delivery_link_pending')
    if not direct and anchor:
        if CommunityBridgeDelivery.objects.filter(
            channel=mapped, source_platform='buzz', source_message_id=anchor, delivery_type='create',
        ).exclude(status__in=[CommunityBridgeDeliveryStatus.COMPLETED, CommunityBridgeDeliveryStatus.DEAD]).exists():
            raise _AnchorPending('inbox_delivery_link_pending')
    inbound = latest_inbound_before(links.filter(source_platform='slack', destination_platform='buzz'), frontier_us) if not direct else None
    ts = resolve_link_timestamp(direct + ([inbound] if inbound else []), anchor, frontier_us, unread=unread)
    native_ts = next((stamp for link in direct
                      if link.source_platform == 'buzz' and link.destination_platform == 'slack'
                      and link.source_message_id == anchor
                      and (stamp := timestamp(link.destination_message_id)) is not None), None)
    return ts, native_ts


def public_anchor_timestamp(mapped, anchor, frontier_us, *, unread=False):
    """Resolve the public Slack timestamp, waiting only for retryable creates."""
    return public_anchor_resolution(mapped, anchor, frontier_us, unread=unread)[0]


def _resolve_anchor(target, export, *, require_native=False):
    """Resolve a currently authorized room, without provider I/O."""
    from integrations.models import CommunityBridgeDeliveryStatus
    from integrations.services.slack_dm_mirror import _current_private_delivery_rows, _slack_destination_message_id
    from .inbox_observations import timestamp
    anchor = export['read_through_event']
    frontier = export['read_through_us']
    unread = export['op'] == 'unread'
    private = target.conversation
    if private is None:
        return public_anchor_resolution(target.bridge, anchor, frontier, unread=unread, require_native=require_native)
    if require_native:
        # A deferred native post must resolve through the outgoing create in
        # the same audience, never an inbound display-time approximation.
        outgoing = _current_private_delivery_rows(private).filter(
            source_platform='buzz', source_message_id=anchor, operation='create',
            status=CommunityBridgeDeliveryStatus.COMPLETED,
        ).order_by('-completed_at', '-id').first()
        ts = timestamp((outgoing.metadata or {}).get('slack_ts')) if outgoing else None
        if not ts:
            raise _AnchorPending('private_inbox_anchor_pending')
    else:
        ts = _slack_destination_message_id(private, anchor)
    if ts:
        native_ts = ts if require_native or int(Decimal(ts) * 1_000_000) != frontier + unread else None
        return format(max(Decimal(0), Decimal(ts) - (Decimal('0.000001') if unread else 0)), '.6f'), native_ts
    rows = _current_private_delivery_rows(private)
    if rows.filter(source_platform='buzz', source_message_id=anchor, operation='create').exclude(
        status__in=[CommunityBridgeDeliveryStatus.COMPLETED, CommunityBridgeDeliveryStatus.DEAD],
    ).exists():
        raise _AnchorPending('private_inbox_anchor_pending')
    inbound = latest_inbound_before(rows.filter(source_platform='slack', operation='create', status='completed'), frontier)
    return (format(Decimal(inbound.source_message_id), '.6f') if inbound else '0.000000'), None


def _device_binding(authority, public_key):
    from integrations.services.slack_dm_mirror import _locked_active_verified_device
    device = _locked_active_verified_device(authority.user_id, public_key)
    if device is not None:
        return {'device_id': str(device.pk), 'verified_at': str(device.verified_at)}
    return None


def cancel_waiting_read(connection, authority, target, context):
    """Cancel just this owner's deferred read under the direct unread lock."""
    from integrations.services import slack_chat_read_state as reads
    state = (connection.sync_cursor or {}).get(KEY) or {}
    for key, row in state.items():
        waiting = row.get('waiting_anchor') or {}
        # Direct unreads can address the mapped room or its Slack-only alias.
        if (waiting.get('op') == 'read' and waiting.get('source_id') == target.slack_id
                and waiting.get('authority') == reads._cache_key(authority, target)):
            state = settle(state, key, waiting['revision'])
            connection.sync_cursor = {**connection.sync_cursor, KEY: state}
            if context and key == room_key(context['community_id'], context['channel_id']):
                context = {**context, 'applied_revision': state[key]['applied']}
    return context


def accept(payload):
    """Enqueue only an HMAC-matched owner and currently authorized mapped room."""
    if not getattr(settings, 'MESSAGE_SYNC_INBOX_READ_EXPORT', False):
        return {'status': 'disabled'}
    from community_chat.inbox_accounts import account_key
    from community_chat.models import CommunityChatDevice
    from community_chat import adapter
    from integrations.services import slack_chat_read_state as reads
    from . import receipts
    export = parse_export(payload)
    capabilities, _ = adapter._request('GET', '/v1/capabilities')
    if str(capabilities.get('community_id')) != export['community_id']:
        raise ValueError('wrong_inbox_community')
    match = next(((g, private, mapped) for g, private, mapped in _candidates(export)
                  if hmac.compare_digest(account_key(export['community_id'], g.user_id), export['account_key'])), None)
    if match is None:
        return {'status': 'unmapped_account'}
    grant, _, _ = match
    with transaction.atomic():
        connection = _locked_owner_connection(grant)
        state, changed = coalesce((connection.sync_cursor or {}).get(KEY), export, now=time.time())
        if not changed:
            return {'status': 'duplicate'}
        key = room_key(export['community_id'], export['channel_id'])
        try:
            grant.refresh_from_db()
            authority = reads._capture_slack_grant_api_authority(grant)
            keys = list(CommunityChatDevice.objects.filter(user_id=grant.user_id, status='verified', revoked_at__isnull=True).order_by('pk').values_list('public_key', flat=True))
            chosen = next(((pk, target) for pk in keys for target in reads._targets_for_keys(grant, {pk})
                           if target.channel_id == export['channel_id']), None)
            if chosen is None:
                raise SlackDmMirrorAuthorizationError('room_unavailable')
            public_key, target = chosen
            scope = {'im': 'im:write', 'mpim': 'mpim:write', 'private_channel': 'groups:write'}.get(target.kind, 'channels:write')
            if not {scope, target.read_scope}.issubset(authority.scopes):
                raise SlackDmMirrorAuthorizationError('write_scope_unavailable')
        except SlackDmMirrorAuthorizationError:
            save(connection, settle(state, key, export['revision']))
            return {'status': 'permanent_give_up'}
        pending = state[key]['pending']
        pending.update(public_key=public_key, source_id=target.slack_id)
        try:
            ts, native_ts = _resolve_anchor(target, pending)
        except _AnchorPending:
            binding = _device_binding(authority, public_key)
            if binding is None:
                save(connection, settle(state, key, export['revision']))
                return {'status': 'permanent_give_up'}
            pending.update(device=binding, authority=reads._cache_key(authority, target),
                           audience=getattr(target.conversation, 'participant_hash', None),
                           due=pending['requested_at'] + ANCHOR_RETRY_SECONDS)
            # Old workers assume every pending row has a Slack timestamp.
            state[key]['waiting_anchor'] = state[key].pop('pending')
        else:
            pending['source_ts'] = ts
            if native_ts is not None:
                pending['native_source_ts'] = native_ts
            if export['op'] == 'read':
                pending['device'] = receipts.enqueue_read(authority, target, public_key=public_key, source_ts=ts)
                connection = _locked_owner_connection(grant)
        if export['op'] == 'unread':
            # Cancel older reads immediately, even if this unread is deferred.
            queue = {k: v for k, v in ((connection.sync_cursor or {}).get(receipts.KEY) or {}).items()
                     if v.get('source_id') != target.slack_id}
            connection.sync_cursor = {**(connection.sync_cursor or {}), receipts.KEY: queue}
        from .read_state import KEY as WORKER_KEY
        cursor = dict(connection.sync_cursor or {})
        cursor[WORKER_KEY] = {**(cursor.get(WORKER_KEY) or {}), 'due': 0}
        connection.sync_cursor = cursor
        save(connection, state)
    return {'status': 'queued'}


def _binding_current(authority, target, pending):
    from community_chat.inbox_accounts import account_key
    from integrations.services import slack_chat_read_state as reads
    return (pending.get('authority') == reads._cache_key(authority, target)
            and pending.get('audience') == getattr(target.conversation, 'participant_hash', None)
            and hmac.compare_digest(account_key(pending['community_id'], authority.user_id), pending['account_key'])
            and pending.get('device') is not None
            and pending['device'] == _device_binding(authority, pending['public_key']))


def flush_once(grant, authority, keys):
    """Retry the newest durable export through existing provider admission."""
    from integrations.services import slack_chat_read_state as reads
    with transaction.atomic():
        locked_grant, connection = reads._lock_slack_grant_api_authority(authority, required_scopes={'im:read'})
        state = dict((connection.sync_cursor or {}).get(KEY) or {})
        now = time.time()
        candidates = [(k, field, row[field]) for k, row in state.items()
                      for field in ('pending', 'waiting_anchor')
                      if row.get(field) and row[field].get('due', 0) <= now]
        if not candidates:
            return None
        key, field, pending = min(candidates, key=lambda item: (item[2].get('due', 0), item[2]['requested_at']))
        row = state[key]
        if pending['revision'] != row['received'] or pending['revision'] <= row['applied']:
            # A previous-version worker may have recovered a consent fence
            # without knowing about waiting_anchor. Never revive a settled row.
            row.pop(field)
            save(connection, state)
            return 0
        target = next((t for t in reads._targets_for_keys(locked_grant or grant, {pending['public_key']} & keys)
                       if t.channel_id == pending['channel_id'] and t.slack_id == pending['source_id']), None)
        scope = {'im': 'im:write', 'mpim': 'mpim:write', 'private_channel': 'groups:write'}.get(getattr(target, 'kind', ''), 'channels:write')
        if (target is None or pending['public_key'] not in keys or now - pending['requested_at'] >= 7 * 86400
                or not {scope, target.read_scope}.issubset(authority.scopes)
                or (field == 'waiting_anchor' and not _binding_current(authority, target, pending))):
            save(connection, settle(state, key, pending['revision']))
            return 0
        intent = pending
        read_options = {}
        if field == 'waiting_anchor':
            try:
                ts, native_ts = _resolve_anchor(target, pending, require_native=True)
            except _AnchorPending:
                pending['due'] = now + ANCHOR_RETRY_SECONDS
                save(connection, state)
                return None
            # The waiting row is itself the durable receipt. Never duplicate
            # it in the generic queue where older workers lack this binding.
            pending = {**intent, 'source_ts': ts, 'native_source_ts': native_ts}
            read_options['waiting_export'] = (key, pending['revision'])
        result = None
        try:
            if pending['op'] == 'read':
                result = reads.apply_read(
                    authority, target, source_ts=pending['source_ts'], required={scope, target.read_scope},
                    public_key=pending['public_key'], device_binding=pending['device'], **read_options,
                )
            else:
                if field == 'waiting_anchor':
                    # An old callback can arrive after reconnect, before the
                    # first source probe recovers pre-consent revisions.
                    from .inbox_observations import capture
                    context = capture(authority, target)
                    _, connection = reads._lock_slack_grant_api_authority(
                        authority, required_scopes={scope, target.read_scope})
                    state = dict((connection.sync_cursor or {}).get(KEY) or {})
                    row = state.get(key) or {}
                    if (row.get('waiting_anchor') != intent or row.get('received') != intent['revision']
                            or row.get('applied', 0) >= intent['revision']):
                        return 0
                    if context and (context['community_id'] != intent['community_id']
                                    or context['applied_revision'] >= intent['revision']):
                        save(connection, settle(state, key, intent['revision']))
                        return 0
                result = apply_unread(authority, target, pending, required={scope, target.read_scope})
        except SlackDmMirrorAuthorizationError:
            save(connection, settle(state, key, pending['revision']))
            return 0
        except Exception as error:
            permanent = (getattr(error, 'response', {}) or {}).get('error') in {
                'missing_scope', 'token_revoked', 'invalid_auth', 'account_inactive',
                'not_in_channel', 'channel_not_found',
            }
            if permanent:
                _, connection = reads._lock_slack_grant_api_authority(authority, required_scopes={target.read_scope})
                save(connection, settle((connection.sync_cursor or {}).get(KEY), key, pending['revision']))
                return 0
            retry_delay = max(1, getattr(error, 'retry_after', ANCHOR_RETRY_SECONDS))
        else:
            retry_delay = ANCHOR_RETRY_SECONDS
        if result and (result.get('synced') or result.get('cancelled')):
            if pending['op'] == 'read' and result.get('synced'):
                from .receipts import complete_read
                if field == 'waiting_anchor':
                    # confirmed_read only knows ordinary pending rows. Advance
                    # this fence before complete_read captures the source echo.
                    _, connection = reads._lock_slack_grant_api_authority(authority, required_scopes={target.read_scope})
                    confirmation = native_confirmation(pending, result['last_read'], authority, target)
                    save(connection, settle((connection.sync_cursor or {}).get(KEY), key, pending['revision'],
                                            confirmation=confirmation))
                    complete_read(authority, target, source_ts=result['last_read'])
                    return 1
                complete_read(authority, target, source_ts=result['last_read'])
            _, connection = reads._lock_slack_grant_api_authority(authority, required_scopes={target.read_scope})
            state = dict((connection.sync_cursor or {}).get(KEY) or {})
            confirmation = native_confirmation(pending, result.get('last_read'), authority, target) if result.get('synced') else None
            save(connection, settle(state, key, pending['revision'], confirmation=confirmation))
            if result.get('synced') and pending['op'] == 'unread':
                from .inbox_observations import confirmed_locked
                confirmed_locked(connection, authority, target, result['last_read'], observed_at=time.time())
            return 1
        # Slack can omit last_read without raising. Back off that room just
        # like a retryable error, or it remains first on every worker turn.
        _, connection = reads._lock_slack_grant_api_authority(authority, required_scopes={target.read_scope})
        current = dict((connection.sync_cursor or {}).get(KEY) or {})
        if (current.get(key) or {}).get(field) == intent:
            current[key] = {**current[key], field: {**intent, 'due': now + retry_delay}}
            save(connection, current)
        return None


def apply_unread(authority, target, pending, *, required):
    """Explicit unread uses the exact mapped anchor; ordinary reads remain monotone."""
    from integrations.services import slack_chat_read_state as reads
    from integrations.services.slack_dm_mirror import _locked_active_verified_device
    if _locked_active_verified_device(authority.user_id, pending['public_key']) is None:
        raise SlackDmMirrorAuthorizationError('device_revoked')
    response = reads._call_slack_with_grant_authority(authority, 'conversations_info', required_scopes=required, channel=target.slack_id)
    details = response.get('channel') or {}
    if (details.get('id') != target.slack_id or reads._is_external_shared_conversation(details)
            or details.get('is_member') is False or (target.kind != 'im' and details.get('is_member') is not True)):
        raise SlackDmMirrorAuthorizationError('room_unavailable')
    reads._call_slack_with_grant_authority(authority, 'conversations_mark', required_scopes=required, channel=target.slack_id, ts=pending['source_ts'])
    _, connection = reads._lock_slack_grant_api_authority(authority, required_scopes=required)
    key = reads._cache_key(authority, target)
    snapshot = {**(reads.cache.get(key) or {}), 'available': False, 'last_read': pending['source_ts'], 'fetched_at': time.time(), 'confirmed_at': time.time(), 'refresh_required': True}
    from .read_snapshots import publish_snapshot
    publish_snapshot(connection, key, snapshot)
    reads.cache.delete(reads._pending_key(authority, target))
    reads.cache.set(key + ':receipt', uuid.uuid4().hex, timeout=86400)
    return {'synced': True, 'last_read': pending['source_ts']}


def latest_inbound_before(rows, frontier_us):
    """Exact bounded-result SQL lookup, including anchors older than recent pages."""
    from django.db.models import DecimalField
    from django.db.models.functions import Cast
    return rows.filter(source_message_id__regex=r'^[0-9]{1,12}\.[0-9]{6}$').annotate(
        inbox_source_time=Cast('source_message_id', DecimalField(max_digits=18, decimal_places=6))
    ).filter(inbox_source_time__lte=Decimal(frontier_us) / 1_000_000).order_by('-inbox_source_time', '-id').first()
