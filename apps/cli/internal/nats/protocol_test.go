package nats

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

// Only an explicit success lets a protocol continue; anything else fails closed.
func TestResponsesFailClosed(t *testing.T) {
	for _, tc := range []struct {
		name     string
		response *puda.NATSMessage
	}{
		{"nil message", nil},
		{"nil response", &puda.NATSMessage{}},
		{"empty status", &puda.NATSMessage{Response: &puda.CommandResponse{}}},
		{"unknown status", &puda.NATSMessage{Response: &puda.CommandResponse{Status: "unknown"}}},
		{"error status", &puda.NATSMessage{Response: &puda.CommandResponse{Status: puda.StatusError}}},
	} {
		if err := requireSuccessfulLifecycleResponse("START", tc.response); err == nil {
			t.Errorf("lifecycle accepted %s", tc.name)
		}
		if tc.response != nil && tc.response.Response != nil {
			if err := requireSuccessfulQueueResponse(tc.response); err == nil {
				t.Errorf("queue accepted %s", tc.name)
			}
		}
	}
	success := &puda.NATSMessage{Response: &puda.CommandResponse{Status: puda.StatusSuccess}}
	if requireSuccessfulLifecycleResponse("END", success) != nil || requireSuccessfulQueueResponse(success) != nil {
		t.Fatal("success rejected")
	}
}

// An abort cannot complete while a queue publish is in flight, and nothing is
// published once the abort has taken the interlock.
func TestPublishQueueCommandInterlocksCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	var interlock sync.Mutex
	publishEntered := make(chan struct{})
	releasePublish := make(chan struct{})
	published := make(chan error, 1)
	go func() {
		published <- publishQueueCommandWithCancellation(ctx, &interlock, func() error {
			close(publishEntered)
			<-releasePublish
			return nil
		})
	}()
	<-publishEntered

	cancelled := make(chan struct{})
	cancelAttempted := make(chan struct{})
	go func() {
		close(cancelAttempted)
		interlock.Lock()
		cancel()
		interlock.Unlock()
		close(cancelled)
	}()
	<-cancelAttempted
	select {
	case <-cancelled:
		t.Fatal("cancellation completed while publication was in progress")
	default:
	}
	close(releasePublish)
	if err := <-published; err != nil {
		t.Fatal(err)
	}
	<-cancelled

	ctx, cancel = context.WithCancel(context.Background())
	interlock.Lock()
	cancel()
	interlock.Unlock()
	called := false
	err := publishQueueCommandWithCancellation(ctx, &interlock, func() error {
		called = true
		return nil
	})
	if !errors.Is(err, context.Canceled) || called {
		t.Fatalf("after cancellation: error = %v, publish called = %v", err, called)
	}
}

// A start is never published after an interlocked abort, and the interlock is
// released once it has been published.
func TestPublishStartInterlocksCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	var interlock sync.Mutex
	interlock.Lock()
	cancel()
	interlock.Unlock()
	attempted := false
	published := false

	err := publishStartCommandWithCancellation(ctx, &interlock, func() {
		attempted = true
	}, func() error {
		published = true
		return nil
	})

	if !errors.Is(err, context.Canceled) || attempted || published {
		t.Fatalf("error = %v, attempted = %v, published = %v", err, attempted, published)
	}

	if err := publishStartCommandWithCancellation(context.Background(), &interlock, nil, func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	if !interlock.TryLock() {
		t.Fatal("publication interlock remained held after publish returned")
	}
	interlock.Unlock()
}

// Every machine whose start was published is ended exactly once on abort, even
// when its start response is lost and cleanup runs concurrently.
func TestStartedMachineCleanupEndsEachMachineOnce(t *testing.T) {
	var mutex sync.Mutex
	ended := make(map[string]int)
	cleanup := newStartedMachineCleanup(func(machineIDs []string) error {
		mutex.Lock()
		defer mutex.Unlock()
		for _, machineID := range machineIDs {
			ended[machineID]++
		}
		return nil
	})
	// machine-1's start is published but no response is observed.
	if err := publishStartCommandWithCancellation(context.Background(), &sync.Mutex{}, func() {
		cleanup.markStarted("machine-1")
	}, func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	cleanup.markStarted("machine-2")

	var wait sync.WaitGroup
	for range 8 {
		wait.Add(1)
		go func() {
			defer wait.Done()
			if err := cleanup.end(); err != nil {
				t.Errorf("cleanup failed: %v", err)
			}
		}()
	}
	wait.Wait()
	if ended["machine-1"] != 1 || ended["machine-2"] != 1 || len(ended) != 2 {
		t.Fatalf("end counts = %v", ended)
	}
}

// Cleanup failures are aggregated across machines and reported to every
// caller without ending twice.
func TestStartedMachineCleanupErrors(t *testing.T) {
	first := errors.New("first END failed")
	second := errors.New("second END failed")
	err := endMachines([]string{"machine-1", "machine-2"}, func(machineID string) error {
		if machineID == "machine-1" {
			return first
		}
		return second
	})

	if !errors.Is(err, first) || !errors.Is(err, second) {
		t.Fatalf("error = %v, want both END failures", err)
	}

	want := errors.New("END failed")
	calls := 0
	cleanup := newStartedMachineCleanup(func([]string) error {
		calls++
		return want
	})
	cleanup.markStarted("machine-1")
	if firstErr, secondErr := cleanup.end(), cleanup.end(); calls != 1 || !errors.Is(firstErr, want) || !errors.Is(secondErr, want) {
		t.Fatalf("calls = %d, first = %v, second = %v", calls, firstErr, secondErr)
	}
}

// The confirmation gate runs before a step's batch, can stop it, may be nil,
// and is never consulted after cancellation.
func TestRequestStepConfirmation(t *testing.T) {
	commands := []puda.CommandRequest{{StepNumber: 3, MachineID: "machine", Name: "move"}}
	rejected := errors.New("not confirmed")
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	for _, tc := range []struct {
		name    string
		ctx     context.Context
		result  error
		nilGate bool
		want    error
		called  bool
	}{
		{"confirmed", context.Background(), nil, false, nil, true},
		{"rejected", context.Background(), rejected, false, rejected, true},
		{"no gate", context.Background(), nil, true, nil, false},
		{"cancelled", cancelled, nil, false, context.Canceled, false},
	} {
		called := false
		gate := func(_ context.Context, step int, got []puda.CommandRequest) error {
			called = true
			if step != 3 || len(got) != 1 || got[0].Name != "move" {
				t.Errorf("%s: step=%d commands=%+v", tc.name, step, got)
			}
			return tc.result
		}
		if tc.nilGate {
			gate = nil
		}
		if err := requestStepConfirmation(tc.ctx, 3, commands, gate); !errors.Is(err, tc.want) || (err == nil) != (tc.want == nil) || called != tc.called {
			t.Errorf("%s: error = %v, called = %v", tc.name, err, called)
		}
	}
}

func TestExecuteWaitCommandStopsOnCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	err := executeWaitCommand(ctx, puda.CommandRequest{
		Name:       puda.WaitCommandName,
		StepNumber: 1,
		Params:     map[string]interface{}{"seconds": float64(60)},
	})
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("error = %v, want context canceled", err)
	}
}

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
