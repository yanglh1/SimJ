package main

import (
	"context"
	"database/sql"
	"fmt"
	"github.com/google/uuid"
	"log"
	"maps"
	"strings"
	"time"
)

type sender func(channel string, cfg object, subject, body string) (bool, string)

func channels(c object) object {
	port := integer(c["smtpPort"], 465)
	return object{"telegramReady": nonempty(c["botToken"]) && nonempty(c["chatId"]), "telegramEnabled": flag(c, "tgEnabled", false) && flag(c, "cloudTelegramEnabled", true), "emailEnabled": flag(c, "smtpEnabled", false) && flag(c, "cloudEmailEnabled", true), "emailReady": port > 0 && port <= 65535 && nonempty(c["smtpHost"]) && nonempty(c["smtpUser"]) && nonempty(c["smtpPass"]) && nonempty(c["smtpTo"])}
}

func datePart(v any) string { s := str(v); return s[:min(10, len(s))] }

func due(r, c object, t time.Time, force bool) (int64, bool) {
	if !nonempty(r["number"]) {
		return 0, false
	}
	expiry, e := time.Parse(time.DateOnly, datePart(r["expireDate"]))
	if e != nil {
		return 0, false
	}
	y, m, d := t.Date()
	left := int64(expiry.Sub(time.Date(y, m, d, 0, 0, 0, 0, time.UTC)) / (24 * time.Hour))
	if left < 0 || left > days(c) {
		return left, false
	}
	h := min(23, max(0, integer(c["remindHour"], 9)))
	minute := min(59, max(0, integer(c["remindMinute"], 0)))
	return left, force || left <= 3650 && int64(t.Hour()*60+t.Minute()) >= h*60+minute
}

func (s *service) status(tx *sql.Tx, key string, cfg object) (object, error) {
	st, e := loadRecords(tx, key)
	if e != nil {
		return nil, e
	}
	t := time.Now()
	dueNow := 0
	for _, r := range st.records {
		if _, yes := due(r, cfg, t, true); yes {
			dueNow++
		}
	}
	var last int64
	var raw string
	stats := object{}
	e = tx.QueryRow("SELECT checked_at,stats_json FROM reminder_runs WHERE api_key=? OR scope='all' ORDER BY checked_at DESC,id DESC LIMIT 1", key).Scan(&last, &raw)
	if e == nil {
		if v, err := decode(strings.NewReader(raw)); err == nil {
			stats = v
		}
	} else if e != sql.ErrNoRows {
		return nil, e
	}
	sent := []object{}
	e = each(tx, "SELECT record_id,channel,day,expire_date,sent_at,status FROM sent_log WHERE api_key=? ORDER BY sent_at DESC LIMIT 10", key, func(row *sql.Rows) error {
		var id, ch, day, expiry, status string
		var at int64
		if err := row.Scan(&id, &ch, &day, &expiry, &at, &status); err != nil {
			return err
		}
		sent = append(sent, object{"record_id": id, "channel": ch, "day": day, "expire_date": expiry, "sent_at": at, "status": status})
		return nil
	})
	if e != nil {
		return nil, e
	}
	next := s.next.Load()
	if next <= t.Unix() {
		next = t.Unix() + 1800
	}
	out := object{"records": len(st.records), "cloudEnabled": flag(cfg, "cloudEnabled", false), "dueNow": dueNow, "remindDays": days(cfg), "lastCheckAt": last, "nextCheckAt": next, "lastStats": stats, "lastSent": sent}
	maps.Copy(out, channels(cfg))
	return out, nil
}

// Claim while holding the SQLite write lock, then do network I/O outside the transaction.
func (s *service) deliver(key, id, ch, day, expiry string, send func() (bool, string)) (string, error) {
	tx, e := s.db.Begin()
	if e != nil {
		return "", e
	}
	defer tx.Rollback()
	token := uuid.NewString()
	if _, e = tx.Exec("DELETE FROM reminder_claims WHERE claimed_at<?", now()-600); e != nil {
		return "", e
	}
	result, e := tx.Exec(`INSERT OR IGNORE INTO reminder_claims(api_key,record_id,channel,day,token,claimed_at) SELECT ?,?,?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM sent_log WHERE api_key=? AND record_id=? AND channel=? AND day=? AND status='success' AND expire_date IN (?,''))`, key, id, ch, day, token, now(), key, id, ch, day, expiry)
	if e != nil {
		return "", e
	}
	n, e := result.RowsAffected()
	if e != nil {
		return "", e
	}
	if n == 0 {
		return "duplicate", nil
	}
	if e = tx.Commit(); e != nil {
		return "", e
	}
	ok, _ := send()
	status, outcome := "failed", "failed"
	if ok {
		status, outcome = "success", ch
	}
	finish, e := s.db.Begin()
	if e != nil {
		return "", e
	}
	defer finish.Rollback()
	result, e = finish.Exec("DELETE FROM reminder_claims WHERE api_key=? AND record_id=? AND channel=? AND day=? AND token=?", key, id, ch, day, token)
	if e != nil {
		return "", e
	}
	n, e = result.RowsAffected()
	if e != nil {
		return "", e
	}
	if n == 1 {
		_, e = finish.Exec("INSERT OR REPLACE INTO sent_log(api_key,record_id,channel,day,expire_date,sent_at,status,message) VALUES(?,?,?,?,?,?,?,?)", key, id, ch, day, expiry, now(), status, status)
		if e != nil {
			return "", e
		}
	}
	return outcome, finish.Commit()
}

