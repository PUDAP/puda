package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	natsio "github.com/nats-io/nats.go"
	"github.com/spf13/cobra"
)

// testGlobalConfigWithProfile logs in as zhao with an active NATS profile;
// publishes are captured by the tests, so nothing connects to it.
const testGlobalConfigWithProfile = `{"user":{"user_id":"u1","username":"zhao"},"active_profile":"lab","profiles":{"lab":{"nats_servers":"nats://127.0.0.1:4222","e2e":false}}}`

// removeNATSProfile leaves only the identity in the global config.
func removeNATSProfile(t *testing.T) {
	t.Helper()
	path := filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "puda", "config.json")
	if err := os.WriteFile(path, []byte(`{"user":{"user_id":"u1","username":"zhao"}}`), 0600); err != nil {
		t.Fatal(err)
	}
}

// testProject creates a temp project (HOME, global config with the lab
// profile, puda.config and its database) and runs setupSQL in it.
func testProject(t *testing.T, projectConfig, setupSQL string) *db.Store {
	t.Helper()
	dir := t.TempDir()
	t.Chdir(dir)
	t.Setenv("HOME", dir)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(dir, ".config"))
	if err := os.MkdirAll(filepath.Join(dir, ".config", "puda"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, ".config", "puda", "config.json"), []byte(testGlobalConfigWithProfile), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "puda.config"), []byte(projectConfig), 0600); err != nil {
		t.Fatal(err)
	}
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Disconnect() })
	if _, err := store.ExecSQL(setupSQL); err != nil {
		t.Fatal(err)
	}
	return store
}

// runProject creates a project with protocol run r and manual run "manual",
// logs in as zhao and captures run events instead of publishing them.
func runProject(t *testing.T) (*db.Store, *[]any) {
	t.Helper()
	store := testProject(t, `{"user":{"user_id":"u1","username":"zhao"},"database":{"path":"puda.db"},"project_id":"proj-1"}`,
		`INSERT INTO project(project_id,name,description) VALUES ('proj-1','Screening','');
		INSERT INTO run(run_id,protocol_id) VALUES ('r','p'), ('manual',NULL);`)
	var published []any
	previous := publishRunEvent
	publishRunEvent = func(nc *natsio.Conn, store *db.Store, event any) error {
		published = append(published, event)
		return nil
	}
	t.Cleanup(func() { publishRunEvent = previous })
	return store, &published
}

func executeRunNote(t *testing.T, args ...string) (string, error) {
	t.Helper()
	for _, name := range []string{"run", "text"} {
		f := runNoteCmd.Flags().Lookup(name)
		f.Value.Set("")
		f.Changed = false
	}
	root := &cobra.Command{Use: "test", SilenceErrors: true, SilenceUsage: true}
	runCmd.RemoveCommand(runNoteCmd)
	root.AddCommand(runNoteCmd)
	defer func() {
		root.RemoveCommand(runNoteCmd)
		runCmd.AddCommand(runNoteCmd)
	}()
	var out bytes.Buffer
	root.SetOut(&out)
	root.SetErr(&out)
	root.SetArgs(append([]string{"note"}, args...))
	err := root.Execute()
	return out.String(), err
}

type noteOutput struct {
	RunID        string `json:"run_id"`
	NoteID       string `json:"note_id"`
	NotedAt      string `json:"noted_at"`
	Notes        string `json:"notes"`
	Published    *bool  `json:"published"`
	PublishError string `json:"publish_error"`
	Queued       bool   `json:"queued"`
}

func TestRunNoteAppendsVerbatimPublishesAndReturnsReadback(t *testing.T) {
	store, published := runProject(t)
	texts := []string{"O'Brien says \"成功\"\n[plot](plots/a b.svg)\n[report](reports/result.md)", "  second line\n測定 Δ 🧪  "}
	previous := ""
	for i, text := range texts {
		out, err := executeRunNote(t, "--run", "r", "--text", text)
		if err != nil {
			t.Fatal(err)
		}
		var result noteOutput
		if err = json.Unmarshal([]byte(out), &result); err != nil {
			t.Fatalf("%s: %v", out, err)
		}
		var saved string
		if err := store.QueryRow("SELECT notes FROM run WHERE run_id='r'").Scan(&saved); err != nil {
			t.Fatal(err)
		}
		if result.RunID != "r" || result.Notes != saved || !strings.HasSuffix(saved, text) || !strings.HasPrefix(saved, previous) {
			t.Fatalf("incorrect readback: %+v saved=%q", result, saved)
		}
		entry := strings.TrimPrefix(strings.TrimPrefix(saved, previous), "\n\n")
		if entry != "["+result.NotedAt+"] "+text {
			t.Fatalf("entry %q, noted_at %q", entry, result.NotedAt)
		}
		parsed, err := time.Parse(time.RFC3339Nano, result.NotedAt)
		if err != nil || len(result.NotedAt) != len("2026-12-04T05:00:00.000000000Z") || time.Since(parsed) > time.Minute {
			t.Fatalf("noted_at not current UTC with nanoseconds: %q (%v)", result.NotedAt, err)
		}
		if result.Published == nil || !*result.Published || result.PublishError != "" {
			t.Fatalf("publish not reported: %+v", result)
		}
		if len(*published) != i+1 {
			t.Fatalf("published %d events", len(*published))
		}
		note := (*published)[i].(pudanats.RunNote)
		want := pudanats.RunNote{NoteID: result.NoteID, RunID: "r", NotedAt: result.NotedAt, Username: "zhao", UserID: "u1", Text: text}
		if note != want {
			t.Fatalf("event %+v, want %+v", note, want)
		}
		validateRunSchema(t, "run-note", note)
		previous = saved
	}
}

