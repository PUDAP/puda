package nats

import (
	"context"
	"encoding/json"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	natsio "github.com/nats-io/nats.go"
)

func machineStateKV(t *testing.T, nc *natsio.Conn) natsio.KeyValue {
	t.Helper()
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	kv, err := js.CreateKeyValue(&natsio.KeyValueConfig{Bucket: kvBucketMachineState, Storage: natsio.MemoryStorage})
	if err != nil {
		t.Fatal(err)
	}
	return kv
}

func putState(t *testing.T, kv natsio.KeyValue, machineID, state string, runID *string) {
	t.Helper()
	value, _ := json.Marshal(map[string]any{"timestamp": GetCurrentTimestamp(), "state": state, "run_id": runID, "last_error": nil})
	sealed, err := SealKV(kvBucketMachineState, machineID, value)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Put(machineID, sealed); err != nil {
		t.Fatal(err)
	}
}

// watchRecords collects WatchRun output.
type watchRecords struct {
	mu      sync.Mutex
	records []RunWatchRecord
}

func (w *watchRecords) emit(record RunWatchRecord) error {
	w.mu.Lock()
	w.records = append(w.records, record)
	w.mu.Unlock()
	return nil
}

func (w *watchRecords) types() []string {
	w.mu.Lock()
	defer w.mu.Unlock()
	var out []string
	for _, record := range w.records {
		out = append(out, record.Type+":"+record.MachineID)
	}
	return out
}

func (w *watchRecords) waitFor(t *testing.T, want string) {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		for _, got := range w.types() {
			if got == want {
				return
			}
		}
	}
	t.Fatalf("no %s record; got %v", want, w.types())
}

func publishSealed(t *testing.T, nc *natsio.Conn, subject string, payload any) {
	t.Helper()
	data, _ := json.Marshal(payload)
	sealed, err := Seal(subject, data)
	if err != nil {
		t.Fatal(err)
	}
	if err := nc.Publish(subject, sealed); err != nil {
		t.Fatal(err)
	}
}

func startWatch(t *testing.T, ctx context.Context, nc *natsio.Conn, runID string, grace time.Duration) (*watchRecords, chan RunWatchResult) {
	t.Helper()
	records := &watchRecords{}
	done := make(chan RunWatchResult, 1)
	go func() {
		result, err := WatchRun(ctx, nc, RunWatchOptions{RunID: runID, PollInterval: 20 * time.Millisecond, EndGrace: grace}, records.emit)
		if err != nil {
			t.Errorf("WatchRun: %v", err)
		}
		done <- result
	}()
	return records, done
}

func waitResult(t *testing.T, done chan RunWatchResult) RunWatchResult {
	t.Helper()
	select {
	case result := <-done:
		return result
	case <-time.After(10 * time.Second):
		t.Fatal("watch did not end")
	}
	return RunWatchResult{}
}

func TestWatchRunFiltersRunAndEndsOnRunEnd(t *testing.T) {
	nc := runEventsBroker(t, true)
	kv := machineStateKV(t, nc)
	runID, other := "run-1", "run-2"
	putState(t, kv, "m1", "busy", &runID)
	putState(t, kv, "m2", "busy", &other)
	putState(t, kv, "m3", "idle", nil)

	records, done := startWatch(t, context.Background(), nc, runID, time.Minute)
	records.waitFor(t, "snapshot:m1")
	command := BuildCommandPayload(puda.CommandRequest{Name: "echo", StepNumber: 2, MachineID: "m1"}, "m1", runID, "u1", "zhao")
	publishSealed(t, nc, "puda.m1.cmd.queue", command)
	publishSealed(t, nc, "puda.m2.cmd.queue", BuildCommandPayload(puda.CommandRequest{Name: "echo", StepNumber: 1, MachineID: "m2"}, "m2", other, "u1", "zhao"))
	response := command
	response.Header.MessageType = puda.MessageTypeResponse
	response.Response = &puda.CommandResponse{Status: puda.StatusSuccess}
	publishSealed(t, nc, "puda.m1.cmd.response.queue", response)
	publishSealed(t, nc, RunNoteSubject, RunNote{NoteID: "n2", RunID: other, Text: "other run"})
	publishSealed(t, nc, RunNoteSubject, RunNote{NoteID: "n1", RunID: runID, Text: "halfway"})
	_ = nc.Publish(RunNoteSubject, []byte("not sealed")) // rejected by Open with a key, skipped
	putState(t, kv, "m1", "idle", &runID)
	records.waitFor(t, "state:m1")
	failure := "step 2 failed"
	publishSealed(t, nc, RunEndSubject, RunEnd{RunID: runID, EndedAt: GetCurrentTimestamp(), Status: db.RunFailed, Error: &failure})
	result := waitResult(t, done)
	if result.Reason != RunWatchEnded || result.Status != db.RunFailed || result.End == nil || *result.End.Error != failure {
		t.Fatalf("result %+v", result)
	}
	// The snapshot comes first and run.end last; the state poll may
	// interleave with the messages, which arrive in publish order.
	got := records.types()
	if strings.Join(got, " ") != "snapshot:m1 command:m1 response:m1 run.note: state:m1 run.end:" &&
		strings.Join(got, " ") != "snapshot:m1 command:m1 response:m1 state:m1 run.note: run.end:" &&
		strings.Join(got, " ") != "snapshot:m1 command:m1 state:m1 response:m1 run.note: run.end:" &&
		strings.Join(got, " ") != "snapshot:m1 state:m1 command:m1 response:m1 run.note: run.end:" {
		t.Fatalf("records %v", got)
	}
	for _, record := range records.records {
		if record.Type == "run.note" && !strings.Contains(string(record.Data), "halfway") {
			t.Fatalf("note %s", record.Data)
		}
	}
}

