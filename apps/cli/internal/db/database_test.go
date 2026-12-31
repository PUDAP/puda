package db

import (
	"database/sql"
	"fmt"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
)

// EnsureRun creates a run once, across connections, and never changes an
// existing run or its logs; InsertRun still rejects a duplicate.
func TestEnsureRunIsIdempotent(t *testing.T) {
	path := filepath.Join(t.TempDir(), "puda.db")
	for i := 0; i < 2; i++ {
		store, err := Connect(path)
		if err != nil {
			t.Fatal(err)
		}
		created, err := store.EnsureRun("machine-run", "zhao", "u1")
		var count int
		if err == nil {
			err = store.db.QueryRow("SELECT COUNT(*) FROM run WHERE run_id = ?", "machine-run").Scan(&count)
		}
		store.Disconnect()
		if err != nil || count != 1 || created != (i == 0) {
			t.Fatalf("invocation %d: created=%v count=%d err=%v", i+1, created, count, err)
		}
	}

	store, err := Connect(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Disconnect() })
	if _, err := store.db.Exec(`
		INSERT INTO run (run_id, protocol_id, created_at)
		VALUES ('run-1', 'protocol-1', '2026-01-01 00:00:00');
		INSERT INTO command_log (run_id, payload, command_type)
		VALUES ('run-1', '{}', 'queue');
	`); err != nil {
		t.Fatal(err)
	}
	if created, err := store.EnsureRun("run-1", "zhao", "u1"); err != nil || created {
		t.Fatal(created, err)
	}
	var unchanged, logs int
	if err := store.db.QueryRow(`SELECT COUNT(*) FROM run
		WHERE run_id = 'run-1' AND protocol_id = 'protocol-1'
		AND created_at = '2026-01-01 00:00:00'`).Scan(&unchanged); err != nil {
		t.Fatal(err)
	}
	if err := store.db.QueryRow("SELECT COUNT(*) FROM command_log WHERE run_id = 'run-1'").Scan(&logs); err != nil {
		t.Fatal(err)
	}
	if unchanged != 1 || logs != 1 {
		t.Fatalf("existing run or logs changed: matching runs=%d, logs=%d", unchanged, logs)
	}
	if err := store.InsertRun(Run{RunID: "run-1"}); err == nil {
		t.Fatal("InsertRun should still reject duplicate run IDs")
	}
}

