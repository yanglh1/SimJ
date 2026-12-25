package main

import (
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func testService(t *testing.T) *service {
	t.Helper()
	db, e := openDB(t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() { db.Close() })
	return &service{db: db, send: func(string, object, string, string) (bool, string) { panic("unexpected network call") }}
}

func call(s *service, key, path, body string) (int, object) {
	method := "GET"
	if body != "" {
		method = "POST"
	}
	r := httptest.NewRequest(method, "/api/"+path, strings.NewReader(body))
	r.Header.Set("X-API-Key", key)
	w := httptest.NewRecorder()
	s.ServeHTTP(w, r)
	var m object
	if e := json.Unmarshal(w.Body.Bytes(), &m); e != nil {
		panic(e)
	}
	return w.Code, m
}

func expect(t *testing.T, s *service, key, path, body string, status int) object {
	t.Helper()
	code, m := call(s, key, path, body)
	if code != status {
		t.Fatalf("%s: status %d: %v", path, code, m)
	}
	return m
}

func register(t *testing.T, s *service) string {
	t.Helper()
	key := str(expect(t, s, "", "register", "{}", 200)["apiKey"])
	if !keyPattern.MatchString(key) {
		t.Fatal("bad generated key")
	}
	return key
}

func TestConcurrentWriters(t *testing.T) {
	s := testService(t)
	k := register(t, s)
	results := make(chan int, 16)
	for i := range 16 {
		go func() {
			code, _ := call(s, k, "sync", fmt.Sprintf(`{"baseRevision":0,"records":[{"id":"r","number":"%d"}]}`, i))
			results <- code
		}()
	}
	counts := map[int]int{}
	for range 16 {
		counts[<-results]++
	}
	if counts[200] != 1 || counts[409] != 15 {
		t.Fatal(counts)
	}
}

func TestAtomicRestoreAndAccountIsolation(t *testing.T) {
	s := testService(t)
	k := register(t, s)
	other := register(t, s)
	expect(t, s, k, "sync", `{"baseRevision":0,"records":[{"id":"a","number":"123"}],"settings":{"smtpPass":"discard","cloudEnabled":true}}`, 200)
	expect(t, s, k, "sync", `{"baseRevision":1,"records":[],"deletedIds":["a"]}`, 200)
	expect(t, s, other, "backups/1", "", 404)
	expect(t, s, other, "restore-backup", `{"backupId":1}`, 404)
	for _, req := range []string{`{"baseRevision":2,"records":[{"id":"b","number":"456"}],"restoreIds":["b"]}`, `{"baseRevision":2,"records":[{"id":"a","number":""}]}`, `{"baseRevision":2,"records":[{"number":"2","id":"x"},{"number":"1","id":"x"}]}`, `{"baseRevision":true,"records":[]}`, `{"baseRevision":2,"records":null}`} {
		expect(t, s, k, "sync", req, 400)
	}
	if _, e := s.db.Exec("UPDATE sync_backups SET payload='bad' WHERE id=1"); e != nil {
		t.Fatal(e)
	}
	expect(t, s, k, "restore-backup", `{"backupId":1}`, 400)
	if expect(t, s, k, "backups", "", 200)["total"] != float64(1) {
		t.Fatal("uncommitted backup leaked")
	}
	v := expect(t, s, k, "sync", "", 200)
	if v["revision"] != float64(2) || v["records"] != float64(0) || strings.Contains(encoded(v), "discard") {
		t.Fatal(v)
	}
}

func TestReservedIdentities(t *testing.T) {
	s := testService(t)
	k := register(t, s)
	expect(t, s, k, "sync", `{"baseRevision":0,"records":[{"id":"a","number":"123"}]}`, 200)
	v := expect(t, s, k, "sync", `{"baseRevision":1,"records":[{"id":"b","number":"123"},{"id":"a","number":"456","modifiedAt":4}]}`, 200)
	if v["records"] != float64(2) {
		t.Fatal(v)
	}
}

func TestDailyWindow(t *testing.T) {
	c := object{"remindDays": 0, "remindHour": 9, "remindMinute": 30}
	r := object{"expireDate": "2026-01-15", "number": "1234"}
	at := time.Date(2026, 1, 15, 9, 30, 0, 0, time.Local)
	for _, v := range []struct {
		at              time.Time
		force, expected bool
	}{{at, false, true}, {at.Add(-time.Minute), false, false}, {at.Add(-time.Minute), true, true}, {at.AddDate(0, 0, -1), true, false}, {at.AddDate(0, 0, 1), true, false}} {
		if _, ok := due(r, c, v.at, v.force); ok != v.expected {
			t.Fatal(v)
		}
	}
	r["number"] = ""
	if _, ok := due(r, c, at, true); ok {
		t.Fatal("numberless record")
	}
}

func TestDeliveryLease(t *testing.T) {
	s := testService(t)
	k := register(t, s)
	var sends atomic.Int32
	started, release := make(chan struct{}), make(chan struct{})
	result := make(chan string, 1)
	send := func() (bool, string) {
		if sends.Add(1) == 1 {
			close(started)
			<-release
			return false, "private provider detail"
		}
		return true, "OK"
	}
	run := func() string {
		out, e := s.deliver(k, "a", "tg", "2026-01-15", "2026-01-16", send)
		if e != nil {
			t.Error(e)
		}
		return out
	}
	go func() { result <- run() }()
	<-started
	other := run()
	close(release)
	if first := <-result; first != "failed" || other != "duplicate" || run() != "tg" || run() != "duplicate" || sends.Load() != 2 {
		t.Fatal("claim, retry or deduplication failed")
	}
}

func TestPeriodicAndManual(t *testing.T) {
	s := testService(t)
	k := register(t, s)
	today := time.Now().Format(time.DateOnly)
	expect(t, s, k, "sync", fmt.Sprintf(`{"baseRevision":0,"records":[{"id":"a","number":"123456789","expireDate":"%s"}]}`, today), 200)
	tx, e := s.db.Begin()
	if e != nil {
		t.Fatal(e)
	}
	defer tx.Rollback()
	if e = saveSettings(tx, k, object{"cloudEnabled": true, "botToken": "test", "chatId": "fixture", "tgEnabled": true, "remindHour": 0, "remindDays": 0}); e != nil {
		t.Fatal(e)
	}
	if e = tx.Commit(); e != nil {
		t.Fatal(e)
	}
	s.send = func(ch string, c object, subject, body string) (bool, string) {
		if strings.Contains(body, "123456789") {
			t.Fatal("unmasked number")
		}
		return true, "ok"
	}
	stats, e := s.scan("")
	if e != nil || stats["tg"] != 1 {
		t.Fatal(stats, e)
	}
	stats, e = s.scan(k)
	if e != nil || stats["duplicate"] != 1 {
		t.Fatal(stats, e)
	}
}

func BenchmarkMerge1000(b *testing.B) {
	records := make([]object, 1000)
	for i := range records {
		v := fmt.Sprint(i)
		records[i] = object{"id": v, "number": v}
	}
	for b.Loop() {
		s := state{map[string]object{}, map[string]string{}, ids{}}
		if err := s.apply(snapshot{records: records, deleted: ids{}, restored: ids{}}, false); err != nil || len(s.records) != 1000 {
			b.Fatal(err)
		}
	}
}
