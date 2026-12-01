# SmartHire — Database Design

How the PostgreSQL schema is shaped, and why: normalisation, constraints, indexes, and
how concurrent writes are kept correct. The migration mechanics are in
[MIGRATIONS.md](MIGRATIONS.md).

---

## 1. Schema

```mermaid
erDiagram
    USERS ||--o| CANDIDATES : "profile of (shared id)"
    USERS ||--o| RECRUITERS : "profile of (shared id)"
    USERS ||--o{ REFRESH_TOKENS : "signed in with"
    USERS ||--o{ INVITATIONS : "invited by link"
    JOBS ||--o{ APPLICATIONS : receives
    CANDIDATES ||--o{ APPLICATIONS : submits
    JOBS ||--o{ JOB_SKILLS : requires
    CANDIDATES ||--o{ CANDIDATE_SKILLS : has
    SKILLS ||--o{ JOB_SKILLS : "listed in"
    SKILLS ||--o{ CANDIDATE_SKILLS : "listed in"
    JOBS ||--o{ JOB_SECTIONS : "broken into"
    JOBS ||--o{ JOB_KEYWORDS : "characterised by"
    JOBS ||--o{ JOB_EXTRACTED_SKILLS : mentions
    SKILLS ||--o{ JOB_EXTRACTED_SKILLS : "found in"
    APPLICATIONS ||--o{ APPLICATION_STAGE_CHANGES : "history of"
    APPLICATIONS ||--o{ NOTIFICATIONS : "messages about"

    JOBS {
        uuid id PK
        string title "trigram indexed"
        text description
        enum status "draft | processing | published | publish_failed | closed"
        text publish_error "why the last publish failed"
        timestamptz content_processed_at
        enum employment_type
        int min_experience_years
        int max_applications "nullable = uncapped"
        timestamptz published_at
        timestamptz created_at
    }
    USERS {
        uuid id PK
        string email UK "lowercase, checked"
        string password_hash "Argon2id; null = cannot sign in"
        enum role "recruiter | candidate | admin"
        timestamptz deactivated_at "null = active"
    }
    REFRESH_TOKENS {
        uuid id PK
        uuid user_id FK
        string token_hash UK "SHA-256, never the token"
        timestamptz expires_at
        timestamptz revoked_at "set when rotated; sign-out deletes the row"
    }
    INVITATIONS {
        uuid id PK
        uuid user_id FK
        string token_hash UK "SHA-256, never the token"
        timestamptz expires_at
        uuid created_by FK "the admin; null if removed"
    }
    CANDIDATES {
        uuid id PK, FK "= users.id"
        string full_name "trigram indexed"
        int years_experience
        string resume_url
    }
    RECRUITERS {
        uuid id PK, FK "= users.id"
        string full_name
        string title "their own role, e.g. Talent Partner"
    }
    SKILLS {
        int id PK "identity"
        string name UK "normalised, checked"
    }
    JOB_SKILLS {
        uuid job_id PK, FK
        int skill_id PK, FK
    }
    CANDIDATE_SKILLS {
        uuid candidate_id PK, FK
        int skill_id PK, FK
    }
    APPLICATIONS {
        uuid id PK
        uuid job_id FK
        uuid candidate_id FK
        enum stage "... | hired | rejected | withdrawn"
        text cover_letter
        float match_score "set by ProcessApplication"
    }
    JOB_SECTIONS {
        bigint id PK
        uuid job_id FK
        enum kind "summary | responsibility | requirement | benefit"
        smallint position
        text content
    }
    JOB_KEYWORDS {
        uuid job_id PK, FK
        string keyword PK
        float score "0 < score <= 1"
    }
    JOB_EXTRACTED_SKILLS {
        uuid job_id PK, FK
        int skill_id PK, FK
        int mentions
    }
    APPLICATION_STAGE_CHANGES {
        bigint id PK
        uuid application_id FK
        enum from_stage "null for the first"
        enum to_stage
        text note
        timestamptz changed_at
    }
    NOTIFICATIONS {
        bigint id PK
        string dedupe_key UK "one message, once"
        string recipient
        string subject
        uuid application_id FK
    }
```