// Re-starting an ended run (e.g. the reused "manual" ID) keeps its row and
// marks it running again: status running, ended_at and error cleared.
func TestReopenRunMarksAnEndedRunRunningAgain(t *testing.T) {
	store, err := Connect(filepath.Join(t.TempDir(), "puda.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	if created, err := store.EnsureRun("manual", "zhao", "u1"); err != nil || !created {
		t.Fatal(created, err)
	}
	failure := "tip not attached"
	if err := store.EndRun("manual", RunFailed, "2026-12-01T00:00:00Z", &failure); err != nil {
		t.Fatal(err)
	}
	if created, err := store.EnsureRun("manual", "zhao", "u1"); err != nil || created {
		t.Fatalf("an ended run was recreated: created=%v err=%v", created, err)
	}
	if err := store.ReopenRun("manual"); err != nil {
		t.Fatal(err)
	}
	var status string
	var endedAt, errText sql.NullString
	if err := store.db.QueryRow("SELECT status, ended_at, error FROM run WHERE run_id = 'manual'").Scan(&status, &endedAt, &errText); err != nil {
		t.Fatal(err)
	}
	if status != RunRunning || endedAt.Valid || errText.Valid {
		t.Fatalf("status=%s ended_at=%v error=%v, want running with no end", status, endedAt, errText)
	}
}

// Every command gets its own step when it is sent, also from several processes
// and while earlier commands are not logged yet.
func TestTakeStepNumberIsNeverRepeated(t *testing.T) {
	path := filepath.Join(t.TempDir(), "puda.db")
	store, err := Connect(path)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	if _, err := store.TakeStepNumber("unknown"); err == nil {
		t.Fatal("a step was given out for a run that does not exist")
	}
	for _, run := range []string{"run-a", "run-b"} {
		if _, err := store.EnsureRun(run, "zhao", "u1"); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := store.db.Exec(`INSERT INTO command_log (run_id, step_number, payload) VALUES ('run-a', 4, '{}'), ('run-b', 9, '{}')`); err != nil {
		t.Fatal(err)
	}
	steps := make(chan int, 8)
	for range 8 {
		go func() {
			step := 0
			if other, err := Connect(path); err == nil {
				step, _ = other.TakeStepNumber("run-a")
				other.Disconnect()
			}
			steps <- step
		}()
	}
	got := make([]int, 0, 8)
	for range 8 {
		got = append(got, <-steps)
	}
	slices.Sort(got)
	if want := []int{5, 6, 7, 8, 9, 10, 11, 12}; !slices.Equal(got, want) {
		t.Fatalf("steps %v, want %v after the logged step 4", got, want)
	}
}

func TestInsertRunSteps(t *testing.T) {
	store, err := Connect(filepath.Join(t.TempDir(), "puda.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	protocol := "p"
	for _, selector := range []string{"", "5-9", "2,4-6", " 2, 4-6 "} {
		var steps *string
		if selector != "" {
			steps = &selector
		}
		if err := store.InsertRun(Run{RunID: "run" + selector, ProtocolID: &protocol, Steps: steps}); err != nil {
			t.Fatal(err)
		}
		var got sql.NullString
		if err := store.db.QueryRow("SELECT steps FROM run WHERE run_id=?", "run"+selector).Scan(&got); err != nil {
			t.Fatal(err)
		}
		if got.Valid != (steps != nil) || got.String != selector {
			t.Fatalf("got %v for %q", got, selector)
		}
	}
}

func TestConcurrentRunNotes(t *testing.T) {
	path := filepath.Join(t.TempDir(), "puda.db")
	store, err := Connect(path)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	if _, err := store.db.Exec(`INSERT INTO run(run_id,protocol_id,steps,notes) VALUES ('r','p','2,4-6','original [plot](plots/原.svg)');`); err != nil {
		t.Fatal(err)
	}
	const writers = 16
	start := make(chan struct{})
	errs := make(chan error, writers)
	var wg sync.WaitGroup
	for i := 0; i < writers; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			<-start
			other, err := Connect(path)
			if err != nil {
				errs <- err
				return
			}
			defer other.Disconnect()
			text := fmt.Sprintf("note-%02d 'quoted'\n測定 [data](exports/a.csv)", i)
			saved, err := other.AppendRunNote("r", text, "2026-12-04T05:00:00.000000000Z")
			if err == nil && (!strings.HasPrefix(saved, "original [plot](plots/原.svg)") || !strings.HasSuffix(saved, text)) {
				err = fmt.Errorf("incorrect writer readback: %q", saved)
			}
			errs <- err
		}(i)
	}
	close(start)
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Error(err)
		}
	}
	var notes, steps string
	if err := store.db.QueryRow("SELECT notes,steps FROM run WHERE run_id='r'").Scan(&notes, &steps); err != nil {
		t.Fatal(err)
	}
	if steps != "2,4-6" || !strings.HasPrefix(notes, "original [plot](plots/原.svg)") {
		t.Fatal("original metadata lost")
	}
	for i := 0; i < writers; i++ {
		text := fmt.Sprintf("note-%02d 'quoted'\n測定 [data](exports/a.csv)", i)
		if strings.Count(notes, text) != 1 {
			t.Fatalf("lost or repeated note %d: %q", i, notes)
		}
	}
}

// A note needs an existing run (manual runs included) and non-blank text,
// and is stored verbatim through a parameterized append.
func TestAppendRunNote(t *testing.T) {
	store, err := Connect(filepath.Join(t.TempDir(), "puda.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	if _, err := store.EnsureRun("standalone", "zhao", "u1"); err != nil {
		t.Fatal(err)
	}
	if _, err := store.db.Exec(`INSERT INTO run(run_id,protocol_id) VALUES ('O''Brien','p');`); err != nil {
		t.Fatal(err)
	}
	const at = "2026-12-04T05:00:00.000000000Z"
	injection := "'; DROP TABLE run; --\n[log](logs/run.txt)"
	for _, tc := range []struct {
		run, text, want string // want "" means rejected
	}{
		{"missing", "x", ""},
		{"standalone", " \t\n\u2003", ""},
		{"standalone", "manual session", "[" + at + "] manual session"},
		{"O'Brien", injection, "[" + at + "] " + injection},
	} {
		saved, err := store.AppendRunNote(tc.run, tc.text, at)
		if (tc.want == "") != (err != nil) || saved != tc.want {
			t.Errorf("%s %q: saved %q err=%v, want %q", tc.run, tc.text, saved, err, tc.want)
		}
	}
}