func TestRunNoteOnManualRunAndPublishFailure(t *testing.T) {
	store, _ := runProject(t)
	publishRunEvent = func(*natsio.Conn, *db.Store, any) error {
		return errors.New("nats: no servers available for connection")
	}
	out, err := executeRunNote(t, "--run", "manual", "--text", "session summary")
	if err != nil {
		t.Fatalf("a failed publish must not fail the command: %v", err)
	}
	var result noteOutput
	if err := json.Unmarshal([]byte(out), &result); err != nil {
		t.Fatal(err)
	}
	if result.Published == nil || *result.Published || result.PublishError != "nats: no servers available for connection" || !result.Queued {
		t.Fatalf("got %s", out)
	}
	var subject, msgID, payload string
	if err := store.QueryRow("SELECT subject, msg_id, payload FROM outbox").Scan(&subject, &msgID, &payload); err != nil ||
		subject != pudanats.RunNoteSubject || msgID != result.NoteID || !strings.Contains(payload, `"text":"session summary"`) {
		t.Fatalf("outbox %s %s %s %v", subject, msgID, payload, err)
	}
	var notes string
	if err := store.QueryRow("SELECT notes FROM run WHERE run_id='manual'").Scan(&notes); err != nil || !strings.HasSuffix(notes, "] session summary") {
		t.Fatalf("local note not kept: %q %v", notes, err)
	}
}

func TestRunNoteWithoutNATSProfileFailsBeforeWriting(t *testing.T) {
	store, published := runProject(t)
	removeNATSProfile(t)
	out, err := executeRunNote(t, "--run", "manual", "--text", "session summary")
	if err == nil || !strings.Contains(err.Error(), "puda profile add") {
		t.Fatalf("want a profile error, got %v: %s", err, out)
	}
	if n := count(t, store, "SELECT COUNT(*) FROM run WHERE notes IS NOT NULL") + count(t, store, "SELECT COUNT(*) FROM outbox"); n != 0 || len(*published) != 0 {
		t.Fatalf("wrote %d rows, published %v", n, *published)
	}
}

func TestRunNoteRejectsInvalidInput(t *testing.T) {
	store, published := runProject(t)
	for _, args := range [][]string{{}, {"--run", "r"}, {"--text", "x"}, {"--run", "r", "--text", " \n\t\u2003"}, {"--run", "missing", "--text", "x"}, {"--run", "r' OR 1=1 --", "--text", "x"}} {
		if out, err := executeRunNote(t, args...); err == nil {
			t.Fatalf("accepted %q: %s", args, out)
		}
	}
	var count int
	if err := store.QueryRow("SELECT COUNT(*) FROM run WHERE notes IS NOT NULL").Scan(&count); err != nil || count != 0 {
		t.Fatalf("invalid input changed %d runs (%v)", count, err)
	}
	if len(*published) != 0 {
		t.Fatalf("invalid input published %v", *published)
	}
}

