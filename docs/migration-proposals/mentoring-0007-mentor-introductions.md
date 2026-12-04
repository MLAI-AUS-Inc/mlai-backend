# Mentor video introductions schema proposal

Proposed file `mentoring/migrations/0007_mentor_introductions.py`, depending on `mentoring.0006_session_feedback`. On 29 November 2026 the user approved generation and application on an isolated local PostgreSQL database. Live application requires separate approval of the target migration plan.

- Create `MentorIntroVersion` with UUID primary key, mentor foreign key, client request UUID (unique per mentor), declared size/MIME/capture, state and timestamps, immutable source generation, crop and technical metadata, derivative manifest with object keys and generations, caption cues/language/silent choice, claim token/expiry, attempts/next attempt and failure code. Index due work and mentor history.
- Create `MentorIntroState` keyed by one mentor, with nullable published and draft version foreign keys and a monotonic revision. State is created lazily. Service transactions validate pointer ownership. Foreign key deletion clears references. Mentor deletion cascades state and versions.
- Create `MentorIntroCleanup` with a unique server-generated object prefix and due timestamp. Tasks survive mentor deletion. The processor enumerates the exact immutable generations under that prefix and removes unreferenced objects after in-flight requests expire.
- These are three new tables with their constraints/indexes. No existing profile or user rows change and no data backfill runs. Existing profiles start without a video. This migration does not change points, bookings, calendar schemas or credentials.
- Rollback first disables exposure and intake, drains claims and deletion tasks and preserves or explicitly disposes of owned media. Reverting the migration drops only the new tables and cannot restore videos already erased. Do not reverse after accepting uploads without a reviewed retention plan.

The generated 0007 file has SHA-256 `f10b245d1ae21aab2a3d12e7e7618fd32b18b88ae44c4962c336c0b756f3b1c7`. Its application succeeded on a new disposable PostgreSQL 17 cluster. The accompanying tests cover concurrent publication and removal, verified erasure, real video processing and the existing Roo booking charge.
