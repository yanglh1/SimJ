package main

import (
	"crypto/rand"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
)

type service struct {
	db   *sql.DB
	next atomic.Int64
	send sender
}
type problem struct {
	status          int
	reason, message string
}

func (p *problem) Error() string { return p.reason }

var (
	invalid      = &problem{400, "invalid snapshot", "快照格式错误，请检查版本、记录和恢复列表"}
	conflict     = &problem{409, "revision conflict", "云端数据已被其他设备修改，请重新读取后再同步"}
	unauthorized = &problem{401, "bad api key", ""}
	missing      = &problem{404, "backup not found", "未找到可恢复的备份"}
	unknown      = &problem{404, "not found", ""}
	keyPattern   = regexp.MustCompile(`^[a-zA-Z0-9_-]{24,80}$`)
)

func (s *service) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	var body object
	var e error
	if r.Method == "POST" {
		if r.ContentLength == 0 {
			body = object{}
		} else {
			body, e = decode(http.MaxBytesReader(w, r.Body, 32<<20))
			if e != nil {
				e = &problem{400, "bad json", ""}
			}
		}
	}
	var response object
	if e == nil {
		response, e = s.route(r, body)
	}
	if e != nil {
		var p *problem
		if !errors.As(e, &p) {
			p = &problem{500, "storage error", ""}
		}
		response = object{"ok": false, "error": p.reason}
		if p.message != "" {
			response["message"] = p.message
		}
		w.WriteHeader(p.status)
	} else if _, ok := response["ok"]; !ok {
		response["ok"] = true
	}
	_ = json.NewEncoder(w).Encode(response)
}

