package db

import (
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

// Commands as an older CLI stored them: Go's json.Marshal (HTML escaped).
const (
	legacyCommandsA = `[{"name":"home","params":{},"step_number":1,"machine_id":"first"}]`
	legacyCommandsB = `[{"name":"note","params":{"text":"a \u003c b, 測定"},"step_number":1,"machine_id":"first"}]`
)

// legacyRows fills a database built from a previous release's init.sql.
// Protocols p1 and p2 share commands, p3 differs, p4 has none, p5 has no run.
const legacyRows = `
INSERT INTO project VALUES ('proj-1', 'Screening', NULL, '2026-01-01 00:00:00');
INSERT INTO protocol (protocol_id, project_id, user_id, username, description, commands, created_at) VALUES
 ('p1', NULL, 'u1', 'zhao', 'first', '` + legacyCommandsA + `', '2026-01-02 00:00:00'),
 ('p2', NULL, 'u2', 'lee', 'same commands', '` + legacyCommandsA + `', '2026-01-03 00:00:00'),
 ('p3', NULL, NULL, NULL, NULL, '` + legacyCommandsB + `', '2026-01-04 00:00:00'),
 ('p4', NULL, 'u1', 'zhao', 'no commands', NULL, '2026-01-05 00:00:00'),
 ('p5', NULL, 'u1', 'zhao', 'never ran', '[]', '2026-01-06 00:00:00');
INSERT INTO run (run_id, protocol_id, steps, notes, created_at) VALUES
 ('r1', 'p1', '2-5', '[2026-01-02T00:00:00Z] first [plot](plots/a.svg)', '2026-01-02 00:00:01'),
 ('r2', 'p2', NULL, NULL, '2026-01-03 00:00:01'),
 ('r3', 'p3', '1', 'O''Brien
multi-line', '2026-01-04 00:00:01'),
 ('r4', 'p4', NULL, NULL, '2026-01-05 00:00:01'),
 ('manual', NULL, NULL, 'manual notes', '2026-01-06 00:00:01');
INSERT INTO command_log (run_id, step_number, command_name, payload, machine_id, command_type, created_at) VALUES
 ('r1', 1, 'home', '{"a":1}', 'first', 'queue', '2026-01-02 00:00:02'),
 ('r2', 0, 'start', '{"b":2}', 'first', 'immediate', '2026-01-03 00:00:02'),
 ('manual', 1, 'home', '{"c":3}', 'first', 'queue', '2026-01-06 00:00:02');
`

const legacyEntityRows = `
INSERT INTO entity VALUES ('puda:S-1', 1, 'sample', NULL, '{}', 'zhao', '2026-01-02T00:00:00.000000000Z');
INSERT INTO entity_link VALUES ('0193a8f2-7c4e-7b3a-9d1e-5f2a8c6b4e10', 'puda:S-1', 'input', 'r1', NULL, NULL, 'cli', 'zhao', NULL, '2026-01-02T00:00:00.000000000Z');
`

const legacySampleRows = `
INSERT INTO sample VALUES ('s1', 'r1', '{}', '2026-01-02 00:00:03');
INSERT INTO measurement VALUES ('m1', 's1', '{}', '2026-01-02 00:00:04');
`

func legacyDB(t *testing.T, fixture, rows string) string {
	t.Helper()
	schema, err := os.ReadFile(filepath.Join("testdata", fixture))
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "puda.db")
	conn, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	if _, err := conn.Exec(string(schema)); err != nil {
		t.Fatal(err)
	}
	if _, err := conn.Exec(legacyRows + rows); err != nil {
		t.Fatal(err)
	}
	return path
}

