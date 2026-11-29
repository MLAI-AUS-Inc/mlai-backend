"""Registry of badge rules, keyed by rule id (the catalogue's ``rule`` value).

No rule is registered yet, so every catalogue badge is ``reviewed`` or another
non-automatic mode. Rule modules (``founder``, ``events``, ``community``,
``mentoring``, ``volunteer_work``) add their rules here when they land. A rule
must expose ``id``, ``version`` and ``badge_ids``.
"""

REGISTRY: dict = {}
