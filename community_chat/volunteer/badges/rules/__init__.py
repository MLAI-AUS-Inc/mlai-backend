"""Registry of badge rules, keyed by rule id (the catalogue's ``rule`` value).

The rule id prefix picks the module: ``founder.``, ``events.``,
``community.``, ``mentoring.`` and ``work.`` (``volunteer_work``). Each module
exposes ``RULES``. First wave (B6): four founder rules, the approved
introduction and the first check-in.
"""

from . import community, events, founder

REGISTRY: dict = {rule.id: rule for module in (founder, events, community) for rule in module.RULES}