// tableRows returns every row of a table as text-cast values with their
// SQLite storage types, in rowid order.
func tableRows(t *testing.T, conn *sql.DB, table string, columns ...string) [][]string {
	t.Helper()
	var selected []string
	for _, column := range columns {
		selected = append(selected, fmt.Sprintf("typeof(%[1]s) || ':' || COALESCE(CAST(%[1]s AS TEXT), 'NULL')", column))
	}
	query := "SELECT " + strings.Join(selected, ", ") + " FROM " + table
	if !strings.HasPrefix(table, "pragma_") {
		query += " ORDER BY rowid"
	}
	rows, err := conn.Query(query)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var out [][]string
	for rows.Next() {
		values := make([]string, len(columns))
		targets := make([]any, len(columns))
		for i := range values {
			targets[i] = &values[i]
		}
		if err := rows.Scan(targets...); err != nil {
			t.Fatal(err)
		}
		out = append(out, values)
	}
	return out
}

func columnNames(t *testing.T, conn *sql.DB, table string) []string {
	t.Helper()
	rows, err := conn.Query("SELECT name FROM pragma_table_info(?) ORDER BY cid", table)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var names []string
	for rows.Next() {
		var name string
		if err := rows.Scan(&name); err != nil {
			t.Fatal(err)
		}
		names = append(names, name)
	}
	return names
}

// tableShape is a table's columns and foreign keys, to compare a migrated
// table with a freshly created one.
func tableShape(t *testing.T, conn *sql.DB, table string) [][]string {
	t.Helper()
	shape := tableRows(t, conn, "pragma_table_info('"+table+"')", "name", "type", `"notnull"`, "dflt_value", "pk")
	return append(shape, tableRows(t, conn, "pragma_foreign_key_list('"+table+"')", `"table"`, `"from"`, `"to"`, "on_delete")...)
}