func masked(n string) string {
	ds := []rune(digits(n))
	if len(ds) <= 4 {
		return string(ds)
	}
	return string(ds[:min(3, len(ds)-4)]) + "****" + string(ds[len(ds)-4:])
}

func (s *service) scanUser(key string, t time.Time, force bool, counts map[string]int) (object, error) {
	tx, e := s.db.Begin()
	if e != nil {
		return nil, e
	}
	defer tx.Rollback()
	var enabled bool
	if e = tx.QueryRow("SELECT enabled FROM users WHERE api_key=?", key).Scan(&enabled); e != nil || !enabled {
		return nil, unauthorized
	}
	c, e := settings(tx, key)
	if e != nil {
		return nil, e
	}
	st, e := loadRecords(tx, key)
	if e != nil {
		return nil, e
	}
	if e = tx.Commit(); e != nil {
		return nil, e
	}
	flags := channels(c)
	counts["users"]++
	counts["records"] += len(st.records)
	if !flag(c, "cloudEnabled", false) {
		counts["disabled"]++
		return flags, nil
	}
	for id, r := range st.records {
		left, yes := due(r, c, t, force)
		if !yes {
			continue
		}
		counts["due"]++
		expiry := datePart(r["expireDate"])
		n := masked(str(r["number"]))
		subject := "simJ 到期提醒：" + n
		body := fmt.Sprintf("⏰ simJ 到期提醒\n%s %s %s %s\n到期日期：%s\n剩余天数：%d 天", str(r["flag"]), str(r["operator"]), str(r["countryCode"]), n, expiry, left)
		for _, ch := range []string{"tg", "mail"} {
			label := "telegram"
			if ch == "mail" {
				label = "email"
			}
			if flags[label+"Enabled"] != true {
				continue
			}
			if flags[label+"Ready"] != true {
				counts["configMissing"]++
				continue
			}
			outcome, e := s.deliver(key, id, ch, t.Format(time.DateOnly), expiry, func() (bool, string) { return s.send(ch, c, subject, body) })
			if e != nil {
				return nil, e
			}
			counts[outcome]++
		}
	}
	return flags, nil
}

func (s *service) scan(key string) (object, error) {
	scope := "key"
	keys := []string{key}
	if key == "" {
		scope = "all"
		keys = nil
		rows, e := s.db.Query("SELECT api_key FROM users WHERE enabled=1")
		if e != nil {
			return nil, e
		}
		defer rows.Close()
		for rows.Next() {
			var k string
			if e = rows.Scan(&k); e != nil {
				return nil, e
			}
			keys = append(keys, k)
		}
		if e = rows.Err(); e != nil {
			return nil, e
		}
	}
	counts := map[string]int{"users": 0, "records": 0, "due": 0, "tg": 0, "mail": 0, "failed": 0, "configMissing": 0, "disabled": 0, "duplicate": 0}
	stats := object{}
	t := time.Now()
	for _, k := range keys {
		ch, e := s.scanUser(k, t, key != "", counts)
		if e != nil {
			if key != "" {
				return nil, e
			}
			counts["failed"]++
			continue
		}
		if key != "" {
			maps.Copy(stats, ch)
		}
	}
	for k, v := range counts {
		stats[k] = v
	}
	if _, e := s.db.Exec("INSERT INTO reminder_runs(scope,api_key,checked_at,stats_json) VALUES(?,?,?,?)", scope, key, t.Unix(), encoded(stats)); e != nil {
		return nil, e
	}
	_, e := s.db.Exec("DELETE FROM reminder_runs WHERE id NOT IN (SELECT id FROM reminder_runs ORDER BY checked_at DESC,id DESC LIMIT 500)")
	return stats, e
}

func (s *service) checkNow(key string) (object, error) {
	stats, e := s.scan(key)
	if e != nil {
		return nil, e
	}
	message := fmt.Sprintf("已检查：%d 条记录，%d 个号码进入提醒区间，邮件发送 %d 条，TG 发送 %d 条，跳过重复 %d 条，渠道未配置 %d 条，发送失败 %d 条", stats["records"], stats["due"], stats["mail"], stats["tg"], stats["duplicate"], stats["configMissing"], stats["failed"])
	if stats["disabled"] != 0 {
		message += "（云端提醒已关闭）"
	} else if stats["telegramEnabled"] != true && stats["emailEnabled"] != true {
		message += "（通知渠道均已关闭）"
	} else {
		if stats["telegramEnabled"] == true && stats["telegramReady"] != true {
			message += "（服务端 Telegram 未配置）"
		}
		if stats["emailEnabled"] == true && stats["emailReady"] != true {
			message += "（服务端邮件未配置）"
		}
	}
	return object{"stats": stats, "message": message, "telegramReady": stats["telegramReady"], "emailReady": stats["emailReady"]}, nil
}

func (s *service) loop(ctx context.Context) {
	for {
		if _, e := s.scan(""); e != nil {
			log.Print("reminder scan failed")
		}
		s.next.Store(now() + 1800)
		select {
		case <-ctx.Done():
			return
		case <-time.After(30 * time.Minute):
		}
	}
}
