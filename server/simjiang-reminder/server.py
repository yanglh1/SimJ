#!/usr/bin/env python3
import json, sqlite3, time, threading, ssl, smtplib, urllib.parse, urllib.request, secrets, re, uuid, os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from email.mime.text import MIMEText
from email.header import Header
from email.utils import formataddr
from pathlib import Path
from datetime import date, datetime, time as clock_time

DEFAULT_BASE = Path('/opt/simjiang-reminder')
BASE = Path(os.getenv('SIMJ_BASE') or DEFAULT_BASE)
DB = BASE / 'data.db'
HOST = os.getenv('SIMJ_HOST', '127.0.0.1')
PORT = int(os.getenv('SIMJ_PORT', '8787'))
KEY_RE = re.compile(r'^[A-Za-z0-9_-]{24,80}$')
SCHEMA_VERSION = '3'
DEFAULT_CHECK_HOUR = int(os.getenv('SIMJ_REMINDER_HOUR') or '9')
DEFAULT_CHECK_MINUTE = int(os.getenv('SIMJ_REMINDER_MINUTE') or '0')
_next_check_at = 0.0


class SyncConflict(Exception):
    pass


class InvalidBackup(Exception):
    pass


def clean_key(k):
    return ''.join(str(k or '').strip().split())


def new_key():
    return secrets.token_urlsafe(24)


def commit_and_checkpoint(conn):
    conn.commit()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:
        print("checkpoint error", e, flush=True)


def ensure_tables(conn):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=1")
    conn.execute("""create table if not exists users(
        api_key text primary key,
        nickname text not null default '',
        enabled integer not null default 1,
        created_at integer not null,
        updated_at integer not null,
        revision integer not null default 0
    )""")
    conn.execute("""create table if not exists user_settings(
        api_key text primary key,
        remind_days integer not null default 7,
        remind_hour integer not null default 9,
        remind_minute integer not null default 0,
        tg_enabled integer not null default 0,
        bot_token text not null default '',
        chat_id text not null default '',
        cloud_tg_enabled integer not null default 1,
        smtp_enabled integer not null default 0,
        smtp_host text not null default '',
        smtp_port integer not null default 465,
        smtp_user text not null default '',
        smtp_pass text not null default '',
        smtp_from text not null default '',
        smtp_to text not null default '',
        cloud_email_enabled integer not null default 1,
        updated_at integer not null,
        data_json text not null default '{}'
    )""")
    conn.execute("""create table if not exists user_records(
        api_key text not null,
        record_id text not null,
        country_code text not null default '',
        number text not null default '',
        number_digits text not null default '',
        operator text not null default '',
        expire_date text not null default '',
        updated_at integer not null,
        data_json text not null default '{}',
        primary key(api_key, record_id)
    )""")
    conn.execute("""create table if not exists deleted_records(
        api_key text not null,
        record_id text not null,
        primary key(api_key, record_id)
    )""")
    conn.execute("""create table if not exists record_aliases(
        api_key text not null, alias text not null, canonical text not null,
        primary key(api_key, alias)
    )""")
    conn.execute("""create table if not exists reminder_claims(
        api_key text not null, record_id text not null, channel text not null, day text not null,
        token text not null, claimed_at integer not null,
        primary key(api_key, record_id, channel, day)
    )""")
    conn.execute("""create table if not exists sent_log(
        api_key text not null,
        record_id text not null,
        channel text not null,
        day text not null,
        primary key(api_key, record_id, channel, day)
    )""")
    conn.execute("""create table if not exists sync_backups(
        id integer primary key autoincrement,
        api_key text not null,
        payload text not null,
        reason text not null default '',
        records_count integer not null default 0,
        created_at integer not null
    )""")
    conn.execute("""create table if not exists schema_meta(
        key text primary key,
        value text not null
    )""")
    if 'revision' not in table_columns(conn, 'users'):
        conn.execute("ALTER TABLE users ADD COLUMN revision integer not null default 0")
    conn.execute("insert or ignore into schema_meta(key,value) values(?,?)", ('version', SCHEMA_VERSION))
    conn.commit()


def migrate_legacy(conn):
    def table_exists(name):
        return bool(conn.execute("select 1 from sqlite_master where type='table' and name=?", (name,)).fetchone())

    def has_column(table, col):
        return any(r['name'] == col for r in conn.execute("pragma table_info('%s')" % table).fetchall())

    def ensure_column(table, col, typedef):
        if table_exists(table) and not has_column(table, col):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, typedef))

    # Rename legacy raw-payload users table out of the way so new schema can be created.
    if table_exists('users') and has_column('users', 'payload'):
        conn.execute('DROP TABLE IF EXISTS users_legacy_tmp')
        conn.execute('ALTER TABLE users RENAME TO users_legacy_tmp')
    if table_exists('user_meta') and table_exists('user_meta_legacy'):
        conn.execute('DROP TABLE IF EXISTS user_meta_legacy')
    if table_exists('user_meta'):
        conn.execute('ALTER TABLE user_meta RENAME TO user_meta_legacy')

    # Preserve old backup table if it lacks new columns.
    if table_exists('sync_backups') and (not has_column('sync_backups', 'reason') or not has_column('sync_backups', 'records_count')):
        conn.execute('DROP TABLE IF EXISTS sync_backups_legacy_tmp')
        conn.execute('ALTER TABLE sync_backups RENAME TO sync_backups_legacy_tmp')

    ensure_tables(conn)
    ensure_column('sync_backups', 'reason', "text not null default ''")
    ensure_column('sync_backups', 'records_count', "integer not null default 0")

    # Migrate payload-based users into structured tables.
    src_users = None
    if table_exists('users_legacy_tmp'):
        src_users = 'users_legacy_tmp'
    elif table_exists('users_legacy'):
        src_users = 'users_legacy'
    elif table_exists('users') and has_column('users', 'payload'):
        src_users = 'users'
    if src_users:
        meta_map = {}
        meta_src = 'user_meta_legacy' if table_exists('user_meta_legacy') else None
        if meta_src:
            for r in conn.execute('SELECT api_key, nickname, created_at, enabled FROM %s' % meta_src).fetchall():
                meta_map[r['api_key']] = r
        now = int(time.time())
        for r in conn.execute('SELECT api_key, payload, updated_at FROM %s' % src_users).fetchall():
            api = r['api_key']
            payload_text = r['payload'] or '{}'
            try:
                payload = json.loads(payload_text)
            except Exception:
                payload = {}
            updated_at = int(r['updated_at'] or now)
            meta = meta_map.get(api)
            nickname = (meta['nickname'] if meta else '') or ''
            enabled = int(meta['enabled']) if meta else 1
            created_at = int(meta['created_at']) if meta else updated_at
            conn.execute('INSERT OR REPLACE INTO users(api_key, nickname, enabled, created_at, updated_at) VALUES(?,?,?,?,?)', (api, nickname[:50], 1 if enabled else 0, created_at, updated_at))
            upsert_settings_from_payload(conn, api, payload.get('settings') or {})
            replace_records(conn, api, payload.get('records') or [])
            conn.execute('INSERT INTO sync_backups(api_key, payload, reason, records_count, created_at) VALUES(?,?,?,?,?)',
                         (api, payload_text, 'migrate-v3', len(payload.get('records') or []), now))
        conn.execute('DROP TABLE IF EXISTS %s' % src_users)

    # Import old backup rows if they were preserved.
    if table_exists('sync_backups_legacy_tmp'):
        rows = conn.execute('SELECT * FROM sync_backups_legacy_tmp').fetchall()
        now = int(time.time())
        for r in rows:
            api = r['api_key']
            payload_text = r['payload'] if 'payload' in r.keys() else '{}'
            created_at = int(r['backed_up_at']) if 'backed_up_at' in r.keys() else now
            records_count = 0
            if payload_text:
                try:
                    records_count = len((json.loads(payload_text) or {}).get('records') or [])
                except Exception:
                    records_count = 0
            conn.execute('INSERT INTO sync_backups(api_key, payload, reason, records_count, created_at) VALUES(?,?,?,?,?)',
                         (api, payload_text, 'legacy', records_count, created_at))
        conn.execute('DROP TABLE IF EXISTS sync_backups_legacy_tmp')

    if table_exists('user_meta_legacy'):
        conn.execute('DROP TABLE IF EXISTS user_meta_legacy')
    commit_and_checkpoint(conn)


