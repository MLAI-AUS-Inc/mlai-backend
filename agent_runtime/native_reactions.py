"""Validation shared by owner-only reactions in native agent conversations."""

from rest_framework.exceptions import ValidationError

from integrations.services.slack_emoji import _emoji_maps

from .dot_matrix import TXN_ID


def is_emoji(value):
    """Accept one Unicode sequence from the same emoji-mart catalogue the clients use."""
    if not isinstance(value, str) or not 0 < len(value) <= 32:
        return False
    # A skin-tone modifier alone is not a reaction. Composite emoji retain it.
    name = _emoji_maps()[1].get(value)
    return bool(name and not name.startswith("skin-tone-"))


def validate_reaction(emoji, transaction_id):
    """The empty string explicitly clears a reaction. No shortcodes, commands or URLs."""
    if emoji != "" and not is_emoji(emoji):
        raise ValidationError("Choose a single emoji.")
    if not isinstance(transaction_id, str) or not TXN_ID.fullmatch(transaction_id):
        raise ValidationError("Invalid reaction transaction ID.")