func TestManualRunEvents(t *testing.T) {
	store, published := runProject(t)
	if _, err := store.EnsureRun("session", "zhao", "u1"); err != nil {
		t.Fatal(err)
	}
	if _, err := store.ExecSQL(`INSERT INTO command_log(run_id, step_number, payload, command_type) VALUES
		('session', 3, '{}', 'queue'), ('session', 9, '{}', 'immediate')`); err != nil {
		t.Fatal(err)
	}
	result := &runEventResult{}
	_, project, err := pudanats.OpenRunProject()
	if err != nil {
		t.Fatal(err)
	}
	result.record(publishManualRunStart(nil, store, project, "session", "zhao", "u1"))
	endManualRun(nil, store, "session", "zhao", "u1", db.RunAborted, nil, result)
	if len(*published) != 2 || result.Published == nil || !*result.Published {
		t.Fatalf("events %v result %+v", *published, result)
	}
	start := (*published)[0].(pudanats.RunStart)
	if start.RunID != "session" || start.Protocol != nil || start.Steps != nil || start.Username != "zhao" || start.UserID != "u1" ||
		start.Project != (pudanats.RunProject{ProjectID: "proj-1", Name: "Screening"}) {
		t.Fatalf("start %+v", start)
	}
	end := (*published)[1].(pudanats.RunEnd)
	if end.Status != db.RunAborted || end.Error != nil || end.LastStep == nil || *end.LastStep != 3 {
		t.Fatalf("end %+v", end)
	}
	validateRunSchema(t, "run-start", start)
	validateRunSchema(t, "run-end", end)
	var status, endedAt string
	if err := store.QueryRow("SELECT status, ended_at FROM run WHERE run_id='session'").Scan(&status, &endedAt); err != nil || status != db.RunAborted || endedAt != end.EndedAt {
		t.Fatalf("local end %s %s %v", status, endedAt, err)
	}
	if err := store.ReopenRun("session"); err != nil {
		t.Fatal(err)
	}
	if err := store.QueryRow("SELECT status FROM run WHERE run_id='session' AND ended_at IS NULL").Scan(&status); err != nil || status != db.RunRunning {
		t.Fatalf("reopen: %s %v", status, err)
	}

	// The first failure is kept.
	failing := &runEventResult{}
	failing.record(errors.New("first"))
	failing.record(nil)
	if *failing.Published || failing.PublishError != "first" {
		t.Fatalf("%+v", failing)
	}
}

// TestMachineStartPublishesRunStartFirst covers puda machine start: run.start
// on every start, before the run row and the start command; when it fails,
// no row and no command.
func TestMachineStartPublishesRunStartFirst(t *testing.T) {
	url, _, _ := testBroker(t, false)
	store, published := runProject(t)
	useBroker(t, url)
	var sent []string
	send := func(_ *natsio.Conn, machineID, runID, _, _ string, _ int, _ *db.Store) (*puda.NATSMessage, error) {
		var rows int
		_ = store.QueryRow("SELECT COUNT(*) FROM run WHERE run_id = ? AND status = 'running'", runID).Scan(&rows)
		sent = append(sent, fmt.Sprintf("%s:%s published=%d row=%d", machineID, runID, len(*published), rows))
		return nil, nil
	}
	start := func(runID string) (*runEventResult, error) {
		event := &runEventResult{}
		_, err := sendImmediateCommandToMachinesWithEvent([]string{"m1"}, "Start", runID, send, "start", event)
		return event, err
	}

	previous := publishRunEvent
	publishRunEvent = func(*natsio.Conn, *db.Store, any) error { return errors.New("nats: no response from stream") }
	event, err := start("s1")
	publishRunEvent = previous
	if err == nil || !strings.Contains(err.Error(), "no start command was sent") || !strings.Contains(err.Error(), "RUN_EVENTS") || *event.Published {
		t.Fatalf("failed run.start: %v %+v", err, event)
	}
	var rows int
	if err := store.QueryRow("SELECT COUNT(*) FROM run WHERE run_id = 's1'").Scan(&rows); err != nil || rows != 0 || len(sent) != 0 {
		t.Fatalf("failed run.start wrote %d rows, sent %v", rows, sent)
	}

	if event, err := start("s1"); err != nil || !*event.Published {
		t.Fatalf("start: %v %+v", err, event)
	}
	// The existing, ended "manual" row: run.start again, marked running again.
	if err := store.EndRun("manual", db.RunCompleted, pudanats.GetCurrentTimestamp(), nil); err != nil {
		t.Fatal(err)
	}
	if _, err := start("manual"); err != nil {
		t.Fatal(err)
	}
	if _, err := start("manual"); err != nil {
		t.Fatal(err)
	}
	want := "m1:s1 published=1 row=1 m1:manual published=2 row=0 m1:manual published=3 row=1"
	if got := strings.Join(sent, " "); got != want {
		t.Fatalf("sent %q, want %q", got, want)
	}
	for i, event := range *published {
		if start, ok := event.(pudanats.RunStart); !ok || start.RunID != []string{"s1", "manual", "manual"}[i] || start.Protocol != nil {
			t.Fatalf("event %d: %+v", i, event)
		}
	}
	if err := store.QueryRow("SELECT COUNT(*) FROM run WHERE run_id = 'manual' AND status = 'running' AND ended_at IS NULL").Scan(&rows); err != nil || rows != 1 {
		t.Fatalf("manual not running again: %d %v", rows, err)
	}
}

