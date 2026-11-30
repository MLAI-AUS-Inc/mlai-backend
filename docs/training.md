# Shared training programmes

The `training` Django application owns reusable programme, course, immutable
version, assessment, enrolment, progress, certification, receipt and audit state.
Canonical `core.User` and existing approved-member admission remain authoritative.
No learner identity, score, certification or tenant is accepted from client claims.
There is no provider, LMS, attendance, assignment, points or signup dependency.

## Exposure and authority

`COMMUNITY_CHAT_TRAINING_ENABLED` defaults false. With it off, programme list,
summary and bounded badges return empty/disabled projections before querying new
training tables. Other training routes are unavailable. Community is the trusted
`COMMUNITY_CHAT_TRAINING_COMMUNITY` or configured relay hostname, never a request
field and never a Volunteer setting. If Volunteer uses an explicit community
override, configure the shared training community to that same trusted scope for
the Volunteer programme and its existing event opportunities.

Each programme has a community-unique slug, explicit enabled/listed state and
code-owned policy. Only listed enabled programmes appear in discovery/public
badges. Unlisted programmes are initially accessible only to a caller with an
explicit core programme capability grant; there is no unlisted-learner invitation
flow in this slice. Public badge reads still omit unlisted certificates even for
an organiser. This is stricter than merely hiding a programme from navigation.

`ProgrammeCapabilityGrant` binds one canonical user, programme and capability.
`view_roster`, `publish_courses` and `revoke_certifications` are core capabilities.
The Volunteer adapter additionally uses `view_contacts` and `manage_briefings` on
its own programme. Staff, Points Admin, global Django permissions and grants on
another programme do not imply these capabilities. No grants or permissions are
seeded by migration/startup, including for superusers; local pilot authoring uses
an explicitly labelled temporary publisher grant that is restored finally.

All learner and operator selectors include the resolved programme. Services check
programme/course/version agreement and exact learner ownership. SQL independent
foreign keys cannot by themselves prove those cross-row relationships; those
checks are application invariants, with relational/concurrency acceptance pending.

## Course policy and persistence

A Course is stable within a Programme; a CourseVersion pins steps, private grading,
passing threshold and exact prerequisite versions. Versions are draft, published
or retired. Published definitions and prerequisite edges are immutable through
application ORM/service paths. Editing requires a new version. No database trigger
is claimed. Retiring intake does not hide an existing pinned enrolment.

Generic assessment thresholds derive the immutable version (`passing_score`, or
all questions when absent). Assessment attempts store total, score, required score
and the exact version; every required question must be answered in one attempt.
Generic learning courses need nonempty required steps, each with server-checked
questions or an explicit acknowledgement. Required step count derives content.
They do not require five questions, seven chapters, ethics or perfect assessment
scores. Step checks currently require all their own answers correct; course-wide
assessment thresholds are separate from step acceptance.

Prerequisites are zero or more exact published assessment versions in the same
programme. V1 does not implement arbitrary dependency graphs or cross-programme
course sharing. Normalized EnrollmentPrerequisite rows pin the exact passed attempt
at enrolment. Completion rechecks that graph and re-scores the prerequisite and
step responses against immutable private rules before issuing one certificate.
Version retirement still permits an exact active-intake prerequisite or a current
learner's pinned prerequisite, never an unrelated retired assessment.

Certificate status is projected live: expired and revoked qualifications do not
become active on retries. Enrollment/step/completion receipt retries project the
current owned enrollment instead of replaying stale progress or qualification.
Private grading/digest, other learners' answers and revocation reasons never enter
learner/public badge DTOs. Public-key badge resolution uses only existing verified,
unrevoked device bindings to exactly one approved active verified canonical user;
unknown or ambiguous bindings return no badges. There is no Nostr-tag identity
inference or cross-programme badge fanout.

## API

