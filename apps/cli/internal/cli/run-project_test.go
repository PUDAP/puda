package cli

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	natsio "github.com/nats-io/nats.go"
)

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
	url, _, _ := healthcheckTestBroker(t, false)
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
