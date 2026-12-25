create table if not exists users(
        api_key text primary key,
        nickname text not null default '',
        enabled integer not null default 1,
        created_at integer not null,
        updated_at integer not null,
        revision integer not null default 0
    );
create table if not exists user_settings(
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
    );
create table if not exists user_records(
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
    );
create table if not exists deleted_records(
        api_key text not null,
        record_id text not null,
        primary key(api_key, record_id)
    );
create table if not exists record_aliases(
        api_key text not null, alias text not null, canonical text not null,
        primary key(api_key, alias)
    );
create table if not exists reminder_claims(
        api_key text not null, record_id text not null, channel text not null, day text not null,
        token text not null, claimed_at integer not null,
        primary key(api_key, record_id, channel, day)
    );
create table if not exists sent_log(
        api_key text not null,
        record_id text not null,
        channel text not null,
        day text not null,
        expire_date text not null default '',
        sent_at integer not null default 0,
        status text not null default 'success',
        message text not null default '',
        primary key(api_key, record_id, channel, day)
    );
create table if not exists sync_backups(
        id integer primary key autoincrement,
        api_key text not null,
        payload text not null,
        reason text not null default '',
        records_count integer not null default 0,
        created_at integer not null
    );
create table if not exists schema_meta(
        key text primary key,
        value text not null
    );
create table if not exists reminder_runs(
        id integer primary key autoincrement,
        scope text not null default 'all',
        api_key text not null default '',
        checked_at integer not null,
        stats_json text not null default '{}'
    );
insert or ignore into schema_meta(key,value) values('version','3');
CREATE INDEX IF NOT EXISTS simj_backup_order ON sync_backups(api_key, created_at DESC, id DESC);
