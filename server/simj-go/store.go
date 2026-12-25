package main

import (
	"database/sql"
	_ "embed"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"time"

	_ "modernc.org/sqlite"
)

//go:embed schema.sql
var schema string

func openDB(dir string) (*sql.DB, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", filepath.Join(dir, "data.db")+"?_pragma=busy_timeout(5000)&_pragma=journal_mode(WAL)&_txlock=immediate")
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	if err = initialize(db); err != nil {
		db.Close()
		return nil, err
	}
	return db, nil
}

func initialize(db *sql.DB) error {
	tx, e := db.Begin()
	if e != nil {
		return e
	}
	defer tx.Rollback()
	if _, e = tx.Exec(schema); e != nil {
		return e
	}
	var version string
	if e = tx.QueryRow("SELECT value FROM schema_meta WHERE key='version'").Scan(&version); e != nil || version != "3" {
		return errors.New("expected SQLite schema v3")
	}
	// Reject partial/legacy schemas before any change is committed.
	for _, q := range []string{"SELECT revision,nickname,enabled,created_at,updated_at FROM users LIMIT 0", "SELECT expire_date,sent_at,status,message FROM sent_log LIMIT 0", "SELECT data_json,remind_days FROM user_settings LIMIT 0", "SELECT records_count,reason,payload FROM sync_backups LIMIT 0"} {
		if _, e = tx.Exec(q); e != nil {
			return e
		}
	}
	return tx.Commit()
}

func decode(r io.Reader) (object, error) {
	var v object
	d := json.NewDecoder(r)
	d.UseNumber()
	if d.Decode(&v) != nil || v == nil || d.Decode(new(any)) != io.EOF {
		return nil, invalid
	}
	return v, nil
}

func encoded(v any) string {
	b, e := json.Marshal(v)
	if e != nil {
		panic(e)
	}
	return string(b)
}