func (s *service) route(r *http.Request, body object) (object, error) {
	path := r.URL.Path
	route := r.Method + " " + path
	if route == "POST /api/register" {
		var b [24]byte
		rand.Read(b[:])
		key := base64.RawURLEncoding.EncodeToString(b[:])
		name := []rune(strings.TrimSpace(str(body["nickname"])))
		t := now()
		_, e := s.db.Exec("INSERT INTO users(api_key,nickname,created_at,updated_at) VALUES(?,?,?,?)", key, string(name[:min(50, len(name))]), t, t)
		return object{"apiKey": key, "message": "已生成独立 API Key"}, e
	}
	tx, e := s.db.BeginTx(r.Context(), nil)
	if e != nil {
		return nil, e
	}
	defer tx.Rollback()
	key := strings.Join(strings.Fields(r.Header.Get("X-API-Key")), "")
	var rev, created, updated int64
	if !keyPattern.MatchString(key) {
		key = ""
	}
	e = tx.QueryRow("SELECT revision,created_at,updated_at FROM users WHERE api_key=? AND enabled=1", key).Scan(&rev, &created, &updated)
	if e == sql.ErrNoRows {
		key = ""
	} else if e != nil {
		return nil, e
	}
	if key == "" && route != "GET /api/status" {
		return nil, unauthorized
	}
	cfg := object{}
	if key != "" {
		cfg, e = settings(tx, key)
		if e != nil {
			return nil, e
		}
	}
	flags := channels(cfg)
	if route == "GET /api/status" {
		maps.Copy(flags, object{"service": "simjiang-reminder", "version": "v3-structured", "schemaVersion": "3", "time": now(), "features": object{"structured": true, "wal_checkpoint": true, "merge": true, "backup": true, "backup_restore": true}})
		return flags, nil
	}
	tail := key[len(key)-6:]
	out := object{"apiKeyTail": tail}
	switch route {
	case "GET /api/sync", "GET /api/pull":
		st, e := load(tx, key)
		if e != nil {
			return nil, e
		}
		deleted := slices.Sorted(maps.Keys(st.deleted))
		if deleted == nil {
			deleted = []string{}
		}
		out["revision"] = rev
		out["updatedAt"] = updated
		out["recordMergeVersion"] = 3
		out["records"] = len(st.records)
		out["payload"] = object{"records": st.ordered(), "settings": public(cfg), "deletedIds": deleted}
	case "GET /api/key-info", "GET /api/meta":
		var count int
		if e = tx.QueryRow("SELECT count(*) FROM user_records WHERE api_key=?", key).Scan(&count); e != nil {
			return nil, e
		}
		maps.Copy(out, flags)
		out["records"] = count
		out["hasSettings"] = len(cfg) > 0
		out["updatedAt"] = updated
		if path == "/api/key-info" {
			out["createdAt"] = created
		}
	case "POST /api/reminder-enabled":
		enabled, ok := body["enabled"].(bool)
		if !ok {
			return nil, &problem{400, "enabled must be a boolean", ""}
		}
		if cfg["cloudEnabled"] != enabled {
			cfg["cloudEnabled"] = enabled
			if e = saveSettings(tx, key, cfg); e != nil {
				return nil, e
			}
			if e = bump(tx, key); e != nil {
				return nil, e
			}
		}
		out = object{"cloudEnabled": enabled}
	case "POST /api/sync":
		base, ok := body["baseRevision"].(json.Number)
		if !ok || integer(base, -1) < 0 {
			return nil, invalid
		}
		mode, label := "merge", "合并"
		if strings.EqualFold(r.URL.Query().Get("mode"), "replace") {
			mode, label = "replace", "覆盖"
		}
		in, e := parseSnapshot(body, mode == "merge")
		if e != nil {
			return nil, e
		}
		if rev != integer(base, -1) {
			return nil, conflict
		}
		count, e := writeSnapshot(tx, key, cfg, in, mode)
		if e != nil {
			return nil, e
		}
		out["revision"] = rev + 1
		out["message"] = label + "同步成功"
		out["records"] = count
		out["restoredIds"] = append([]string{}, slices.Sorted(maps.Keys(in.restored))...)
	case "GET /api/backups", "GET /api/backups/":
		limit := min(1000, max(1, integer(r.URL.Query().Get("limit"), 200)))
		var total int
		if e = tx.QueryRow("SELECT count(*) FROM sync_backups WHERE api_key=?", key).Scan(&total); e != nil {
			return nil, e
		}
		rows, e := tx.Query("SELECT id,reason,records_count,created_at FROM sync_backups WHERE api_key=? ORDER BY created_at DESC,id DESC LIMIT ?", key, limit)
		if e != nil {
			return nil, e
		}
		defer rows.Close()
		backups := []object{}
		for rows.Next() {
			var id, n, t int64
			var reason string
			if e = rows.Scan(&id, &reason, &n, &t); e != nil {
				return nil, e
			}
			backups = append(backups, metadata(id, reason, n, t))
		}
		if e = rows.Err(); e != nil {
			return nil, e
		}
		out["limit"], out["total"], out["returned"], out["backups"] = limit, total, len(backups), backups
	case "POST /api/backups/clear":
		keep := min(5000, max(0, integer(body["keep"], 50)))
		var total int64
		if e = tx.QueryRow("SELECT count(*) FROM sync_backups WHERE api_key=?", key).Scan(&total); e != nil {
			return nil, e
		}
		if e = prune(tx, key, keep); e != nil {
			return nil, e
		}
		out["keep"], out["before"], out["after"], out["message"] = keep, total, min(total, keep), "已清理旧备份"
	case "POST /api/restore-backup":
		id, ok := body["backupId"].(json.Number)
		if !ok || integer(id, 0) <= 0 {
			return nil, &problem{400, "missing backupId", "缺少备份 ID"}
		}
		_, in, e := backup(tx, key, integer(id, 0))
		if e != nil {
			return nil, e
		}
		in.deleted = ids{}
		count, e := writeSnapshot(tx, key, cfg, in, "pre-restore")
		if e != nil {
			return nil, e
		}
		out["records"] = count
		out["backupId"] = id
		out["message"] = "已恢复指定备份"
	case "GET /api/reminder-status":
		return s.status(tx, key, cfg)
	case "POST /api/check-now":
		if e = tx.Commit(); e != nil {
			return nil, e
		}
		return s.checkNow(key)
	case "POST /api/test-email", "POST /api/test-telegram":
		if e = tx.Commit(); e != nil {
			return nil, e
		}
		if m, ok := body["settings"].(object); ok {
			body = m
		}
		channel := "tg"
		if path == "/api/test-email" {
			channel = "mail"
		}
		ok, msg := s.send(channel, body, "simJ 云端测试", "✅ simJ 云端测试成功\nKey: ****"+tail)
		return object{"ok": ok, "message": msg}, nil
	default:
		if r.Method != "GET" || !strings.HasPrefix(path, "/api/backups/") {
			return nil, unknown
		}
		id, e := strconv.ParseInt(strings.TrimPrefix(path, "/api/backups/"), 10, 64)
		if e != nil {
			return nil, unknown
		}
		meta, in, e := backup(tx, key, id)
		if e != nil {
			return nil, e
		}
		out["backup"] = meta
		sample := []object{}
		for _, row := range in.records[:min(5, len(in.records))] {
			n := []rune(str(row["number"]))
			sample = append(sample, object{"number": string(n[max(0, len(n)-4):]), "id": row["id"], "countryCode": row["countryCode"], "operator": row["operator"], "expireDate": row["expireDate"]})
		}
		out["summary"] = object{"recordSamples": sample, "settingsKeys": append([]string{}, slices.Sorted(maps.Keys(public(in.settings)))...)}
	}
	return out, tx.Commit()
}

func metadata(id int64, reason string, count, created int64) object {
	return object{"id": id, "reason": reason, "records_count": count, "created_at": created}
}

func backup(tx *sql.Tx, key string, id int64) (object, snapshot, error) {
	var raw, reason string
	var n, t int64
	e := tx.QueryRow("SELECT reason,records_count,created_at,payload FROM sync_backups WHERE id=? AND api_key=?", id, key).Scan(&reason, &n, &t, &raw)
	if e == sql.ErrNoRows {
		return nil, snapshot{}, missing
	}
	if e != nil {
		return nil, snapshot{}, e
	}
	m, e := decode(strings.NewReader(raw))
	in, err := parseSnapshot(m, false)
	if e != nil || err != nil {
		return nil, snapshot{}, &problem{400, "invalid backup", "备份内容无效"}
	}
	return metadata(id, reason, n, t), in, nil
}
