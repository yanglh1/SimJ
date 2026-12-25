package main

import (
	"encoding/json"
	"github.com/google/uuid"
	"maps"
	"slices"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

type object = map[string]any
type ids map[string]bool

func str(v any) string { s, _ := v.(string); return s }

func integer(v any, def int64) int64 {
	switch n := v.(type) {
	case json.Number:
		if i, e := n.Int64(); e == nil {
			return i
		}
	case int:
		return int64(n)
	case int64:
		return n
	case string:
		if i, e := strconv.ParseInt(n, 10, 64); e == nil {
			return i
		}
	}
	return def
}

func flag(m object, k string, def bool) bool {
	v, ok := m[k].(bool)
	if !ok {
		return def
	}
	return v
}

func digits(s string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsDigit(r) {
			return r
		}
		return -1
	}, s)
}

func nonempty(v any) bool { return strings.TrimSpace(str(v)) != "" }

func validID(v any) bool { return nonempty(v) && utf8.RuneCountInString(str(v)) <= 256 }

func edit(r object, k string) int64 {
	n, ok := r[k].(json.Number)
	if !ok {
		return 0
	}
	i, e := n.Int64()
	if e != nil || i < 1 || i > 253402300799999 {
		return 0
	}
	return i
}

func freshness(r object) string {
	return max(str(r["activatedAt"]), str(r["createdAt"]), str(r["expireDate"]))
}

func copyFields(dst, src object, fields ...string) {
	for _, k := range fields {
		if v, ok := src[k]; ok {
			dst[k] = v
		} else {
			delete(dst, k)
		}
	}
}

func combine(old, in object) object {
	a, b := edit(old, "modifiedAt"), edit(in, "modifiedAt")
	winner := old
	if b > a || (a == 0 && b == 0 && freshness(in) > freshness(old)) {
		winner = in
	}
	out := maps.Clone(winner)
	order := old
	if edit(in, "orderEditedAt") > edit(old, "orderEditedAt") {
		order = in
	}
	copyFields(out, order, "sortOrder", "orderEditedAt")
	a, b = edit(old, "expiryEditedAt"), edit(in, "expiryEditedAt")
	if a > 0 || b > 0 {
		expiry := old
		if b > a {
			expiry = in
		}
		copyFields(out, expiry, "startDate", "expireDate", "longTerm", "cycleDays", "expiryEditedAt")
	}
	return out
}

type snapshot struct {
	records           []object
	settings          object
	deleted, restored ids
}

func parseSnapshot(m object, merge bool) (snapshot, error) {
	s := snapshot{records: []object{}, settings: object{}, deleted: ids{}, restored: ids{}}
	if val, has := m["settings"]; has {
		var ok bool
		s.settings, ok = val.(object)
		if !ok {
			return s, invalid
		}
	}
	rows, ok := m["records"].([]any)
	if !ok {
		return s, invalid
	}
	seen := ids{}
	for _, v := range rows {
		r, ok := v.(object)
		if !ok {
			return s, invalid
		}
		id, has := r["id"]
		if has && (!validID(id) || seen[str(id)]) {
			return s, invalid
		}
		if !nonempty(r["number"]) && !(r["number"] == "" && has && nonempty(r["smdp"]) && nonempty(r["activationCode"])) {
			return s, invalid
		}
		if has {
			seen[str(id)] = true
		} else {
			r["id"] = uuid.NewString()
		}
		s.records = append(s.records, r)
	}
	for _, k := range []string{"deletedIds", "restoreIds"} {
		raw, has := m[k]
		if !has {
			continue
		}
		list, ok := raw.([]any)
		if !ok {
			return s, invalid
		}
		for _, v := range list {
			if !validID(v) {
				return s, invalid
			}
			id := str(v)
			if k == "deletedIds" {
				s.deleted[id] = true
				continue
			}
			if !merge || !seen[id] || s.deleted[id] || s.restored[id] {
				return s, invalid
			}
			s.restored[id] = true
		}
	}
	return s, nil
}

type state struct {
	records map[string]object
	aliases map[string]string
	deleted ids
}

func numberKey(r object) string {
	n := digits(str(r["number"]))
	if n == "" {
		return ""
	}
	return digits(str(r["countryCode"])) + ":" + n
}

func (s *state) apply(in snapshot, replace bool) error {
	revive := maps.Clone(in.restored)
	removed := maps.Clone(in.deleted)
	if replace {
		for id := range s.records {
			removed[id] = true
		}
		for _, r := range in.records {
			revive[str(r["id"])] = true
		}
	} else {
		for id := range revive {
			if !s.deleted[id] {
				return invalid
			}
		}
	}
	for id := range revive {
		delete(removed, id)
	}
	for a, c := range s.aliases {
		if removed[a] {
			removed[c] = true
		}
	}
	for a, c := range s.aliases {
		if removed[c] {
			removed[a] = true
		}
	}
	for id := range removed {
		delete(s.records, id)
		delete(s.aliases, id)
		s.deleted[id] = true
	}
	for id := range revive {
		delete(s.aliases, id)
		delete(s.deleted, id)
	}
	if replace {
		s.records = make(map[string]object, len(in.records))
		for _, r := range in.records {
			s.records[str(r["id"])] = r
		}
		return nil
	}
	// Reserve all identities first so that number fallback cannot steal a later exact match.
	// A present but empty target means the number is ambiguous.
	index := make(map[string]string, len(s.records))
	reserved := make(ids, len(in.records))
	counts := make(map[string]int, len(in.records))
	for id, r := range s.records {
		if n := numberKey(r); n != "" {
			if _, exists := index[n]; exists {
				index[n] = ""
			} else {
				index[n] = id
			}
		}
	}
	type item struct {
		record object
		number string
	}
	incoming := make([]item, 0, len(in.records))
	for _, r := range in.records {
		id := str(r["id"])
		if s.deleted[id] {
			continue
		}
		if target, ok := s.aliases[id]; ok {
			id = target
		}
		if reserved[id] {
			return invalid
		}
		reserved[id] = true
		number := numberKey(r)
		counts[number]++
		r["id"] = id
		incoming = append(incoming, item{r, number})
	}
	for _, entry := range incoming {
		r, n := entry.record, entry.number
		id := str(r["id"])
		candidate := index[n]
		if s.records[id] == nil && !revive[id] && counts[n] == 1 && candidate != "" && !reserved[candidate] {
			s.aliases[id] = candidate
			id = candidate
		}
		if old := s.records[id]; old != nil {
			r = combine(old, r)
		}
		r["id"] = id
		s.records[id] = r
	}
	return nil
}

func (s *state) ordered() []object {
	out := make([]object, 0, len(s.records))
	for _, id := range slices.Sorted(maps.Keys(s.records)) {
		out = append(out, s.records[id])
	}
	return out
}
