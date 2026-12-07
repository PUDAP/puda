package nats

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

func TestRunProtocolRejectsInvalidStepsBeforeSideEffects(t *testing.T) {
	for _, selector := range []string{"", " ", "0", "5-2", "1-2-3", "1,,3", "two-five"} {
		t.Run(selector, func(t *testing.T) {
			dir := t.TempDir()
			t.Chdir(dir)
			t.Setenv("XDG_CONFIG_HOME", dir)
			if err := os.WriteFile("puda.config", []byte(`{"user":{"user_id":"test","username":"test"},"database":{"path":"puda.db"}}`), 0600); err != nil {
				t.Fatal(err)
			}
			// Missing global config must not mask the selector error. Opening
			// the database would create a file even before a run is inserted.
			err := RunProtocol(&puda.ProtocolFile{}, &selector, nil)
			if err == nil || !strings.Contains(err.Error(), "--steps") {
				t.Errorf("expected selector error before config/network access, got %v", err)
			}
			if _, err := os.Stat("puda.db"); !os.IsNotExist(err) {
				t.Errorf("invalid selector touched database: %v", err)
			}
		})
	}
}

// A run that never published run.start (here: the broker is unreachable) is
// not recorded.
func TestRunProtocolConnectFailureRecordsNothing(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	t.Setenv("XDG_CONFIG_HOME", dir)
	ResetSession()
	t.Cleanup(ResetSession)
	if err := os.MkdirAll(filepath.Join(dir, "puda"), 0700); err != nil {
		t.Fatal(err)
	}
	// An invalid loopback port guarantees failure before any network dispatch.
	global := `{"user":{"user_id":"test","username":"test"},"active_profile":"offline","profiles":{"offline":{"nats_servers":"nats://127.0.0.1:invalid","e2e":false}}}`
	if err := os.WriteFile(filepath.Join(dir, "puda", "config.json"), []byte(global), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile("puda.config", []byte(`{"user":{"user_id":"test","username":"test"},"database":{"path":"puda.db"},"project_id":"proj-1"}`), 0600); err != nil {
		t.Fatal(err)
	}
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	_, err = store.ExecSQL(`INSERT INTO project(project_id,name) VALUES ('proj-1','Screening')`)
	store.Disconnect()
	if err != nil {
		t.Fatal(err)
	}
	steps := "2,4-6"
	err = RunProtocol(&puda.ProtocolFile{ProtocolID: "p"}, &steps, nil)
	if err == nil || !strings.Contains(err.Error(), "failed to connect to NATS") {
		t.Fatalf("expected offline dispatch failure, got %v", err)
	}
	if n := countRows(t, "SELECT (SELECT COUNT(*) FROM run) + (SELECT COUNT(*) FROM protocol)"); n != 0 {
		t.Fatalf("wrote %d run/protocol rows", n)
	}
}