The Module 2 tables are explained where they are used: the job content tables in
[WORKFLOWS.md §3](WORKFLOWS.md#3-publishjob), the stage history and notifications in
[WORKFLOWS.md §4](WORKFLOWS.md#4-processapplication).

## 2. Normalisation

Normalisation is the discipline of storing each fact exactly once, so that it cannot be
updated in one place and left stale in another.

| Form | The rule | How this schema meets it |
|---|---|---|
| 1NF | Every column holds one atomic value; no lists, no repeating groups | Skills moved out of array columns into rows (§2.1) |
| 2NF | No column depends on only *part* of a composite key | The only composite keys are the two join tables, which have no other columns |
| 3NF | No column depends on another non-key column | No derived or copied data: an application stores `job_id`, never the job's title |

### 2.1 Skills: from arrays to a lookup table

Module 1 stored skills as Postgres arrays: `jobs.required_skills text[]` and
`candidates.skills text[]`. Practical and fast — but a list in a column breaks 1NF, and
the schema showed the classic symptoms:

| Problem | With arrays | With `skills` + join tables |
|---|---|---|
| **Update anomaly** — rename "postgres" to "postgresql" | Rewrite every array containing it, on two tables. Miss one and the vocabulary splits | Update one row in `skills` |
| **No vocabulary** — which skills exist? | `SELECT DISTINCT unnest(...)` over both tables, every time | `SELECT name FROM skills` — and `GET /skills` |
| **Facts about the link** — "required vs nice-to-have", a candidate's years with one skill | Nowhere to put them | A column on the join table |
| **Matching a description to skills** (Module 2's extractor) | Nothing to match against | Match against `skills.name` |

Each skill is now one row in `skills`; `job_skills` and `candidate_skills` record which
job requires, and which candidate has, which skill.

**Design choices in the new tables:**

- `skills.id` is an integer identity, not a UUID. It is a lookup table, joined on
  constantly; UUIDs on jobs and candidates exist to stop enumeration of business data,
  and a skill name is not sensitive. `GENERATED ALWAYS` refuses client-supplied ids.
  The choice pays off more as jobs grow: the vocabulary stays small, but `job_skills`,
  `job_extracted_skills` and `candidate_skills` hold several rows per job or candidate,
  and every one of those rows and index entries carries a 4-byte skill id, not a
  16-byte UUID. UUIDv7 would not help here; it fixes insert order, not size.
- `skills.name` has a unique constraint *and* a check constraint
  (`name = lower(btrim(name))`). The API normalises names, but the database guarantees
  it — so "Python" can never sit beside "python" as a second row, whoever writes.
- Join tables have a composite primary key `(owner_id, skill_id)`: one link per pair,
  enforced. Foreign keys `CASCADE` from the owner (delete a job, its links go) and
  `RESTRICT` from the skill (a skill in use cannot be deleted).
- Skills are created implicitly with `INSERT ... ON CONFLICT DO NOTHING`, which is safe
  when two requests introduce the same new skill at once. A `SELECT`-then-`INSERT` races.

**What did not change:** the API. Jobs still expose `required_skills: string[]` and
candidates `skills: string[]`; the model translates. The frontend needed no change.
The one visible difference is ordering — skills now come back alphabetically.

**Tradeoff.** Reading a job now needs a join, where the array came free with the row.
The ORM loads skills for a whole result page with a single extra
`WHERE job_id IN (...)` query (`lazy="selectin"`), so a page of 20 jobs costs two
queries, not twenty-one.

### 2.2 What was deliberately not normalised

- **`department` and `location`** stay free-text columns. There is no business rule
  attached to either yet; a lookup table would add joins and an admin screen for no
  gain. If departments ever get budgets or owners, they become a table then.
- **Enums** (`status`, `stage`, `employment_type`) stay native Postgres enums. They are
  closed sets owned by the code, not data owned by users.

### 2.3 Accounts: one email, one place

Authentication added `users`: the account. It holds what identifies a person and lets
them sign in (email, password hash) and what they may do (role). Everything else about
them lives on a profile: `candidates` for a candidate, `recruiters` for a recruiter or
an admin.
The table is `users`, not `credentials`, because every other table points at the
person, not at their password — and `credentials` is the name a later table would need,
with one row per sign-in method (a password, a Google login, a passkey). A candidate's
email had lived on `candidates`; keeping a copy on both tables would store one fact
twice, free to drift. It moved to `users`, and the API reads it through the profile's
relationship to its account.

The link is a **shared primary key**: `candidates.id` is the profile's primary key *and*
a foreign key to `users.id`. Four kinds of key meet in this schema, each doing one job:

| Key | Example | What it guarantees |
|---|---|---|
| Primary key | `users.id`, `jobs.id` | One row per id, and the index every lookup by id uses |
| Foreign key | `applications.candidate_id → candidates.id` | No row points at something missing; `ON DELETE CASCADE` removes the dependents |
| Composite primary key | `job_skills (job_id, skill_id)` | The *pair* is unique — a job lists a skill once |
| Primary key that is also a foreign key | `candidates.id → users.id` | One profile per account, by construction |

A separate `candidates.user_id` column would have needed its own unique constraint to
stay one-to-one, plus an index. The shared key gets both for free, and makes ownership
one comparison: an application is yours when `candidate_id` equals your user id.
Deleting the account cascades to the profile, its applications and its refresh tokens.

`recruiters` follows the same shape: `recruiters.id` is the primary key and a foreign key
to `users.id`. One table with every profile column would leave a candidate's
`resume_url` empty on every recruiter row, and the database could no longer require a
candidate's fields. What neither profile table checks is the account's role: the
database would accept a `recruiters` row for a candidate's account. Only the code that
creates profiles (registration, and the recruiter CLI) guarantees the match.

## 3. Constraints

The database refuses invalid data itself, whichever client wrote it.

| Constraint | Guarantees |
|---|---|
| `uq_applications_job_candidate` | A candidate applies to a job at most once — holds under concurrency |
| `uq_users_email` + `ck_users_email_lowercase` | One account per address, case-insensitively (on `candidates` before authentication) |
| `fk_candidates_id_users`, `fk_recruiters_id_users` | Every profile belongs to exactly one account |
| `uq_refresh_tokens_token_hash` | A refresh token resolves to one row |
| `uq_invitations_token_hash` | An invitation link resolves to one row |
| `user_role` enum | A role is `RECRUITER`, `CANDIDATE` or `ADMIN` — nothing else |
| `uq_skills_name` + `ck_skills_name_normalised` | One row per skill |
| `ck_jobs_min_experience_non_negative`, `ck_candidates_years_experience_non_negative` | No negative experience |
| `ck_jobs_max_applications_positive` | A cap, if set, is at least 1 |
| `ck_applications_match_score_range` | A score is a percentage, 0–100, or not scored yet |
| `ck_candidates_full_name_not_blank`, `ck_recruiters_full_name_not_blank` | No blank names: at least two characters once trimmed, as the API requires |
| Foreign keys | No application or skill link points at a missing row |

Every constraint and index follows one naming convention (`pk_`, `fk_`, `uq_`, `ck_`,
`ix_`), declared on `Base.metadata`. Predictable names are what let a migration drop or
alter a constraint reliably — see [MIGRATIONS.md §5](MIGRATIONS.md#5-naming-conventions).

## 4. Indexes

An index is a sorted copy of some columns, pointing back at the rows. It makes the reads
that match its shape fast, and makes every write to the table slightly slower — so each
one must earn its place. Module 1 indexed columns one at a time; they are now designed
around the queries the services actually run.

| Index | Serves |
|---|---|
| `ix_jobs_status_created_at` | `WHERE status = ? ORDER BY created_at DESC LIMIT 20` — candidates browsing open jobs, the hottest query |
| `ix_jobs_created_at` | The same listing with no status filter |
| `ix_jobs_title_trgm` (GIN, pg_trgm) | `title ILIKE '%term%'` |
| `ix_candidates_created_at` | Candidate listing, newest first |
| `ix_candidates_full_name_trgm` (GIN, pg_trgm) | `full_name ILIKE '%term%'` |
| `uq_applications_job_candidate` | The duplicate rule, and every lookup by `job_id` (its leading column) |
| `ix_applications_candidate_id_stage` | The active-application count, run on every apply |
| `ix_applications_job_id_created_at` | A job's applications, newest first |
| `ix_applications_stage_created_at`, `ix_applications_created_at` | The recruiter's queue across all jobs: newest first, with or without a stage — read in order and stopped after a page, instead of the whole table sorted |
| `ix_skills_name_pattern` (`text_pattern_ops`) | The skill picker's prefix search, `name LIKE 'py%'`, which the unique index cannot serve under the `en_US` collation |
| `ix_job_skills_skill_id`, `ix_candidate_skills_skill_id` | "Which jobs need kafka?" — the primary keys only serve lookups by owner |
| `uq_users_email` | Every sign-in: `WHERE email = ?` |
| `uq_refresh_tokens_token_hash` | Every refresh and sign-out: `WHERE token_hash = ?` |
| `ix_refresh_tokens_user_id` | Revoking all of a user's sessions, and `ON DELETE CASCADE` from `users` — without it, both scan the table |
| `uq_invitations_token_hash` | Opening and accepting a link: `WHERE token_hash = ?` |
| `ix_invitations_user_id` | Replacing or deleting a person's links, the team page's expiry lookup, and the cascade from `users` |

Authentication added three indexes and no more; invitations two more of the same kinds.
Each comes with a unique constraint that must exist anyway, or serves a foreign key that
is deleted through. Nothing is indexed on `role`, `deactivated_at` or `expires_at`: no
query filters on them. (`invitations.created_by` is not indexed either: nothing looks
invitations up by admin, and admins are deactivated, not deleted, so its `SET NULL`
cascade practically never runs.)

### 4.1 What changed, and why

| Module 1 index | Problem | Now |
|---|---|---|
| `ix_jobs_title` (B-tree) | A B-tree matches known *prefixes*. `ILIKE '%engineer%'` starts with a wildcard, so the index could never be used | Trigram GIN index: matches any substring of 3+ characters |
| `ix_jobs_status` | Served the filter but not the sort: to find the newest 20 published jobs, Postgres fetched all of them and sorted | `(status, created_at)`: walks the published slice backwards and stops after 20 |
| `ix_applications_job_id` | Duplicated the unique index on `(job_id, candidate_id)`, whose leading column already serves `job_id` | Dropped |
| `ix_applications_candidate_id` | Served half of the active-count query | `(candidate_id, stage)` serves all of it |
| `ix_applications_stage` | Six distinct values: any one stage is a large slice of the table, so the planner prefers a sequential scan | Dropped. Later (9c4f7d2e1b60) `(stage, created_at)` came back for a different query: the cross-job queue reads the *newest page* of a stage, and the index hands it over in order — a filter alone was never the point |
| `ix_job_extracted_skills_skill_id` | Every read of that table is by `job_id`, and skills are never deleted, so the index only cost a write per publish | Dropped (9c4f7d2e1b60) |

### 4.2 Measured

20,000 jobs, 50,000 candidates, 305,000 applications (one "hot" job holding 5,000),
`EXPLAIN ANALYZE` before and after migration `e91a6c3f0b58`. Reproduce with
[scripts/index-benchmark](../scripts/index-benchmark/README.md).

| Query | Before | After | |
|---|---|---|---|
| Browse published jobs, newest 20 | Seq scan, 14,000 rows, sort — **5.25 ms** | Backward index scan, 20 rows — **0.14 ms** | 37× |
| Job title search | Seq scan, 20,000 rows — **15.9 ms** | Trigram bitmap scan — **3.5 ms** | 4.5× |
| Candidate name search | Seq scan, 50,000 rows — **34.1 ms** | Trigram bitmap scan — **6.4 ms** | 5.3× |
| Hot job, newest 20 applications | 5,014 rows fetched, then sorted — **1.34 ms** | Backward index scan, 20 rows — **0.09 ms** | 15× |
| Active applications for a candidate | Index on `candidate_id` — 0.14 ms | Index on `(candidate_id, stage)` — 0.10 ms | ≈ |

The wins grow with the table: a sequential scan is linear in the row count; an index
scan that stops after 20 entries is not.

On the write side, `applications` — the most write-heavy table — went from five indexes
to four, so every insert maintains one fewer.

## 5. Concurrency

Constraints cover the rules that can be phrased as "unique". Two rules cannot:

- a candidate may hold at most N active applications;
- a job may accept at most `max_applications`.

Both are *count, then insert*. Run concurrently, every request can count before any of
them commits, and all of them pass. `tests/test_applications.py` reproduces it
deterministically: before the fix, a job capped at 1 accepted 5 applications.

The fix is a row lock. `apply_to_job` locks the job row, then the candidate row
(`SELECT ... FOR NO KEY UPDATE`), and holds both until it commits. A competing
application waits at the lock, then counts the row the first one inserted.

- **Lock order is fixed** — job, then candidate — on every path. Two transactions that
  take the same two locks in opposite orders can each hold one and wait for the other:
  a deadlock.
- **`FOR NO KEY UPDATE`**, not `FOR UPDATE`: it excludes other appliers, but does not
  block unrelated inserts that merely reference the row through a foreign key.
- **Cost:** applications to one job are serialised. Each holds the lock for a few
  milliseconds, so one job still takes hundreds per second. Uncapped jobs could skip
  the job lock if that ever matters.

`advance_stage` locks the application row for the same reason: two recruiters moving one
application at once would otherwise both read the old stage, and the second write would
silently discard the first.

## 6. Writes and round trips

Every model with timestamps sets `eager_defaults`, so the database-generated
`created_at` / `updated_at` come back in the same statement that writes the row:

```sql
INSERT INTO jobs (...) VALUES (...) RETURNING jobs.created_at, jobs.updated_at
UPDATE jobs SET title = $1, updated_at = now() WHERE jobs.id = $2 RETURNING jobs.updated_at
```

Module 1 followed each commit with `session.refresh()` — a second round trip — to read
them. Each service function is one transaction: it commits once, at the end, or rolls
back entirely.