def table_columns(conn, table):
    try:
        return [r['name'] for r in conn.execute("pragma table_info('%s')" % table).fetchall()]
    except Exception:
        return []


def ensure_runtime_migrations(conn):
    cols = table_columns(conn, 'sent_log')
    if cols:
        if 'expire_date' not in cols:
            conn.execute("ALTER TABLE sent_log ADD COLUMN expire_date text not null default ''")
        if 'sent_at' not in cols:
            conn.execute("ALTER TABLE sent_log ADD COLUMN sent_at integer not null default 0")
        if 'status' not in cols:
            conn.execute("ALTER TABLE sent_log ADD COLUMN status text not null default 'success'")
        if 'message' not in cols:
            conn.execute("ALTER TABLE sent_log ADD COLUMN message text not null default ''")
    conn.execute("""create table if not exists reminder_runs(
        id integer primary key autoincrement,
        scope text not null default 'all',
        api_key text not null default '',
        checked_at integer not null,
        stats_json text not null default '{}'
    )""")
    conn.commit()

def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_user(api_key, nickname=''):
    conn = db()
    now = int(time.time())
    conn.execute('INSERT OR IGNORE INTO users(api_key, nickname, enabled, created_at, updated_at) VALUES(?,?,?,?,?)', (api_key, (nickname or '')[:50], 1, now, now))
    commit_and_checkpoint(conn)
    conn.close()


def user_enabled(api_key):
    api_key = clean_key(api_key)
    if not KEY_RE.match(api_key):
        return False
    conn = db()
    row = conn.execute('SELECT enabled FROM users WHERE api_key=?', (api_key,)).fetchone()
    conn.close()
    return bool(row and int(row['enabled']) == 1)


def reminder_days(settings, default=7):
    for name in ('remindDays', 'remind天'):
        value = settings.get(name)
        if value not in (None, ''):
            return int(value)
    return default


