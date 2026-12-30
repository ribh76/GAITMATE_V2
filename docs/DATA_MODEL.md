# Data model and ownership

The initial Alembic revision creates 20 domain tables. PostgreSQL is the local and
target database; SQLAlchemy models use UUID keys and timestamp columns with time
zone. The API has no patient-facing persistence endpoints yet. The schema is a
foundation for those services, not a claim that workflows are implemented.

| Area | Tables | Owner and important links |
| --- | --- | --- |
| Identity | `users`, `patient_profiles`, `clinician_profiles`, `care_relationships` | A user has one role and at most one matching profile. A relationship identifies one patient and one clinician; its state is `active` or `inactive`. |
| Sensing | `sensor_sources`, `recording_sessions`, `sensor_readings`, `derived_metrics` | Sources belong to patients. A session's patient must match its source; readings and metrics belong to a session. Metrics carry unit, provenance, quality status, and analysis version. |
| Rehabilitation | `rehab_plans`, `rehab_plan_versions`, `exercise_library_items`, `plan_exercises`, `exercise_assignments`, `exercise_logs` | A plan belongs to a care relationship and its patient/clinician pair. Versions belong to one plan and must be authored by its clinician. Assignments and logs inherit patient ownership through their plan exercise. |
| Workflow | `conversations`, `messages`, `threshold_policies`, `monitoring_events`, `notifications`, `audit_events` | Conversations belong to a relationship; policies belong to its patient/clinician pair. An event's patient must match its policy and recording. Notifications belong to a recipient. Audit events retain actor and subject identifiers. |

Every historical foreign key uses `ON DELETE RESTRICT`; ORM relationships have no
delete cascades. Keep users and historical rows, and change status fields instead
of deleting them. A relationship row is unique per patient/clinician pair; its
state can change, with `ended_at` required when inactive. Changes of state should
produce audit events when the service layer is built.

Published plan versions are immutable. Build a draft version and its exercise
rows, then set `published_at`; database triggers reject later updates or deletes
to the version and inserts, updates, or deletes to its exercises. Create a new
version to revise a plan. Version numbers are unique within a plan. PostgreSQL
and SQLite migrations install equivalent guards so local schema tests exercise
this invariant.

Composite foreign keys prevent cross-patient source/session, event/policy, and
event/session links. They also bind plan authors to the plan clinician. Future
service-layer authorization must additionally check that message senders belong
to the conversation's relationship, exercise log authors are the assigned
patient, notification recipients may see their referenced event, and a care
relationship is active at the time of an operation. These checks span several
tables and cannot be inferred from a single foreign key. `audit_events.subject_id`
is deliberately polymorphic so the audit trail can name any entity; its subject
type and ID are recorded, without sensitive contents in `details`.

All instants use UTC. Recording values preserve the unit and provenance supplied
by their source, plus a quality status (`good`, `suspect`, or `rejected`). The
original CSV has unverified units and clinical validity; replay services must
label it as demo data.

## Timestamps, concurrent edits, and event states

The database assigns `created_at` to every row. PostgreSQL triggers preserve it
on updates and assign `updated_at` to mutable rows from the database clock.
SQLite tests preserve `created_at`; SQLAlchemy updates `updated_at` with a SQL
clock expression. Callers should never send or set either timestamp. Transition
times also come from the database clock. PostgreSQL overrides any supplied
transition time; the service uses SQL `now()` for SQLite tests.

`rehab_plans.row_version` starts at 1 and increments once for each update.
`update_rehab_plan()` requires the version the caller read. A stale version
raises `VersionConflictError`; SQLAlchemy also detects a competing update that
commits between read and write. The same version rule applies to monitoring
events. Future endpoints should return the current `row_version`, require it on
edits, and map a conflict to HTTP 409. A no-op plan edit leaves the version alone.

Monitoring events follow this sequence:

```mermaid
stateDiagram-v2
  [*] --> open
  open --> acknowledged: assigned clinician
  acknowledged --> resolved: assigned clinician
```

`resolved` is terminal. Acknowledgement and resolution store the responsible
clinician and database time. Check constraints require state and timestamp
fields to agree, and database triggers reject skipped or reversed transitions.
`transition_monitoring_event()` checks the policy clinician and expected row
version before changing state. The upgrade refuses existing acknowledged or
resolved rows because their historical actor and transition time cannot be
reconstructed safely; migrate those rows explicitly if any exist.

## Database commands

After starting PostgreSQL with `docker compose -f infra/compose.yaml up -d --wait db`
and installing API dependencies, run:

```sh
.venv/bin/alembic -c apps/api/alembic.ini upgrade head
.venv/bin/alembic -c apps/api/alembic.ini current
.venv/bin/alembic -c apps/api/alembic.ini check
```

`./scripts/bootstrap.sh` runs the upgrade automatically. The optional API
container also upgrades before serving. Alembic reads `DATABASE_URL` from `.env`
or the environment. Revision files are in
`apps/api/src/gaitmate_api/migrations/versions` and are included in the API wheel.
Downgrading the lifecycle revision discards row versions and event transition
actors and times. Downgrading the initial revision drops every domain table and
its data. Use downgrades only against a disposable local database.

Use `transaction()` for standalone operations and `get_session()` as the FastAPI
dependency. Both commit when the block completes and roll back when an exception
escapes. Services should keep a single session per request and avoid committing
inside helper functions.

## Fictional demo seed

Run `./scripts/seed_demo.sh` after PostgreSQL is available. It migrates the
database and reconciles a deterministic demo dataset. Bootstrap runs the same
seed automatically. Repeated runs use fixed UUIDs and natural-key checks, create
no duplicate rows, and restore mutable demo labels and active states. A row that
occupies a deterministic ID with incompatible ownership causes the seed to fail
instead of overwriting unrelated data.

On a fresh database the seed creates exactly two users: fictional patient Maya
Rivera and fictional clinician Dr. Elena Park, linked by one active care
relationship. Their `example.test` addresses cannot receive mail, and the stored
password marker is deliberately unusable until authentication is implemented.
The ankle profile describes a simulated right-ankle scenario. Representative
history includes a three-item exercise catalog, one published plan, assignments
and an exercise log, a conversation, a labeled fixture replay and metric, an
acknowledged threshold event, notification, and audit history. Measurements and
clinical-sounding details are explicitly demonstrative or fictional.

