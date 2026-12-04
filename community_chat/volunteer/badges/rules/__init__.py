"""Registry of badge rules, keyed by rule id (the catalogue's ``rule`` value).

The rule id prefix picks the module: ``founder.``, ``events.``,
``community.``, ``mentoring.`` and ``work.`` (``volunteer_work``). Each module
exposes ``RULES``. ``approval_history`` (its own module, no catalogue badge of
its own) is backfill-only: the daily job skips it.
"""

from . import approval_history, chat, community, events, founder, mentoring, volunteer_work

MODULES = (founder, events, community, mentoring, volunteer_work, approval_history, chat)
REGISTRY: dict = {rule.id: rule for module in MODULES for rule in module.RULES}