Prefix `/api/v1/community-chat/training/`. Existing protected Chat account-session
and legacy JWT transports, origin checks and throttles apply. Responses are private,
no-store. Mutations require `Idempotency-Key` and quoted numeric `If-Match`.
New assessment attempts/enrolments use `"0"`; existing writes use current revision.
Same key with changed payload/revision conflicts. Programme is resolved from URL
slug and deployment community, never a writable body field.

- GET `programmes/`: bounded listed programme hub.
- GET `programmes/:slug/summary/` or `catalogue/`: programme metadata,
  account/member/community/relay binding, public assessments, courses, prerequisites,
  current certificates and programme capabilities. Disabled-global summary has
  `programme:null` and empty arrays.
- POST `programmes/:slug/assessments/attempts/`: `{version_id,responses}`;
  server score/total/required_score/passed/feedback and assessment_version_id.
- POST `programmes/:slug/enrollments/`: `{course_key,version_id}`.
- GET `programmes/:slug/enrollments/:id/`: own pinned content and current progress.
- PUT `programmes/:slug/enrollments/:id/steps/:key/`: `{responses,acknowledged?}`.
- POST `programmes/:slug/enrollments/:id/complete/`: `{}`;
  `{outcome,enrollment,certification}`.
- GET `programmes/:slug/certifications/badges/`: mutually exclusive `member_ids`
  canonical public UUIDs or `public_keys` (at most50). Public-key rows expose only
  requested key and public-safe certificates with programme_slug/course_key.
- GET `programmes/:slug/manage/learners/`: explicit view_roster grant, bounded
  certified learner rows without contact data.
- POST `programmes/:slug/manage/certifications/:id/revoke/`: separate programme
  revoke grant, `{reason}`, certificate revision and audit.

Generic enrollment/certificate DTOs use `programme_slug` and `course_key`. Legacy
Volunteer routes translate track/ethics DTOs over the same authority; they do not
create duplicate course/progress/certification tables.

## Schema approval and local pilot

Keep both training flags disabled for this release. At startup Django omits the
shared training app and Volunteer training models from its registry when shared
training is off. The protected endpoints return disabled responses without
querying training tables. The existing Volunteer portal remains available.

Enabling training requires two separately approved migrations: an initial shared
training migration for 13 tables and a Volunteer adapter migration for four
tables. Choose the adapter's number and dependency from the current
`community_chat` migration graph. The draft proposal used 0016, which is already
assigned to `0016_roo_avatar`. Update the pilot command's migration check when
the adapter migration is approved. The proposed table definitions are in
`output/local-acceptance/review/shared-training-migration-proposal.md`.

After approved schema, `seed_training_pilot` proposes source content without
`--execute`. Execution also requires local APP_ENV, ACCEPTANCE_STACK, exact
backend-postgres/mlai_acceptance, both applied migrations, enabled shared training
and an existing synthetic orbstack-suite@example.test actor. It does not migrate.
`--programme volunteer` authors synthetic five-check ethics and seven-chapter
Events; Tech stays unpublished. `--programme orientation` authors the independent
member-orientation programme, a two-of-three assessment/two-step course and a
one-step acknowledgement course with no prerequisite. This path does not require
Volunteer flags. `all` authors both. Existing non-pilot programme state is refused.
A temporary programme publisher grant is restored. No learner progress, assessment
attempts, badges, attendance, awards or messages are inserted by authoring.

Learners must complete through genuine protected APIs. A separately labelled
zero-reward synthetic event opportunity is needed to test Volunteer briefings;
project fixtures are not authoritative event records. Real course publication,
provider interactions and production rollout are outside this pilot.

## Validation

Pure unittest modules `tests.test_training_programmes`,
`tests.test_volunteer_training_contracts` and `tests.test_volunteer_training_replay`
run without Django setup, DB, network or migrations. They test actual contract,
scoring, graph/projection and retry source seams with storage collaborators mocked.
These do not prove database constraints, transactional concurrency or genuine
learner API/browser completion; those await the specifically approved schema.