func TestWatchRunEndsWithoutRunEndWhenMachinesLeave(t *testing.T) {
	nc := runEventsBroker(t, true)
	kv := machineStateKV(t, nc)
	runID := "manual"
	putState(t, kv, "m1", "idle", &runID)
	putState(t, kv, "m2", "idle", &runID)
	records, done := startWatch(t, context.Background(), nc, runID, 200*time.Millisecond)
	records.waitFor(t, "snapshot:m2")
	putState(t, kv, "m1", "idle", nil)
	time.Sleep(400 * time.Millisecond) // m2 still in the run: no exit
	select {
	case result := <-done:
		t.Fatalf("ended while m2 was in the run: %+v", result)
	default:
	}
	putState(t, kv, "m2", "idle", nil)
	if result := waitResult(t, done); result.Reason != RunWatchEndedWithoutEnd {
		t.Fatalf("result %+v", result)
	}
	records.waitFor(t, "state:m2")
}

func TestWatchRunStopsWhenNoMachineIsInTheRun(t *testing.T) {
	nc := runEventsBroker(t, true)
	kv := machineStateKV(t, nc)
	putState(t, kv, "m1", "idle", nil)
	records, done := startWatch(t, context.Background(), nc, "ended-run", 200*time.Millisecond)
	if result := waitResult(t, done); result.Reason != RunWatchNotRunning || len(records.types()) != 0 {
		t.Fatalf("result %+v records %v", result, records.types())
	}
}

func TestWatchRunTimeoutAndInterrupt(t *testing.T) {
	nc := runEventsBroker(t, true) // no MACHINE_STATE bucket: no snapshot
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	records, done := startWatch(t, ctx, nc, "run-1", time.Minute)
	if result := waitResult(t, done); result.Reason != RunWatchTimeout || len(records.types()) != 0 {
		t.Fatalf("result %+v records %v", result, records.types())
	}
	ctx, cancel = context.WithCancel(context.Background())
	_, done = startWatch(t, ctx, nc, "run-1", time.Minute)
	cancel()
	if result := waitResult(t, done); result.Reason != RunWatchInterrupted {
		t.Fatalf("result %+v", result)
	}
}

// TestWatchRunJoinsProtocolRunMidway follows a real protocol run from its
// second step: the snapshot shows the busy machine, then the live steps,
// state changes and run.end completed.
func TestWatchRunJoinsProtocolRunMidway(t *testing.T) {
	nc := runEventsBroker(t, true)
	kv := machineStateKV(t, nc)
	var once sync.Once
	var records *watchRecords
	var done chan RunWatchResult
	edge := startFakeEdge(t, nc, func(request puda.NATSMessage) *puda.CommandResponse {
		runID := *request.Header.RunID
		putState(t, kv, "m1", "busy", &runID)
		once.Do(func() {
			records, done = startWatch(t, context.Background(), nc, runID, time.Minute)
			records.waitFor(t, "snapshot:m1")
		})
		putState(t, kv, "m1", "idle", &runID)
		return successResponse(request)
	})
	protocol := runEventsProtocol()
	if err := RunProtocol(&protocol, nil, nil); err != nil {
		t.Fatal(err)
	}
	putState(t, kv, "m1", "idle", nil) // as the edge does on end
	result := waitResult(t, done)
	if result.Reason != RunWatchEnded || result.Status != db.RunCompleted {
		t.Fatalf("result %+v; edge saw %v", result, edge.log())
	}
	got := strings.Join(records.types(), " ")
	for _, want := range []string{"snapshot:m1", "response:m1", "command:m1", "run.end:"} {
		if !strings.Contains(got, want) {
			t.Fatalf("records %s lack %s", got, want)
		}
	}
	if strings.Contains(got, "run.start") {
		t.Fatalf("run.start was published before the watcher joined: %s", got)
	}
	if !strings.HasSuffix(got, "run.end:") {
		t.Fatalf("run.end is not last: %s", got)
	}
}
