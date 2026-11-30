# Volunteer training adapter

Reusable learning authority now belongs to [shared training programmes](training.md).
The former Volunteer-only thirteen-table schema proposal is withdrawn, uncreated
and unapplied. The replacement exact proposal has thirteen shared tables and four
Volunteer operational tables, separately requiring specific migration approval.

The Volunteer programme uses the code-owned `volunteer_v1` policy: one five-question
ethics attempt must score5/5, Events has seven nonempty required chapters with
server-checked results and a final acknowledgement, and Tech is unpublished.
These are Volunteer rules; future programmes do not inherit those counts or flags.
`COMMUNITY_CHAT_VOLUNTEER_TRAINING_ENABLED` and the existing Volunteer feature flag
control this programme in addition to shared training's default-off flag.

`community_chat/volunteer/training` retains Volunteer availability, invitation
restriction, event briefing/readiness and explicit briefing reader ACL tables.
It translates legacy track/ethics DTOs over shared programme/course/assessment/
enrolment/certification services. It does not duplicate learning persistence.
Existing `/api/v1/community-chat/volunteer/` training routes remain compatibility
adapters. New generic routes are described in the shared contract.

Organiser authority is scoped to the Volunteer programme's explicit grants:
view_roster, view_contacts, manage_briefings, revoke_certifications and
publish_courses. Points Admin/rank/global Django permission do not grant contacts
or qualifications. Roster contacts and briefing lead/backup routes are omitted
without view_contacts; briefing management does not imply it. Contact edits require
both grants. Idempotency retries reproject current contact rights and certificate
status instead of replaying withdrawn authority.

Briefings require an existing canonical event VolunteerOpportunity and explicit
reader ACL, not a certification-derived assignment. Publication is refused until
venue, access, arrival/check-in, supplies, task/run sheets, lead/backup contacts,
incident route, owner and review date are present. There is no invitation sending,
attendance, assignment, points or messaging side effect. Restrictions affect
Volunteer invitation eligibility only, not membership/Chat admission.

Optional weekly availability remains self-owned (provided/not_provided/unavailable,
IANA timezone, bounded nonoverlapping windows), separate from CRM marketing consent.
Existing member signup/Volunteer Explore do not depend on training completion.

The guarded `seed_volunteer_training_pilot` compatibility command delegates to
`seed_training_pilot --programme volunteer`; neither migrates or inserts learner
progress/certificates. The independent orientation pilot uses the generic command
and remains usable with Volunteer flags off. Both require the exact approved local
schema and explicit synthetic authoring setup described in the shared contract.
