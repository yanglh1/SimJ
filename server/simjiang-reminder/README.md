# simJ Cloud Reminder Service

Cloud reminder backend for simJ.

Features:

- Multi-user API keys with per-key isolated data
- Revisioned sync with conflict detection and deletion tombstones
- Merge, replace, backup listing and explicit backup restore
- Telegram and SMTP test endpoints
- Periodic expiry scan every 30 minutes
- Per-user daily time gate (including midnight); zero advance days means expiry day only
- Numberless LPA records sync by ID and never trigger phone expiry notifications
- Authenticated `GET /api/reminder-status` distinguishes credential completeness (`telegramReady`, `emailReady`) from switches (`telegramEnabled`, `emailEnabled`, `cloudEnabled`)
- Failed deliveries remain retryable; successful deliveries are deduplicated per day and channel

The service defaults to `127.0.0.1:8787`. Put it behind an HTTPS reverse proxy before using it from the App. The App intentionally rejects remote HTTP URLs.

The App does not upload Telegram or SMTP credentials in sync snapshots or backups. Test requests use submitted credentials for one request and do not persist them. Automatic cloud notifications require separate server-side credential configuration.

For a registered key, `GET /api/sync` returns an empty snapshot at `revision: 0` until the first write. Send that revision as `baseRevision` in `POST /api/sync`. A stale write returns HTTP 409; fetch again before retrying. Deleted record IDs are retained as tombstones to prevent reappearance from a stale device. Explicit backup restore may reintroduce records.

Systemd service name on VPS:

```text
simjiang-reminder
```

See the repository root `simjiang-reminder-deploy-guide.md` for the current deployment procedure. The deploy guide is intentionally kept separate from the implementation so it cannot silently ship an obsolete embedded server.

## Upgrading for preview 3076

Back up the current service and SQLite database before the upgrade. Stop the existing service, update server.py, and restart with the same data directory and environment. Startup adds record_aliases and reminder_claims without replacing existing records. Check the authenticated sync response for recordMergeVersion 2 before using explicit restore. Keep the old service stopped to avoid duplicate sends during migration.

Normal sync retains deletion markers. Only explicit replacement or backup restore can revive supplied IDs. After upgrading, sync each device before deleting a shared number so the service learns its local ID. Matching uses the country code and phone digits. Record metadata, expiry and ordering use separate millisecond timestamps. A tie on a positive timestamp keeps server data. Keep device clocks synchronized.

Each notification is claimed for up to ten minutes. Successful sends are recorded, failed attempts may be retried. A crash after a provider accepts a message but before SQLite records success can result in a later duplicate.