def upsert_settings_from_payload(conn, api_key, settings):
    if settings is None:
        settings = {}
    now = int(time.time())
    remind_days = reminder_days(settings)
    hour, minute = settings.get('remindHour'), settings.get('remindMinute')
    remind_hour = DEFAULT_CHECK_HOUR if hour in (None, '') else int(hour)
    remind_minute = DEFAULT_CHECK_MINUTE if minute in (None, '') else int(minute)
    settings = {**settings, 'remindDays': remind_days, 'remind天': remind_days,
                'remindHour': remind_hour, 'remindMinute': remind_minute}
    tg_enabled = 1 if settings.get('tgEnabled') else 0
    bot_token = settings.get('botToken', '')
    chat_id = settings.get('chatId', '')
    cloud_tg_enabled = 1 if settings.get('cloudTelegramEnabled', True) else 0
    smtp_enabled = 1 if settings.get('smtpEnabled') else 0
    smtp_host = settings.get('smtpHost', '')
    smtp_port = int(settings.get('smtpPort') or 465)
    smtp_user = settings.get('smtpUser', '')
    smtp_pass = settings.get('smtpPass', '')
    smtp_from = settings.get('smtpFrom', '')
    smtp_to = settings.get('smtpTo', '')
    cloud_email_enabled = 1 if settings.get('cloudEmailEnabled', True) else 0
    conn.execute('''INSERT OR REPLACE INTO user_settings(
        api_key, remind_days, remind_hour, remind_minute, tg_enabled, bot_token, chat_id, cloud_tg_enabled, smtp_enabled, smtp_host, smtp_port, smtp_user, smtp_pass, smtp_from, smtp_to, cloud_email_enabled, updated_at, data_json
    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
    (api_key, remind_days, remind_hour, remind_minute, tg_enabled, bot_token, chat_id, cloud_tg_enabled, smtp_enabled, smtp_host, smtp_port, smtp_user, smtp_pass, smtp_from, smtp_to, cloud_email_enabled, now, json.dumps(settings, ensure_ascii=False)))


def replace_records(conn, api_key, records):
    conn.execute('DELETE FROM user_records WHERE api_key=?', (api_key,))
    now = int(time.time())
    for r in records or []:
        rec_id = r.get('id') or str(uuid.uuid4())
        cc = r.get('countryCode', '')
        num = r.get('number', '')
        num_digits = ''.join(ch for ch in str(num) if ch.isdigit())
        operator = r.get('operator', '')
        expire = str(r.get('expireDate', '') or '')
        conn.execute('INSERT OR REPLACE INTO user_records(api_key, record_id, country_code, number, number_digits, operator, expire_date, updated_at, data_json) VALUES(?,?,?,?,?,?,?,?,?)',
                     (api_key, rec_id, cc, num, num_digits, operator, expire, now, json.dumps(r, ensure_ascii=False)))


def load_settings_dict(conn, api_key):
    row = conn.execute('SELECT * FROM user_settings WHERE api_key=?', (api_key,)).fetchone()
    if not row:
        return {}
    try:
        data = json.loads(row['data_json']) if row['data_json'] else {}
    except Exception:
        data = {}
    # Older rows may have stored 7 in SQL even when JSON explicitly requested 0.
    data['remindDays'] = data['remind天'] = reminder_days(data, row['remind_days'])
    data.setdefault('remindHour', row['remind_hour'])
    data.setdefault('remindMinute', row['remind_minute'])
    data.setdefault('tgEnabled', bool(row['tg_enabled']))
    data.setdefault('botToken', row['bot_token'])
    data.setdefault('chatId', row['chat_id'])
    data.setdefault('cloudTelegramEnabled', bool(row['cloud_tg_enabled']))
    data.setdefault('smtpEnabled', bool(row['smtp_enabled']))
    data.setdefault('smtpHost', row['smtp_host'])
    data.setdefault('smtpPort', row['smtp_port'])
    data.setdefault('smtpUser', row['smtp_user'])
    data.setdefault('smtpPass', row['smtp_pass'])
    data.setdefault('smtpFrom', row['smtp_from'])
    data.setdefault('smtpTo', row['smtp_to'])
    data.setdefault('cloudEmailEnabled', bool(row['cloud_email_enabled']))
    return data


def load_records_list(conn, api_key):
    out = []
    for row in conn.execute('SELECT * FROM user_records WHERE api_key=?', (api_key,)).fetchall():
        try:
            rec = json.loads(row['data_json']) if row['data_json'] else {}
        except Exception:
            rec = {}
        if not rec.get('id'):
            rec['id'] = row['record_id']
        out.append(rec)
    return out


def set_cloud_enabled(conn, api_key, enabled):
    if not isinstance(enabled, bool):
        raise ValueError('enabled must be a boolean')
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        settings = load_settings_dict(conn, api_key)
        if settings.get('cloudEnabled') != enabled:
            upsert_settings_from_payload(conn, api_key, {**settings, 'cloudEnabled': enabled})
            conn.execute('UPDATE users SET updated_at=?, revision=revision+1 WHERE api_key=?',
                         (int(time.time()), api_key))


SERVER_ONLY_SETTINGS = frozenset((
    'cloudEnabled', 'cloudApiKey', 'botToken', 'chatId', 'smtpUser', 'smtpPass', 'smtpFrom', 'smtpTo',
    'smtpHost', 'smtpPort',
))


def public_settings(settings):
    return {k: v for k, v in settings.items() if k not in SERVER_ONLY_SETTINGS}


def apply_public_settings(conn, api_key, incoming):
    current = load_settings_dict(conn, api_key)
    private = {k: v for k, v in current.items() if k in SERVER_ONLY_SETTINGS}
    upsert_settings_from_payload(conn, api_key, {**public_settings(incoming), **private})


def deleted_record_ids(conn, api_key):
    return [r['record_id'] for r in conn.execute(
        'SELECT record_id FROM deleted_records WHERE api_key=? ORDER BY record_id', (api_key,)
    )]


def record_aliases(conn, api_key):
    return dict(conn.execute('SELECT alias, canonical FROM record_aliases WHERE api_key=?', (api_key,)))


def remember_deletes(conn, api_key, ids):
    if not ids:
        return
    aliases = record_aliases(conn, api_key)
    ids = set(ids) | {aliases[i] for i in ids if i in aliases}
    ids.update(alias for alias, canonical in aliases.items() if canonical in ids)
    conn.executemany('DELETE FROM record_aliases WHERE api_key=? AND alias=?',
                     ((api_key, rid) for rid in ids))
    conn.executemany('INSERT OR IGNORE INTO deleted_records(api_key, record_id) VALUES(?,?)',
                     ((api_key, rid) for rid in ids))
    conn.executemany('DELETE FROM user_records WHERE api_key=? AND record_id=?',
                     ((api_key, rid) for rid in ids))


def assemble_payload(conn, api_key):
    return {
        'settings': public_settings(load_settings_dict(conn, api_key)),
        'records': load_records_list(conn, api_key),
    }


def sync_snapshot(conn, api_key):
    row = conn.execute('SELECT revision, updated_at FROM users WHERE api_key=?', (api_key,)).fetchone()
    if not row:
        raise KeyError(api_key)
    return {
        'ok': True,
        'revision': int(row['revision'] or 0),
        'recordMergeVersion': 3,
        'payload': {**assemble_payload(conn, api_key), 'deletedIds': deleted_record_ids(conn, api_key)},
        'records': len(load_records_list(conn, api_key)),
        'updatedAt': int(row['updated_at'] or 0),
        'apiKeyTail': api_key[-6:],
    }


def validate_snapshot_payload(payload):
    if not isinstance(payload, dict):
        raise InvalidBackup('snapshot must be an object')
    records = payload.get('records')
    settings = payload.get('settings', {})
    deleted = payload.get('deletedIds', [])
    if not isinstance(records, list) or not isinstance(settings, dict) or not isinstance(deleted, list):
        raise InvalidBackup('snapshot fields have invalid types')
    if any(not valid_record(r) for r in records):
        raise InvalidBackup('invalid phone record')
    if any(not valid_record_id(i) for i in deleted):
        raise InvalidBackup('deletedIds contains an invalid id')
    ids = [r['id'] for r in records if 'id' in r]
    if len(set(ids)) != len(ids):
        raise InvalidBackup('duplicate record id')
    return records, settings, deleted


def valid_record_id(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def valid_record(record):
    if not isinstance(record, dict) or ('id' in record and not valid_record_id(record['id'])):
        return False
    # Legacy numbered records may omit id. Numberless cards need a stable identity.
    return nonblank(record.get('number')) or (
        record.get('number') == '' and 'id' in record
        and nonblank(record.get('smdp')) and nonblank(record.get('activationCode'))
    )


def restore_backup_payload(conn, api_key, payload_text):
    try:
        payload = json.loads(payload_text)
    except Exception as exc:
        raise InvalidBackup('backup JSON is invalid') from exc
    records, settings, _ = validate_snapshot_payload(payload)
    restored = {r['id'] for r in records if 'id' in r}
    existing = {r['id'] for r in load_records_list(conn, api_key)}
    replace_identities(conn, api_key, existing - restored, restored)
    replace_records(conn, api_key, records)
    apply_public_settings(conn, api_key, settings)
    return len(records)


def replace_identities(conn, api_key, deleted, restored):
    # Only a confirmed replacement may bring an explicitly supplied ID back to life.
    remember_deletes(conn, api_key, deleted - restored)
    conn.executemany('DELETE FROM record_aliases WHERE api_key=? AND alias=?',
                     ((api_key, rid) for rid in restored))
    conn.executemany('DELETE FROM deleted_records WHERE api_key=? AND record_id=?',
                     ((api_key, rid) for rid in restored))


def apply_sync(conn, api_key, payload, mode='merge'):
    base_revision = payload.get('baseRevision') if isinstance(payload, dict) else None
    if not isinstance(base_revision, int) or isinstance(base_revision, bool) or base_revision < 0:
        raise InvalidBackup('baseRevision is required')
    records_in, settings_in, deleted_ids = validate_snapshot_payload(payload)
    restores = payload.get('restoreIds', [])
    if (not isinstance(restores, list) or any(not valid_record_id(i) for i in restores)
            or len(set(restores)) != len(restores) or set(restores).intersection(deleted_ids)
            or not set(restores).issubset({r.get('id') for r in records_in})
            or (restores and mode != 'merge')):
        raise InvalidBackup('invalid restoreIds')
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        return commit_snapshot(conn, api_key, base_revision, records_in, settings_in, deleted_ids, mode, set(restores))


def commit_snapshot(conn, api_key, base_revision, records_in, settings_in, deleted_ids, mode, restores=frozenset()):
    row = conn.execute('SELECT revision FROM users WHERE api_key=?', (api_key,)).fetchone()
    if not row:
        raise KeyError(api_key)
    current_revision = int(row['revision'] or 0)
    if base_revision != current_revision:
        raise SyncConflict('revision conflict')
    current_payload = assemble_payload(conn, api_key)
    current_records = current_payload.get('records') or []
    current_settings = current_payload.get('settings') or {}
    if current_records or current_settings:
        conn.execute('INSERT INTO sync_backups(api_key, payload, reason, records_count, created_at) VALUES(?,?,?,?,?)',
                     (api_key, json.dumps(current_payload, ensure_ascii=False), mode, len(current_records), int(time.time())))
        purge_old_backups(conn, api_key)
    deleted = set(deleted_ids)
    if mode == 'replace':
        restored = {r['id'] for r in records_in if 'id' in r}
        deleted.update(r['id'] for r in current_records)
        replace_identities(conn, api_key, deleted, restored)
        replace_records(conn, api_key, records_in)
    else:
        if restores and not restores.issubset(deleted_record_ids(conn, api_key)):
            raise InvalidBackup('restoreIds must refer to deleted cards')
        replace_identities(conn, api_key, deleted, restores)
        tombstones = set(deleted_record_ids(conn, api_key))
        records_in = [r for r in records_in if r.get('id') not in tombstones]
        replace_records(conn, api_key, merge_records(conn, api_key, records_in, restores))
    apply_public_settings(conn, api_key, settings_in)
    new_revision = current_revision + 1
    now = int(time.time())
    conn.execute('UPDATE users SET updated_at=?, revision=? WHERE api_key=?', (now, new_revision, api_key))
    return {'revision': new_revision, 'restoredIds': sorted(restores), 'records': len(load_records_list(conn, api_key)), 'apiKeyTail': api_key[-6:]}


def fetch_key_counts(conn, api_key):
    settings = load_settings_dict(conn, api_key)
    records = load_records_list(conn, api_key)
    return settings, records


def purge_old_backups(conn, api_key, keep=200):
    rows = conn.execute('SELECT id FROM sync_backups WHERE api_key=? ORDER BY created_at DESC, id DESC', (api_key,)).fetchall()
    if len(rows) <= keep:
        return
    ids = [r['id'] for r in rows[keep:]]
    conn.execute('DELETE FROM sync_backups WHERE api_key=? AND id IN (%s)' % ','.join(['?'] * len(ids)), [api_key] + ids)


def insert_backup_from_current(conn, api_key, reason, prev_record_count=None, prev_settings_signature=None):
    settings, records = fetch_key_counts(conn, api_key)
    new_record_count = len(records)
    new_settings_signature = json.dumps(settings, sort_keys=True, ensure_ascii=False)
    if reason == 'merge' and prev_record_count is not None and prev_settings_signature is not None:
        if new_record_count == prev_record_count and new_settings_signature == prev_settings_signature:
            return
    payload = {'settings': public_settings(settings), 'records': records}
    conn.execute('INSERT INTO sync_backups(api_key, payload, reason, records_count, created_at) VALUES(?,?,?,?,?)',
                 (api_key, json.dumps(payload, ensure_ascii=False), reason, new_record_count, int(time.time())))
    purge_old_backups(conn, api_key)


EXPIRY_FIELDS = ('expireDate', 'startDate', 'longTerm', 'cycleDays')


def edit_version(record, field):
    value = record.get(field)
    return value if type(value) is int and 0 < value <= 253402300799999 else 0


def merge_records(conn, api_key, incoming_records, restores=frozenset()):
    cur_rows = conn.execute('SELECT record_id, country_code, number, data_json FROM user_records WHERE api_key=?', (api_key,)).fetchall()
    merged = {}
    aliases = record_aliases(conn, api_key)
    num_index = {}
    def rec_fresh(rec):
        vals = [rec.get('activatedAt'), rec.get('createdAt'), rec.get('expireDate')]
        return max((v for v in vals if isinstance(v, str)), default='')

    def number_key(rec):
        nd = ''.join(ch for ch in str(rec.get('number', '')) if ch.isdigit())
        cc = ''.join(ch for ch in str(rec.get('countryCode', '')) if ch.isdigit())
        return (cc, nd) if nd else None

    for row in cur_rows:
        try:
            rec = json.loads(row['data_json']) if row['data_json'] else {}
        except Exception:
            rec = {}
        if not rec.get('id'):
            rec['id'] = row['record_id']
        merged[row['record_id']] = rec
        key = number_key(rec)
        if key:
            num_index.setdefault(key, []).append(row['record_id'])

    # Reserve all known identities before considering a number-only match. Never
    # coalesce two rows of the same input or choose among ambiguous candidates.
    incoming = []
    reserved = set()
    counts = {}
    for row in incoming_records or []:
        source_id = row.get('id') or str(uuid.uuid4())
        rid = aliases.get(source_id, source_id)
        if rid in reserved:
            raise InvalidBackup('multiple records refer to the same card')
        reserved.add(rid)
        key = number_key(row)
        counts[key] = counts.get(key, 0) + 1
        incoming.append((rid, key, dict(row)))
    for rid, key_num, rec_in in incoming:
        existing_key = rid if rid in merged else None
        candidates = num_index.get(key_num, ())
        if (existing_key is None and rid not in restores and counts[key_num] == 1
                and len(candidates) == 1 and candidates[0] not in reserved):
            existing_key = candidates[0]
        if existing_key is not None:
            existing = merged[existing_key]
            if rid != existing_key:
                conn.execute('INSERT OR REPLACE INTO record_aliases(api_key,alias,canonical) VALUES(?,?,?)',
                             (api_key, rid, existing_key))
            old_edit = edit_version(existing, 'modifiedAt')
            new_edit = edit_version(rec_in, 'modifiedAt')
            newer = new_edit > old_edit if old_edit or new_edit else rec_fresh(rec_in) > rec_fresh(existing)
            chosen = dict(rec_in if newer else existing)
            order = rec_in if edit_version(rec_in, 'orderEditedAt') > edit_version(existing, 'orderEditedAt') else existing
            for field in ('sortOrder', 'orderEditedAt'):
                if field in order:
                    chosen[field] = order[field]
                else:
                    chosen.pop(field, None)
            version_a = edit_version(existing, 'expiryEditedAt')
            version_b = edit_version(rec_in, 'expiryEditedAt')
            if version_a or version_b:
                # The current snapshot wins a timestamp tie; legacy records lack a version.
                expiry = rec_in if version_b > version_a else existing
                for field in EXPIRY_FIELDS:
                    if field in expiry:
                        chosen[field] = expiry[field]
                    else:
                        chosen.pop(field, None)
                chosen['expiryEditedAt'] = max(version_a, version_b)
            rid = existing_key
        else:
            chosen = rec_in
        chosen['id'] = rid
        merged[rid] = chosen
    return list(merged.values())


def mask_number(n):
    ds = ''.join(ch for ch in str(n) if ch.isdigit())
    if len(ds) <= 4:
        return ds or str(n)
    return ds[:3] + '****' + ds[-4:]


def days_left(exp, today=None):
    try:
        d = date.fromisoformat(str(exp)[:10])
        return (d - (today or date.today())).days
    except Exception:
        return None


def should_send_reminder(expire_date, remind_days, hour, minute, now=None):
    """Return whether the per-user reminder window has opened."""
    try:
        expiry = date.fromisoformat(str(expire_date)[:10])
        current = now or datetime.now()
        if current.date() > expiry:
            return False
        days = max(0, min(int(remind_days or 0), 3650))
        reminder_time = clock_time(
            max(0, min(int(hour or 0), 23)),
            max(0, min(int(minute or 0), 59)),
        )
        return (expiry - current.date()).days <= days and current.time() >= reminder_time
    except (TypeError, ValueError, OverflowError):
        return False


def send_tg(token, chat_id, text):
    if not token or not chat_id:
        return False, 'Telegram 未配置'
    try:
        url = 'https://api.telegram.org/bot%s/sendMessage' % token
        data = urllib.parse.urlencode({'chat_id': chat_id, 'text': text}).encode()
        with urllib.request.urlopen(url, data=data, timeout=15) as r:
            body = r.read().decode('utf-8', 'ignore')
        return True, body[:160]
    except urllib.error.HTTPError as e:
        err_body = ''
        try:
            err_body = e.read().decode('utf-8', 'ignore')[:200]
        except Exception:
            pass
        return False, 'Telegram HTTP %d: %s' % (e.code, err_body or e.reason)
    except Exception as e:
        return False, 'Telegram 发送失败: %s: %s' % (type(e).__name__, str(e))


def send_mail(cfg, subject, body):
    host = cfg.get('smtpHost', '')
    port = int(cfg.get('smtpPort') or 465)
    user = cfg.get('smtpUser', '')
    pwd = cfg.get('smtpPass', '')
    to = cfg.get('smtpTo', '')
    sender = cfg.get('smtpFrom') or user
    if not (host and user and pwd and to):
        return False, 'SMTP 未配置完整'
    msg = MIMEText(body, 'plain', 'utf-8')
    msg['Subject'] = Header(subject, 'utf-8')
    msg['From'] = formataddr(('simJ', sender))
    msg['To'] = to
    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=25) as s:
            s.login(user, pwd)
            s.sendmail(sender, [to], msg.as_string())
        return True, 'OK'
    except Exception as e:
        return False, '邮件发送失败: %s: %s' % (type(e).__name__, str(e))


def reminder_text(r, left):
    op = r.get('operator') or r.get('countryName') or 'SIM'
    num = mask_number(r.get('number', ''))
    exp = r.get('expireDate', '')
    return "⏰ simJ 到期提醒\n%s %s %s %s\n到期日期：%s\n剩余天数：%s 天" % (r.get('flag', ''), op, r.get('countryCode', ''), num, exp, left)


def already_sent(conn, api, rid, channel, day, expire_date):
    return conn.execute(
        'select 1 from sent_log where api_key=? and record_id=? and channel=? and day=? '
        'and status=? and (expire_date=? or expire_date=?)',
        (api, rid, channel, day, 'success', expire_date, ''),
    ).fetchone() is not None


def write_sent_log(conn, api, rid, channel, day, expire_date, ok, message):
    status = 'success' if ok else 'failed'
    conn.execute('insert or replace into sent_log(api_key,record_id,channel,day,expire_date,sent_at,status,message) values(?,?,?,?,?,?,?,?)',
                 (api, rid, channel, day, expire_date, int(time.time()), status, str(message or '')[:500]))


def deliver_once(conn, api, rid, channel, day, expiry, send):
    # Claim under the SQLite write lock, then release it before network I/O.
    token = uuid.uuid4().hex
    key = (api, rid, channel, day)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        if already_sent(conn, *key, expiry):
            return 'duplicate'
        now = int(time.time())
        conn.execute('DELETE FROM reminder_claims WHERE claimed_at < ?', (now - 600,))
        if not conn.execute('INSERT OR IGNORE INTO reminder_claims VALUES(?,?,?,?,?,?)',
                            (*key, token, now)).rowcount:
            return 'duplicate'
    try:
        ok, msg = send()
    except Exception as exc:
        ok, msg = False, type(exc).__name__
    with conn:
        owned = conn.execute('DELETE FROM reminder_claims WHERE api_key=? AND record_id=? '
                             'AND channel=? AND day=? AND token=?', (*key, token)).rowcount
        if owned:
            write_sent_log(conn, *key, expiry, ok, msg)
    return channel if ok else 'failed'


def notification_status(settings):
    """Report credential completeness separately from user-controlled switches."""
    try:
        port_ok = 1 <= int(settings.get('smtpPort', 465)) <= 65535
    except (TypeError, ValueError, OverflowError):
        port_ok = False
    return {
        'telegramReady': all(nonblank(settings.get(k)) for k in ('botToken', 'chatId')),
        'emailReady': port_ok and all(nonblank(settings.get(k)) for k in (
            'smtpHost', 'smtpUser', 'smtpPass', 'smtpTo')),
        'telegramEnabled': bool(settings.get('cloudTelegramEnabled', True) and settings.get('tgEnabled')),
        'emailEnabled': bool(settings.get('cloudEmailEnabled', True) and settings.get('smtpEnabled')),
    }


def check_once(only_key=None, force=False, source='manual'):
    conn = db()
    ensure_runtime_migrations(conn)
    now = datetime.now()
    today = now.date().isoformat()
    if only_key:
        rows = conn.execute('SELECT api_key FROM users WHERE api_key=? AND enabled=1', (clean_key(only_key),)).fetchall()
    else:
        rows = conn.execute('SELECT api_key FROM users WHERE enabled=1').fetchall()
    stats = {'users': len(rows), 'records': 0, 'due': 0, 'tg': 0, 'mail': 0, 'duplicate': 0, 'disabled': 0, 'configMissing': 0, 'failed': 0}
    for row in rows:
        api = row['api_key']
        settings = load_settings_dict(conn, api)
        records = load_records_list(conn, api)
        stats['records'] += len(records)
        channels = notification_status(settings)
        if only_key:
            stats.update(channels)
        if not bool(settings.get('cloudEnabled', False)):
            stats['disabled'] += 1
            continue
        remind = reminder_days(settings)
        remind_hour = settings.get('remindHour', DEFAULT_CHECK_HOUR)
        remind_minute = settings.get('remindMinute', DEFAULT_CHECK_MINUTE)
        for r in records:
            if not nonblank(r.get('number')):
                continue
            rid = str(r.get('id') or r.get('number') or '')
            expire_date = str(r.get('expireDate', '') or '')[:10]
            left = days_left(expire_date, now.date())
            if left is None or left < 0 or left > remind or (
                not force and not should_send_reminder(
                    expire_date, remind, remind_hour, remind_minute, now
                )
            ):
                continue
            stats['due'] += 1
            text = reminder_text(r, left)
            subject = 'simJ 到期提醒：' + mask_number(r.get('number', ''))
            if channels['telegramEnabled'] and channels['telegramReady']:
                outcome = deliver_once(conn, api, rid, 'tg', today, expire_date,
                                       lambda: send_tg(settings.get('botToken'), settings.get('chatId'), text))
                stats[outcome] += 1
            elif channels['telegramEnabled']:
                stats['configMissing'] += 1
            if channels['emailEnabled'] and channels['emailReady']:
                outcome = deliver_once(conn, api, rid, 'mail', today, expire_date,
                                       lambda: send_mail(settings, subject, text))
                stats[outcome] += 1
            elif channels['emailEnabled']:
                stats['configMissing'] += 1
    conn.execute('insert into reminder_runs(scope,api_key,checked_at,stats_json) values(?,?,?,?)',
                 ('key' if only_key else 'all', clean_key(only_key) if only_key else '', int(time.time()), json.dumps(stats, ensure_ascii=False)))
    conn.execute('delete from reminder_runs where id not in (select id from reminder_runs order by checked_at desc, id desc limit 500)')
    commit_and_checkpoint(conn)
    conn.close()
    return stats


def reminder_status(api_key):
    conn = db()
    ensure_runtime_migrations(conn)
    settings = load_settings_dict(conn, api_key)
    records = load_records_list(conn, api_key)
    remind = reminder_days(settings)
    due = 0
    for r in records:
        if not nonblank(r.get('number')):
            continue
        left = days_left(str(r.get('expireDate',''))[:10])
        if left is not None and 0 <= left <= remind:
            due += 1
    run = conn.execute('select checked_at, stats_json from reminder_runs where (api_key=? or scope=?) order by checked_at desc, id desc limit 1', (api_key, 'all')).fetchone()
    sent_rows = conn.execute('select record_id, channel, day, expire_date, sent_at, status from sent_log where api_key=? order by sent_at desc limit 10', (api_key,)).fetchall()
    conn.close()
    now = int(time.time())
    next_scan = _next_check_at if _next_check_at > now else now + 1800
    last_stats = {}
    if run:
        try: last_stats = json.loads(run['stats_json'] or '{}')
        except Exception: last_stats = {}
    return {
        **notification_status(settings), 'cloudEnabled': bool(settings.get('cloudEnabled', False)),
        'records': len(records), 'dueNow': due, 'remindDays': remind,
        'lastCheckAt': int(run['checked_at']) if run else 0, 'nextCheckAt': int(next_scan),
        'lastStats': last_stats, 'lastSent': [dict(r) for r in sent_rows],
    }


def loop():
    global _next_check_at
    while True:
        try:
            now = time.time()
            if now >= _next_check_at:
                print('periodic-check', check_once(None, source='periodic'), flush=True)
                _next_check_at = time.time() + 1800
        except Exception as e:
            print('periodic check error', e, flush=True)
            _next_check_at = time.time() + 1800
        time.sleep(30)


class H(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        n = int(self.headers.get('Content-Length', '0') or 0)
        body = self.rfile.read(n).decode('utf-8', 'ignore')
        try:
            return json.loads(body or '{}')
        except Exception:
            return None

    def _auth_key(self):
        k = clean_key(self.headers.get('X-API-Key', ''))
        return k if user_enabled(k) else ''

    def do_GET(self):
        if self.path.startswith('/api/status'):
            conn = db()
            api_key = self._auth_key()
            channels = notification_status(load_settings_dict(conn, api_key) if api_key else {})
            schema_ver = None
            try:
                schema_ver = conn.execute("select value from schema_meta where key='version'").fetchone()['value']
            except Exception:
                schema_ver = None
            conn.close()
            return self._json(200, {'ok': True, **channels, 'service': 'simjiang-reminder', 'version': 'v3-structured', 'schemaVersion': schema_ver, 'time': int(time.time()), 'features': {'structured': True, 'wal_checkpoint': True, 'merge': True, 'backup': True, 'backup_restore': True}})
        if self.path.startswith('/api/sync') or self.path.startswith('/api/pull'):
            api_key = self._auth_key()
            if not api_key:
                return self._json(401, {'ok': False, 'error': 'bad api key'})
            conn = db()
            conn.execute('BEGIN')
            row = conn.execute('SELECT updated_at FROM users WHERE api_key=?', (api_key,)).fetchone()
            if not row:
                conn.close()
                return self._json(401, {'ok': False, 'error': 'bad api key'})
            payload = sync_snapshot(conn, api_key)
            conn.close()
            return self._json(200, payload)
        if self.path.startswith('/api/meta'):
            api_key = self._auth_key()
            if not api_key:
                return self._json(401, {'ok': False, 'error': 'bad api key'})
            conn = db()
            row = conn.execute('SELECT updated_at FROM users WHERE api_key=?', (api_key,)).fetchone()
            if not row:
                conn.close()
                return self._json(401, {'ok': False, 'error': 'bad api key'})
            count_records = conn.execute('SELECT count(*) c FROM user_records WHERE api_key=?', (api_key,)).fetchone()['c']
            settings = load_settings_dict(conn, api_key)
            conn.close()
            return self._json(200, {'ok': True, 'records': count_records, 'hasSettings': bool(settings), **notification_status(settings), 'updatedAt': row['updated_at'], 'apiKeyTail': api_key[-6:]})
        if self.path.startswith('/api/reminder-status'):
            api_key = self._auth_key()
            if not api_key:
                return self._json(401, {'ok': False, 'error': 'bad api key'})
            st = reminder_status(api_key)
            st['ok'] = True
            return self._json(200, st)
        if self.path.startswith('/api/key-info'):
            api_key = self._auth_key()
            if not api_key:
                return self._json(401, {'ok': False, 'error': 'bad api key'})
            conn = db()
            row = conn.execute('SELECT created_at, updated_at FROM users WHERE api_key=?', (api_key,)).fetchone()
            if not row:
                conn.close()
                return self._json(401, {'ok': False, 'error': 'bad api key'})
            count_records = conn.execute('SELECT count(*) c FROM user_records WHERE api_key=?', (api_key,)).fetchone()['c']
            settings = load_settings_dict(conn, api_key)
            conn.close()
            return self._json(200, {'ok': True, 'apiKeyTail': api_key[-6:], 'records': count_records, 'hasSettings': bool(settings), **notification_status(settings), 'createdAt': row['created_at'], 'updatedAt': row['updated_at']})
        if self.path.startswith('/api/backups'):
            api_key = self._auth_key()
            if not api_key:
                return self._json(401, {'ok': False, 'error': 'bad api key'})
            path_only = urllib.parse.urlparse(self.path).path
            parts = [p for p in path_only.split('/') if p]
            if len(parts) == 3 and parts[2].isdigit():
                bid = int(parts[2])
                conn = db()
                row = conn.execute('SELECT id, reason, records_count, created_at, payload FROM sync_backups WHERE id=? AND api_key=?', (bid, api_key)).fetchone()
                conn.close()
                if not row:
                    return self._json(404, {'ok': False, 'error': 'backup not found'})
                payload_text = row['payload'] or '{}'
                summary = {'settingsKeys': [], 'recordSamples': []}
                try:
                    recs, settings, _ = validate_snapshot_payload(json.loads(payload_text))
                    summary['settingsKeys'] = sorted(public_settings(settings))
                    summary['recordSamples'] = [
                        {'id': r.get('id'), 'countryCode': r.get('countryCode'), 'number': str(r.get('number', ''))[-4:], 'operator': r.get('operator'), 'expireDate': r.get('expireDate')} for r in recs[:5]
                    ]
                except Exception:
                    pass
                return self._json(200, {'ok': True, 'backup': {'id': row['id'], 'reason': row['reason'], 'records_count': row['records_count'], 'created_at': row['created_at']}, 'summary': summary, 'apiKeyTail': api_key[-6:]})
            conn = db()
            total = conn.execute('SELECT count(*) c FROM sync_backups WHERE api_key=?', (api_key,)).fetchone()['c']
            qs = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(qs)
            raw_limit = (params.get('limit', ['200'])[0] or '200').strip()
            limit = 200
            try:
                limit = max(1, min(1000, int(raw_limit)))
            except Exception:
                limit = 200
            rows = conn.execute('SELECT id, reason, records_count, created_at FROM sync_backups WHERE api_key=? ORDER BY created_at DESC, id DESC LIMIT ?', (api_key, limit)).fetchall()
            conn.close()
            return self._json(200, {'ok': True, 'apiKeyTail': api_key[-6:], 'total': total, 'returned': len(rows), 'limit': limit, 'backups': [dict(r) for r in rows]})
        return self._json(404, {'ok': False, 'error': 'not found'})

    def do_POST(self):
        if self.path.startswith('/api/register'):
            payload = self._read_json() or {}
            k = new_key()
            nickname = str(payload.get('nickname') or '').strip()[:50]
            ensure_user(k, nickname)
            return self._json(200, {'ok': True, 'apiKey': k, 'message': '已生成独立 API Key'})
        api_key = self._auth_key()
        if not api_key:
            return self._json(401, {'ok': False, 'error': 'bad api key'})
        payload = self._read_json()
        if payload is None:
            return self._json(400, {'ok': False, 'error': 'bad json'})
        if urllib.parse.urlparse(self.path).path == '/api/reminder-enabled':
            if not isinstance(payload, dict) or not isinstance(payload.get('enabled'), bool):
                return self._json(400, {'ok': False, 'error': 'enabled must be a boolean'})
            conn = db()
            try:
                set_cloud_enabled(conn, api_key, payload['enabled'])
            finally:
                conn.close()
            return self._json(200, {'ok': True, 'cloudEnabled': payload['enabled']})
        if self.path.startswith('/api/sync'):
            qs = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(qs)
            mode = (params.get('mode', ['merge'])[0] or 'merge').lower()
            if mode not in ('merge', 'replace'):
                mode = 'merge'
            conn = db()
            try:
                result = apply_sync(conn, api_key, payload, mode)
            except SyncConflict:
                conn.rollback()
                conn.close()
                return self._json(409, {'ok': False, 'error': 'revision conflict', 'message': '云端数据已被其他设备修改，请重新读取后再同步'})
            except InvalidBackup as exc:
                conn.rollback()
                conn.close()
                return self._json(400, {'ok': False, 'error': 'invalid snapshot', 'message': str(exc)})
            except Exception:
                conn.rollback()
                conn.close()
                raise
            conn.close()
            return self._json(200, {'ok': True, **result, 'message': ('覆盖' if mode == 'replace' else '合并') + '同步成功'})
        if self.path.startswith('/api/backups/clear'):
            keep = 50
            raw_keep = payload.get('keep') if payload else None
            if raw_keep not in (None, ''):
                try:
                    keep = max(0, min(5000, int(raw_keep)))
                except Exception:
                    keep = 50
            conn = db()
            total_before = conn.execute('SELECT count(*) c FROM sync_backups WHERE api_key=?', (api_key,)).fetchone()['c']
            keep_ids = [r['id'] for r in conn.execute('SELECT id FROM sync_backups WHERE api_key=? ORDER BY created_at DESC, id DESC LIMIT ?', (api_key, keep)).fetchall()]
            if keep_ids:
                conn.execute('DELETE FROM sync_backups WHERE api_key=? AND id NOT IN (%s)' % ','.join(['?'] * len(keep_ids)), [api_key] + keep_ids)
            else:
                conn.execute('DELETE FROM sync_backups WHERE api_key=?', (api_key,))
            total_after = conn.execute('SELECT count(*) c FROM sync_backups WHERE api_key=?', (api_key,)).fetchone()['c']
            commit_and_checkpoint(conn)
            conn.close()
            return self._json(200, {'ok': True, 'message': '已清理旧备份', 'before': total_before, 'after': total_after, 'keep': keep, 'apiKeyTail': api_key[-6:]})
        if self.path.startswith('/api/restore-backup'):
            backup_id = payload.get('backupId')
            if not isinstance(backup_id, int) or isinstance(backup_id, bool) or backup_id <= 0:
                return self._json(400, {'ok': False, 'error': 'missing backupId', 'message': '缺少备份 ID'})
            conn = db()
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT id, api_key, payload FROM sync_backups WHERE id=? AND api_key=?', (int(backup_id), api_key)).fetchone()
            if not row:
                conn.close()
                return self._json(404, {'ok': False, 'error': 'backup not found', 'message': '未找到可恢复的备份'})
            try:
                validate_snapshot_payload(json.loads(row['payload'] or ''))
            except (ValueError, TypeError, InvalidBackup) as exc:
                conn.rollback()
                conn.close()
                return self._json(400, {'ok': False, 'error': 'invalid backup', 'message': str(exc)})
            insert_backup_from_current(conn, api_key, 'pre-restore')
            try:
                count = restore_backup_payload(conn, api_key, row['payload'] or '')
            except InvalidBackup as exc:
                conn.rollback()
                conn.close()
                return self._json(400, {'ok': False, 'error': 'invalid backup', 'message': str(exc)})
            conn.execute('UPDATE users SET updated_at=?, revision=revision+1 WHERE api_key=?', (int(time.time()), api_key))
            commit_and_checkpoint(conn)
            conn.close()
            return self._json(200, {'ok': True, 'records': count, 'message': '已恢复指定备份', 'apiKeyTail': api_key[-6:], 'backupId': int(backup_id)})
        if self.path.startswith('/api/test-telegram'):
            s = payload.get('settings') or payload
            ok, msg = send_tg(s.get('botToken'), s.get('chatId'), '✅ simJ 云端 Telegram 测试成功\nKey: ****' + api_key[-6:])
            return self._json(200, {'ok': ok, 'message': msg})
        if self.path.startswith('/api/test-email'):
            s = payload.get('settings') or payload
            ok, msg = send_mail(s, 'simJ 云端邮件测试', '✅ simJ 云端邮件测试成功。\nKey: ****' + api_key[-6:])
            return self._json(200, {'ok': ok, 'message': msg})
        if self.path.startswith('/api/check-now'):
            stats = check_once(api_key, force=True, source='manual')
            message = (
                '已检查：{records} 条记录，{due} 个号码进入提醒区间，邮件发送 {mail} 条，'
                'TG 发送 {tg} 条，跳过重复 {duplicate} 条，渠道未配置 {configMissing} 条，'
                '发送失败 {failed} 条'
            ).format(**stats)
            if stats['disabled']:
                message += '（云端提醒已关闭）'
            elif not (stats.get('telegramEnabled') or stats.get('emailEnabled')):
                message += '（通知渠道均已关闭）'
            else:
                if stats['telegramEnabled'] and not stats['telegramReady']:
                    message += '（服务端 Telegram 未配置）'
                if stats['emailEnabled'] and not stats['emailReady']:
                    message += '（服务端邮件未配置）'
            return self._json(200, {'ok': True, 'message': message, 'stats': stats,
                                    'telegramReady': stats.get('telegramReady', False),
                                    'emailReady': stats.get('emailReady', False)})
        return self._json(404, {'ok': False, 'error': 'not found'})

    def log_message(self, fmt, *args):
        print('%s - %s' % (self.address_string(), fmt % args), flush=True)


if __name__ == '__main__':
    BASE.mkdir(parents=True, exist_ok=True)
    _init_conn = db()
    ensure_tables(_init_conn)
    migrate_legacy(_init_conn)
    ensure_runtime_migrations(_init_conn)
    _init_conn.close()
    threading.Thread(target=loop, daemon=True).start()
    print(f'simJ reminder v3 structured listening on {HOST}:{PORT}', flush=True)
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