func TestEndConfirmed(t *testing.T) {
	for _, tc := range []struct {
		results []machineCommandResult
		want    bool
	}{
		{[]machineCommandResult{{Status: "ok"}}, true},
		{[]machineCommandResult{{Status: "ok", Data: map[string]any{"already_ended": true}}}, false},
		{[]machineCommandResult{{Status: "error"}, {Status: "ok", Data: map[string]any{"already_ended": true}}}, false},
		{[]machineCommandResult{{Status: "ok", Data: map[string]any{"already_ended": true}}, {Status: "ok"}}, true},
		{nil, false},
	} {
		if got := endConfirmed(tc.results); got != tc.want {
			t.Errorf("endConfirmed(%+v) = %v", tc.results, got)
		}
	}
}

// validateRunSchema validates a CLI-built run event against its §12.2 schema.
func validateRunSchema(t *testing.T, name string, payload any) {
	t.Helper()
	validateEntitySchema(t, name, payload)
}

const outsideProjectError = "run this inside a PUDA project: no puda.config in the current directory (create one with puda init)"

// useBroker points the global config at url.
func useBroker(t *testing.T, url string) {
	t.Helper()
	config := strings.Replace(testGlobalConfigWithProfile, "nats://127.0.0.1:4222", url, 1)
	if err := os.WriteFile(filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "puda", "config.json"), []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
}

// recordingSender records the machines it would send to.
func recordingSender(sent *[]string) immediateCommandSender {
	return func(_ *natsio.Conn, machineID, runID, _, _ string, _ int, _ *db.Store) (*puda.NATSMessage, error) {
		*sent = append(*sent, machineID+":"+runID)
		return nil, nil
	}
}

// TestRunStartingCommandsRequireAProject covers protocol run, machine start
// and machine home outside a PUDA project and without a project row: they fail
// before connecting (the broker is unreachable, so a connection attempt would
// fail differently), publishing or sending anything.
func TestRunStartingCommandsRequireAProject(t *testing.T) {
	store, published := runProject(t)
	useBroker(t, "nats://127.0.0.1:1")
	var sent []string
	start := func() error {
		return runImmediateCommandForMachines(&bytes.Buffer{}, []string{"m1"}, "Start", "s1", recordingSender(&sent), "start", &runEventResult{})
	}

	if _, err := store.ExecSQL("DELETE FROM project"); err != nil {
		t.Fatal(err)
	}
	if err := start(); err == nil || !strings.Contains(err.Error(), `has no project row for project_id "proj-1"`) {
		t.Fatalf("start without a project row: %v", err)
	}
	if err := os.Remove("puda.config"); err != nil {
		t.Fatal(err)
	}
	for name, run := range map[string]func() error{
		"machine start": start,
		"machine home":  func() error { return homeMachines(&bytes.Buffer{}, []string{"m1"}) },
		"protocol run":  func() error { return runProtocol(protocolRunCmd, nil) },
	} {
		if err := run(); err == nil || err.Error() != outsideProjectError {
			t.Errorf("%s: %v", name, err)
		}
	}
	if len(sent) != 0 || len(*published) != 0 {
		t.Fatalf("sent %v, published %v", sent, *published)
	}
}

// TestMachineEndPublishesRunEndOnlyInAProject covers puda machine end: it
// sends end anywhere, and publishes run.end only inside a project.
func TestMachineEndPublishesRunEndOnlyInAProject(t *testing.T) {
	url, _, _ := testBroker(t, false)
	_, published := runProject(t)
	useBroker(t, url)
	end := func() *runEventResult {
		t.Helper()
		var sent []string
		event := &runEventResult{}
		if _, err := sendImmediateCommandToMachinesWithEvent([]string{"m1"}, "End", "r", recordingSender(&sent), "end", event); err != nil || len(sent) != 1 {
			t.Fatalf("end: %v, sent %v", err, sent)
		}
		publishManualRunEnd(nil, "r", event)
		return event
	}

	if event := end(); len(*published) != 1 || event.Published == nil || !*event.Published {
		t.Fatalf("in a project: published %v, result %+v", *published, event)
	}
	if e, ok := (*published)[0].(pudanats.RunEnd); !ok || e.RunID != "r" || e.Status != db.RunCompleted {
		t.Fatalf("run.end %+v", (*published)[0])
	}

	if err := os.Remove("puda.config"); err != nil {
		t.Fatal(err)
	}
	if event := end(); len(*published) != 1 || event.Published != nil {
		t.Fatalf("outside a project: published %v, result %+v", *published, event)
	}
}