func env(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func now() int64 { return time.Now().Unix() }

var private = []string{"cloudEnabled", "cloudApiKey", "botToken", "chatId", "smtpUser", "smtpPass", "smtpFrom", "smtpTo", "smtpHost", "smtpPort"}

func public(m object) object {
	p := maps.Clone(m)
	for _, k := range private {
		delete(p, k)
	}
	return p
}

func days(m object) int64 { return integer(m["remindDays"], integer(m["remind天"], 7)) }

func settings(tx *sql.Tx, key string) (object, error) {
	var data, bot, chat, host, user, pass, from, to string
	var day, hour, min, port int64
	var tg, mail, ct, cm bool
	err := tx.QueryRow(`SELECT data_json,remind_days,remind_hour,remind_minute,tg_enabled,bot_token,chat_id,cloud_tg_enabled,smtp_enabled,smtp_host,smtp_port,smtp_user,smtp_pass,smtp_from,smtp_to,cloud_email_enabled FROM user_settings WHERE api_key=?`, key).Scan(&data, &day, &hour, &min, &tg, &bot, &chat, &ct, &mail, &host, &port, &user, &pass, &from, &to, &cm)
	if err == sql.ErrNoRows {
		return object{}, nil
	}
	if err != nil {
		return nil, err
	}
	m, e := decode(strings.NewReader(data))
	if e != nil {
		return nil, errors.New("invalid stored settings")
	}
	defaults := object{"remindHour": hour, "remindMinute": min, "tgEnabled": tg, "botToken": bot, "chatId": chat, "cloudTelegramEnabled": ct, "smtpEnabled": mail, "smtpHost": host, "smtpPort": port, "smtpUser": user, "smtpPass": pass, "smtpFrom": from, "smtpTo": to, "cloudEmailEnabled": cm}
	day = integer(m["remindDays"], integer(m["remind天"], day))
	maps.Copy(defaults, m)
	defaults["remindDays"], defaults["remind天"] = day, day
	return defaults, nil
}

func saveSettings(tx *sql.Tx, key string, m object) error {
	day := days(m)
	hour := integer(m["remindHour"], integer(os.Getenv("SIMJ_REMINDER_HOUR"), 9))
	minute := integer(m["remindMinute"], integer(os.Getenv("SIMJ_REMINDER_MINUTE"), 0))
	m["remindDays"], m["remind天"], m["remindHour"], m["remindMinute"] = day, day, hour, minute
	_, e := tx.Exec(`INSERT OR REPLACE INTO user_settings(api_key,remind_days,remind_hour,remind_minute,tg_enabled,bot_token,chat_id,cloud_tg_enabled,smtp_enabled,smtp_host,smtp_port,smtp_user,smtp_pass,smtp_from,smtp_to,cloud_email_enabled,updated_at,data_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`, key, day, hour, minute, flag(m, "tgEnabled", false), str(m["botToken"]), str(m["chatId"]), flag(m, "cloudTelegramEnabled", true), flag(m, "smtpEnabled", false), str(m["smtpHost"]), integer(m["smtpPort"], 465), str(m["smtpUser"]), str(m["smtpPass"]), str(m["smtpFrom"]), str(m["smtpTo"]), flag(m, "cloudEmailEnabled", true), now(), encoded(m))
	return e
}

func each(tx *sql.Tx, q, key string, fn func(*sql.Rows) error) error {
	rows, e := tx.Query(q, key)
	if e != nil {
		return e
	}
	defer rows.Close()
	for rows.Next() {
		if e = fn(rows); e != nil {
			return e
		}
	}
	return rows.Err()
}

func loadRecords(tx *sql.Tx, key string) (*state, error) {
	s := &state{map[string]object{}, map[string]string{}, ids{}}
	e := each(tx, "SELECT record_id,data_json FROM user_records WHERE api_key=?", key, func(row *sql.Rows) error {
		var id, raw string
		if e := row.Scan(&id, &raw); e != nil {
			return e
		}
		m, e := decode(strings.NewReader(raw))
		if e != nil {
			return errors.New("invalid stored record")
		}
		m["id"] = id
		s.records[id] = m
		return nil
	})
	if e != nil {
		return nil, e
	}
	return s, nil
}

func load(tx *sql.Tx, key string) (*state, error) {
	s, e := loadRecords(tx, key)
	if e != nil {
		return nil, e
	}
	e = each(tx, "SELECT alias,canonical FROM record_aliases WHERE api_key=?", key, func(r *sql.Rows) error {
		var a, c string
		if e := r.Scan(&a, &c); e != nil {
			return e
		}
		s.aliases[a] = c
		return nil
	})
	if e != nil {
		return nil, e
	}
	e = each(tx, "SELECT record_id FROM deleted_records WHERE api_key=?", key, func(r *sql.Rows) error {
		var id string
		if e := r.Scan(&id); e != nil {
			return e
		}
		s.deleted[id] = true
		return nil
	})
	return s, e
}

// Keep untouched rows and deletion markers in place even for large, long-lived accounts.
func (s *state) save(tx *sql.Tx, key string, old state) error {
	for id := range old.records {
		if s.records[id] == nil {
			if _, e := tx.Exec("DELETE FROM user_records WHERE api_key=? AND record_id=?", key, id); e != nil {
				return e
			}
		}
	}
	for id := range old.deleted {
		if !s.deleted[id] {
			if _, e := tx.Exec("DELETE FROM deleted_records WHERE api_key=? AND record_id=?", key, id); e != nil {
				return e
			}
		}
	}
	for a, c := range old.aliases {
		if s.aliases[a] != c {
			if _, e := tx.Exec("DELETE FROM record_aliases WHERE api_key=? AND alias=?", key, a); e != nil {
				return e
			}
		}
	}
	stmt, e := tx.Prepare(`INSERT OR REPLACE INTO user_records(api_key,record_id,country_code,number,number_digits,operator,expire_date,updated_at,data_json) VALUES(?,?,?,?,?,?,?,?,?)`)
	if e != nil {
		return e
	}
	defer stmt.Close()
	stamp := now()
	for id, r := range s.records {
		if prev := old.records[id]; prev != nil && reflect.DeepEqual(prev, r) {
			continue
		}
		n := str(r["number"])
		if _, e = stmt.Exec(key, id, str(r["countryCode"]), n, digits(n), str(r["operator"]), str(r["expireDate"]), stamp, encoded(r)); e != nil {
			return e
		}
	}
	for a, c := range s.aliases {
		if old.aliases[a] == c {
			continue
		}
		if _, e = tx.Exec("INSERT INTO record_aliases(api_key,alias,canonical) VALUES(?,?,?)", key, a, c); e != nil {
			return e
		}
	}
	for id := range s.deleted {
		if old.deleted[id] {
			continue
		}
		if _, e = tx.Exec("INSERT INTO deleted_records(api_key,record_id) VALUES(?,?)", key, id); e != nil {
			return e
		}
	}
	return nil
}

func prune(tx *sql.Tx, key string, keep int64) error {
	_, e := tx.Exec(`DELETE FROM sync_backups WHERE api_key=? AND id IN (SELECT id FROM sync_backups WHERE api_key=? ORDER BY created_at DESC,id DESC LIMIT -1 OFFSET ?)`, key, key, keep)
	return e
}

func bump(tx *sql.Tx, key string) error {
	_, e := tx.Exec("UPDATE users SET revision=revision+1,updated_at=? WHERE api_key=?", now(), key)
	return e
}

func writeSnapshot(tx *sql.Tx, key string, current object, in snapshot, mode string) (int, error) {
	s, e := load(tx, key)
	if e != nil {
		return 0, e
	}
	if len(s.records) > 0 || len(public(current)) > 0 || mode == "pre-restore" {
		payload := encoded(object{"settings": public(current), "records": s.ordered()})
		if _, e = tx.Exec("INSERT INTO sync_backups(api_key,payload,reason,records_count,created_at) VALUES(?,?,?,?,?)", key, payload, mode, len(s.records), now()); e != nil {
			return 0, e
		}
		if e = prune(tx, key, 200); e != nil {
			return 0, e
		}
	}
	old := state{maps.Clone(s.records), maps.Clone(s.aliases), maps.Clone(s.deleted)}
	if e = s.apply(in, mode != "merge"); e != nil {
		return 0, e
	}
	if e = s.save(tx, key, old); e != nil {
		return 0, e
	}
	next := public(in.settings)
	copyFields(next, current, private...)
	if e = saveSettings(tx, key, next); e != nil {
		return 0, e
	}
	return len(s.records), bump(tx, key)
}