func TestMigrationFromPreviousSchemasKeepsEveryRow(t *testing.T) {
	for _, tc := range []struct{ fixture, rows string }{
		{"init-before-run-events.sql", legacyEntityRows},
		{"init-v0.2.0-rc3.sql", legacySampleRows},
	} {
		t.Run(tc.fixture, func(t *testing.T) {
			path := legacyDB(t, tc.fixture, tc.rows)
			raw, err := sql.Open("sqlite", path)
			if err != nil {
				t.Fatal(err)
			}
			defer raw.Close()
			untouched := map[string][][]string{}
			for _, table := range []string{"project", "command_log", "entity", "entity_link", "sample", "measurement"} {
				if columns := columnNames(t, raw, table); columns != nil {
					untouched[table] = tableRows(t, raw, table, columns...)
				}
			}
			runColumnsBefore := []string{"run_id", "protocol_id", "steps", "notes", "created_at"}
			runsBefore := tableRows(t, raw, "run", runColumnsBefore...)

			// Concurrent first opens: one migrates, the others wait and see
			// the new schema. Later opens are no-ops.
			var wg sync.WaitGroup
			errs := make(chan error, 8)
			for i := 0; i < 8; i++ {
				wg.Add(1)
				go func() {
					defer wg.Done()
					store, err := Connect(path)
					if err == nil {
						err = store.Disconnect()
					}
					errs <- err
				}()
			}
			wg.Wait()
			close(errs)
			for err := range errs {
				if err != nil {
					t.Fatal(err)
				}
			}
			for i := 0; i < 2; i++ {
				store, err := Connect(path)
				if err != nil {
					t.Fatalf("reopen %d: %v", i, err)
				}
				store.Disconnect()
			}

			for table, want := range untouched {
				if got := tableRows(t, raw, table, columnNames(t, raw, table)...); !reflect.DeepEqual(got, want) {
					t.Errorf("%s changed:\n got %v\nwant %v", table, got, want)
				}
			}
			if got := tableRows(t, raw, "run", runColumnsBefore...); !reflect.DeepEqual(got, runsBefore) {
				t.Errorf("run columns changed:\n got %v\nwant %v", got, runsBefore)
			}

			shaA, shaB := puda.CommandsSHA256(legacyCommandsA), puda.CommandsSHA256(legacyCommandsB)
			shaEmpty := puda.CommandsSHA256("[]")
			wantProtocols := [][]string{
				{"text:" + shaA, "text:" + legacyCommandsA, "text:2026-01-02 00:00:00"},
				{"text:" + shaB, "text:" + legacyCommandsB, "text:2026-01-04 00:00:00"},
				{"text:" + shaEmpty, "text:[]", "text:2026-01-06 00:00:00"},
			}
			if got := tableRows(t, raw, "protocol", "sha256", "commands", "created_at"); !reflect.DeepEqual(got, wantProtocols) {
				t.Errorf("protocol rows:\n got %v\nwant %v", got, wantProtocols)
			}
			null := "null:NULL"
			wantRuns := [][]string{
				{"text:r1", "text:" + shaA, "text:first", "text:zhao", "text:u1", null, null, null},
				{"text:r2", "text:" + shaA, "text:same commands", "text:lee", "text:u2", null, null, null},
				{"text:r3", "text:" + shaB, null, null, null, null, null, null},
				{"text:r4", null, "text:no commands", "text:zhao", "text:u1", null, null, null},
				{"text:manual", null, null, null, null, null, null, null},
			}
			if got := tableRows(t, raw, "run", "run_id", "protocol_sha256", "protocol_description", "username", "user_id", "status", "ended_at", "error"); !reflect.DeepEqual(got, wantRuns) {
				t.Errorf("run protocol context:\n got %v\nwant %v", got, wantRuns)
			}

			fresh, err := Connect(filepath.Join(t.TempDir(), "fresh.db"))
			if err != nil {
				t.Fatal(err)
			}
			defer fresh.Disconnect()
			for _, table := range []string{"protocol", "run", "outbox"} {
				if got, want := tableShape(t, raw, table), tableShape(t, fresh.db, table); !reflect.DeepEqual(got, want) {
					t.Errorf("migrated %s differs from a fresh one:\n got %v\nwant %v", table, got, want)
				}
			}
			if problems := tableRows(t, raw, "pragma_foreign_key_check('run')", `"table"`); len(problems) > 0 {
				t.Errorf("run has dangling foreign keys: %v", problems)
			}

			// The migrated database works with the new writers, foreign keys on.
			store, err := Connect(path)
			if err != nil {
				t.Fatal(err)
			}
			defer store.Disconnect()
			var foreignKeys int
			if err := store.db.QueryRow("PRAGMA foreign_keys").Scan(&foreignKeys); err != nil || foreignKeys != 1 {
				t.Fatalf("foreign_keys=%d err=%v", foreignKeys, err)
			}
			if err := store.InsertProtocol(shaA, legacyCommandsA); err != nil {
				t.Fatal(err)
			}
			label := "p1"
			if err := store.InsertRun(Run{RunID: "r-new", ProtocolID: &label, ProtocolSHA256: &shaA, Username: "zhao", UserID: "u1"}); err != nil {
				t.Fatal(err)
			}
			missing := strings.Repeat("0", 64)
			if err := store.InsertRun(Run{RunID: "r-bad", ProtocolSHA256: &missing}); err == nil {
				t.Fatal("run accepted a protocol_sha256 with no protocol row")
			}
		})
	}
}

