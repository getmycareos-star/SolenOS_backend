# SolenOS PostgreSQL backup and recovery verification

## Purpose

This runbook verifies that a PostgreSQL logical backup can be restored into a separate database and that synthetic caregiver and anonymous-session identity, persisted consent, care evidence, document bytes, care-event links, correction history and LCR revision history remain associated.

A backup file, a successful `pg_dump`, or a successful `pg_restore` command alone is not a recovery pass.

## Safety boundary

- Use two dedicated PostgreSQL databases containing synthetic data only.
- The source database name must contain `test` or `backup`; the restore database name must contain `test`, `restore` or `recovery`.
- Never point either URL at production or a database containing real caregiver records.
- The restore command uses `pg_restore --clean --if-exists`. It drops/recreates objects in the target database. Treat the target as disposable.
- Do not place database URLs, passwords, dump files, or real care data in Git, CI logs, tickets, or this report.
- The runner inserts uniquely named synthetic fixtures into the source database. Use a disposable source database that has already been migrated to the current Alembic head.

## Prerequisites

- PostgreSQL client tools (`pg_dump` and `pg_restore`) installed and compatible with the PostgreSQL server version.
- Python dependencies installed from `backend`.
- Both databases are reachable by the same operator.
- The restore database is empty/disposable and the operator has permission to create/replace schema objects.
- Both databases use the same supported PostgreSQL major version for this first recovery exercise.
- If `DOCUMENT_STORAGE_BACKEND=s3`, the runner also needs the configured `DOCUMENT_S3_*` variables and access to the synthetic document bucket.

## Execute

From `backend`:

```powershell
$env:SOLENOS_BACKUP_SOURCE_DATABASE_URL = "postgresql+psycopg://USER:PASSWORD@HOST:PORT/solenos_backup_test"
$env:SOLENOS_BACKUP_RESTORE_DATABASE_URL = "postgresql+psycopg://USER:PASSWORD@HOST:PORT/solenos_recovery_test"
python scripts/verify_backup_restore.py
```

Use actual credentials only in the local shell/session. Do not commit them or paste them into logs.

The script:
1. Rejects identical databases and production-named databases.
2. Inserts a uniquely identified synthetic caregiver, care recipient, second caregiver/person, observation evidence, care event, binary document, correction and LCR state revision into the source database.
3. Runs a real custom-format `pg_dump`.
4. Restores that dump into the isolated restore database with `pg_restore`.
5. Verifies caregiver/person ownership, evidence provenance/hash, event/evidence association, exact document bytes/size/SHA-256, correction history, LCR revision history and cross-caregiver isolation.
6. Emits a machine-readable PASS/FAIL report with measured backup size, backup/restore durations and end-to-end duration. CI retains the sanitized report as a 30-day workflow artifact; the raw database dump is not uploaded.
7. The dedicated GitHub Actions workflow `Backup and recovery verification` runs the existing real-Uvicorn PostgreSQL anonymous-session E2E suite against the restored database. It first discovers the exact synthetic caregiver fixture from the backup run and reads that caregiver's identity, evidence, care event, LCR projection and document bytes through authenticated APIs; it then covers authenticated reads/writes, token revocation/refresh, cross-caregiver denial and persistence across a Uvicorn restart.

For a local full check, after the backup/restore script passes, point the application at the restored database and run the real HTTP/PostgreSQL E2E suite:

```powershell
$env:DATABASE_URL = $env:SOLENOS_BACKUP_RESTORE_DATABASE_URL
$env:SECRET_KEY = "local-ci-only-secret-key-long-enough-for-test-runtime"
$env:APP_ENV = "test"
python scripts/postgres_anonymous_e2e.py
```

This second test creates additional synthetic records in the restored target and starts a local Uvicorn process. Keep the target disposable. A non-zero exit code or any failed assertion in either command is a failed recovery exercise. Preserve the sanitized report and investigate before retrying. Do not manually edit the restored data to make assertions pass.

## What this check does not prove

