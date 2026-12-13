"""Server-owned registry of released community themes that can be reviewed."""

import re
from dataclasses import dataclass
from uuid import UUID

BUILT_INS = frozenset({"relaxed", "kindness", "mlai"})
PLATFORMS = frozenset({"web", "macos", "windows", "linux", "ios", "android"})


def valid_theme_id(value):
    """A stable, version-independent identifier shared with the Chat picker."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 48
        and re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", value) is not None
    )


@dataclass(frozen=True)
class ShippedTheme:
    """One reviewed release. Only list platforms on which members can select it."""

    theme_id: str
    creator_profile_id: UUID
    community: str
    chat_commit: str
    platforms: frozenset[str]
    acceptance_points: int = 12
    adoption_points: int = 1

    def __post_init__(self):
        if not valid_theme_id(self.theme_id) or self.theme_id in BUILT_INS:
            raise ValueError("Expected a community theme slug")
        if not isinstance(self.creator_profile_id, UUID) or not self.creator_profile_id.int:
            raise ValueError("A verified creator profile UUID is required")
        if not self.community.strip() or not re.fullmatch(r"[a-f0-9]{40}", self.chat_commit):
            raise ValueError("Specify the community and the shipped Chat commit")
        if not isinstance(self.platforms, frozenset) or not self.platforms or not self.platforms <= PLATFORMS:
            raise ValueError("List the Chat platforms with this selectable theme")
        for points in (self.acceptance_points, self.adoption_points):
            if type(points) is not int or points <= 0:
                raise ValueError("Use positive whole Roo Points")


# Add entries only after verifying the author and shipping the picker option.
# See docs/community-chat-theme-rewards.md. Registration itself pays nothing.
SHIPPED_THEMES: tuple[ShippedTheme, ...] = ()


def shipped_theme(community, theme_id):
    """Fail closed if no release or multiple records match the same identity."""
    matches = [t for t in SHIPPED_THEMES if t.community == community and t.theme_id == theme_id]
    return matches[0] if len(matches) == 1 else None