func TestProtocolKeyedByCommandsHash(t *testing.T) {
	store, err := Connect(filepath.Join(t.TempDir(), "puda.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	commands := []puda.CommandRequest{{Name: "move", Params: map[string]any{"x": 0.00001, "label": "<A&B>"}, StepNumber: 1, MachineID: "first"}}
	text, sha, err := puda.CommandsJSON(commands)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(text, `\u003c`) || strings.HasSuffix(text, "\n") || sha != puda.CommandsSHA256(text) {
		t.Fatalf("commands_json %q sha %s", text, sha)
	}
	for i := 0; i < 3; i++ { // a benchmark rerunning one file stores it once
		if err := store.InsertProtocol(sha, text); err != nil {
			t.Fatal(err)
		}
	}
	// Same commands from an edited description or protocol_id: same hash.
	again, shaAgain, _ := puda.CommandsJSON(append([]puda.CommandRequest(nil), commands...))
	edited := append([]puda.CommandRequest(nil), commands...)
	edited[0].StepNumber = 2
	_, shaEdited, _ := puda.CommandsJSON(edited)
	if again != text || shaAgain != sha || shaEdited == sha {
		t.Fatalf("hash not stable: %s %s %s", sha, shaAgain, shaEdited)
	}
	var count int
	var stored string
	if err := store.db.QueryRow("SELECT COUNT(*), MAX(commands) FROM protocol").Scan(&count, &stored); err != nil || count != 1 || stored != text {
		t.Fatalf("count=%d stored=%q err=%v", count, stored, err)
	}
}

func TestEndRunRecordsOutcome(t *testing.T) {
	store, err := Connect(filepath.Join(t.TempDir(), "puda.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	if created, err := store.EnsureRun("manual", "zhao", "u1"); err != nil || !created {
		t.Fatal(created, err)
	}
	if created, err := store.EnsureRun("manual", "lee", "u2"); err != nil || created {
		t.Fatal(created, err)
	}
	reason := "stopped"
	if err := store.EndRun("manual", RunAborted, "2026-12-04T05:00:00.000000000Z", &reason); err != nil {
		t.Fatal(err)
	}
	var status, endedAt, errText, username string
	if err := store.db.QueryRow("SELECT status, ended_at, error, username FROM run WHERE run_id='manual'").Scan(&status, &endedAt, &errText, &username); err != nil {
		t.Fatal(err)
	}
	if status != RunAborted || endedAt != "2026-12-04T05:00:00.000000000Z" || errText != reason || username != "zhao" {
		t.Fatalf("%s %s %s %s", status, endedAt, errText, username)
	}
	if err := store.EndRun("missing", RunCompleted, "2026-12-04T05:00:00.000000000Z", nil); err == nil {
		t.Fatal("ended a missing run")
	}
	if err := store.EndRun("manual", "done", "2026-12-04T05:00:00.000000000Z", nil); err == nil {
		t.Fatal("accepted an unknown status")
	}
}

// Hand-built run tables from before the run context columns gain steps and
// notes on every connection without losing what was already there.
func TestLegacyRunTableGainsContextColumns(t *testing.T) {
	for _, tc := range []struct {
		name, schema          string
		steps, notes, created string // "" means NULL
	}{
		{"pre-context", "CREATE TABLE run (run_id TEXT PRIMARY KEY, protocol_id TEXT, created_at TIMESTAMP); INSERT INTO run VALUES ('r', NULL, '2020-01-02');", "", "", "2020-01-02"},
		{"steps only", "CREATE TABLE run(run_id TEXT PRIMARY KEY, protocol_id TEXT, created_at TIMESTAMP, steps TEXT); INSERT INTO run(run_id,steps) VALUES ('r','keep me');", "keep me", "", ""},
		{"notes only", "CREATE TABLE run(run_id TEXT PRIMARY KEY, protocol_id TEXT, created_at TIMESTAMP, notes TEXT); INSERT INTO run(run_id,notes) VALUES ('r','keep me');", "", "keep me", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "puda.db")
			conn, err := sql.Open("sqlite", path)
			if err != nil {
				t.Fatal(err)
			}
			_, err = conn.Exec(tc.schema)
			conn.Close()
			if err != nil {
				t.Fatal(err)
			}
			for i := 0; i < 3; i++ {
				store, err := Connect(path)
				if err != nil {
					t.Fatal(err)
				}
				var steps, notes, created sql.NullString
				err = store.db.QueryRow("SELECT steps, notes, CAST(created_at AS TEXT) FROM run WHERE run_id='r'").Scan(&steps, &notes, &created)
				store.Disconnect()
				if err != nil || steps.String != tc.steps || steps.Valid != (tc.steps != "") || notes.String != tc.notes || notes.Valid != (tc.notes != "") || created.String != tc.created {
					t.Fatalf("connection %d: steps=%v notes=%v created=%v err=%v", i+1, steps, notes, created, err)
				}
			}
		})
	}
}
