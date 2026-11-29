"""Badge engine: catalogue, keys, eligibility and the only writers of badge rows.

Every row lives in ``VolunteerSourceReceipt`` with ``origin="volunteer_badges"``
(see ``keys``). Rule modules, the daily job, the digest and the backfill are
added by later steps and plug into ``grants`` and ``proposals``.
"""