- It does not connect to or restore the live production database.
- It does not verify a provider-managed automated backup schedule, retention policy, point-in-time recovery, WAL archiving, or cross-region copies.
- The SQL verifier's cross-caregiver check is a relational ownership assertion; the separate PostgreSQL HTTP E2E suite is required to prove application authorization against the restored database.
- When `DOCUMENT_STORAGE_BACKEND=s3` is enabled, the runner also creates a synthetic object, takes the PostgreSQL backup, removes that synthetic object, restores the database, and rebuilds the exact object key from the PostgreSQL recovery copy before checksum verification. With the default `postgres` backend, it verifies the existing database-backed binary path.
- This does not verify an independent object-store backup bucket, provider versioning, point-in-time object recovery, retention, or cross-region replication. Those remain separate recovery controls and must not be claimed from this synthetic same-bucket object-loss test.
- It does not establish a production RPO or RTO target. The report records observed backup/restore duration only. Define approved targets from the real backup cadence, data-loss tolerance and recovery operations, then test against those targets.

## Release gate and evidence record

Do not mark backup recovery as verified until a fresh run against disposable PostgreSQL databases reports PASS and the operator has reviewed:

- source and restore database names (never credentials);\n- the sanitized JSON report artifact and its PASS/FAIL status;
- backup artifact format and size, stored outside the repository;
- measured backup and restore durations;
- fixture counts and all verification assertions;
- PostgreSQL server/client versions and Alembic revision at the time of the run;
- operator, run timestamp, sanitized logs and any deviations.

Treat the `Backup and recovery verification` workflow as a required main-branch release check; configure branch protection/rulesets to require it before production releases. Production readiness additionally requires a separate, authorized recovery exercise using the actual provider backup mechanism and a production-equivalent isolated target. Never perform that exercise by restoring over production.

## Document binary storage recovery

- `DOCUMENT_STORAGE_BACKEND=postgres` keeps the original binary in PostgreSQL, matching the existing production behavior.
- `DOCUMENT_STORAGE_BACKEND=s3` writes the original binary to the configured S3-compatible bucket and retains a PostgreSQL recovery copy. API reads use the object-store copy and verify its size and SHA-256 checksum.
- `python scripts/verify_document_binary_storage.py` is a read-only, bounded-page audit. In PostgreSQL mode it verifies the stored binary. In S3 mode it verifies the primary object-store bytes **and independently verifies the PostgreSQL recovery copy** against the same persisted size and SHA-256. A valid S3 object must not conceal a missing or corrupt recovery copy, and a valid recovery copy must not conceal a missing or corrupt primary object. The report distinguishes the two storage layers.
- When S3 is enabled, `python scripts/verify_backup_restore.py` simulates loss of the synthetic object after the PostgreSQL dump and rebuilds it from the restored database copy before verifying the checksum.
- This is not proof of independent bucket backup, versioning, retention, or cross-region replication. Those controls remain unverified until a separate backup target and provider recovery test exist.

## Live Railway production evidence (observed 2026-12-05)

The Railway production Postgres service was inspected read-only. At the time of inspection:

- Point-in-time recovery was disabled.
- No automatic backup schedules were configured.
- The service's volume backup inventory was empty.
- The production backend's latest successful deployment was commit `474499444aee362de818738367abe667180d96f8` from 2026-11-20; current `main` changes have not been deployed.
- The production environment already contained four staged configuration changes. They were not accepted or modified during this work.

Therefore the existing synthetic PostgreSQL backup/restore workflow is useful CI evidence, but **production backup/recovery is not verified**. A real provider-managed backup schedule or PITR archive, followed by restoration into a separate isolated Railway service and application-level verification, is still required. Do not infer production protection from the weekly synthetic CI run.

Railway reports automatic backup schedules and manual volume backups as plan-dependent features. Do not enable or stage a paid backup/PITR feature without explicit cost approval. The absence of a production backup is a release blocker, not a reason to silently incur a new recurring charge.

