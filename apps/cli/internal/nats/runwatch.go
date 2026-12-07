package nats

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
	natsio "github.com/nats-io/nats.go"
)

// RunWatchRecord is one line of puda run watch output.
//
// Type is "snapshot" (a machine in the run when the watcher joined), "state"
// (a machine's MACHINE_STATE changed while it is or was in the run),
// "command" / "response" (a queued command of the run or its response),
// "run.start", "run.note" or "run.end". Data is the decrypted payload: the
// machine state, the NATSMessage, or the run event.
type RunWatchRecord struct {
	Type       string          `json:"type"`
	ReceivedAt string          `json:"received_at"`
	Subject    string          `json:"subject,omitempty"`
	MachineID  string          `json:"machine_id,omitempty"`
	Data       json.RawMessage `json:"data"`
}

// Why WatchRun returned.
const (
	RunWatchEnded           = "run.end"
	RunWatchTimeout         = "timeout"
	RunWatchEndedWithoutEnd = "run ended without run.end"
	RunWatchNotRunning      = "not running"
	RunWatchInterrupted     = "interrupted"
)

// RunWatchResult is how a watch ended. Status and End are set for
// RunWatchEnded.
type RunWatchResult struct {
	Reason string
	Status string
	End    *RunEnd
}

// RunWatchOptions configures WatchRun. Zero durations use the defaults.
type RunWatchOptions struct {
	RunID string
	// PollInterval is how often MACHINE_STATE is read (default 1 s).
	PollInterval time.Duration
	// EndGrace is how long every machine must have left the run before the
	// watch gives up waiting for run.end (default 15 s; protocol run publishes
	// run.end after ending the run on the machines).
	EndGrace time.Duration
}

// RunWatchSubjects are the core NATS subscriptions of WatchRun. They are
// plain subscriptions, not JetStream consumers, so they do not change what
// interest-retention streams keep.
var RunWatchSubjects = []string{"puda.*.cmd.queue", "puda.*.cmd.response.queue", RunStartSubject, RunNoteSubject, RunEndSubject}

// WatchRun follows one run: it subscribes to RunWatchSubjects, emits a
// snapshot of the machines whose MACHINE_STATE run_id is the run, then emits
// the run's commands, responses, run events and machine state changes until
// run.end arrives, every machine that was in the run has left it for
// EndGrace without a run.end, no machine joined the run within EndGrace
// (it already ended or never started), or ctx ends (deadline: timeout; cancel:
// interrupted). Messages that cannot be opened or decoded are skipped.
func WatchRun(ctx context.Context, nc *natsio.Conn, opts RunWatchOptions, emit func(RunWatchRecord) error) (RunWatchResult, error) {
	if opts.RunID == "" {
		return RunWatchResult{}, fmt.Errorf("run ID is required")
	}
	if opts.PollInterval <= 0 {
		opts.PollInterval = time.Second
	}
	if opts.EndGrace <= 0 {
		opts.EndGrace = 15 * time.Second
	}
	msgs := make(chan *natsio.Msg, 4096)
	for _, subject := range RunWatchSubjects {
		sub, err := nc.ChanSubscribe(subject, msgs)
		if err != nil {
			return RunWatchResult{}, fmt.Errorf("failed to subscribe to %s: %w", subject, err)
		}
		defer sub.Unsubscribe()
	}
	if err := nc.Flush(); err != nil {
		return RunWatchResult{}, fmt.Errorf("failed to subscribe: %w", err)
	}

	js, err := nc.JetStream()
	if err != nil {
		return RunWatchResult{}, fmt.Errorf("failed to get JetStream context: %w", err)
	}
	watcher := &runWatcher{runID: opts.RunID, emit: emit, members: map[string]bool{}, inRun: map[string]bool{}, last: map[string][]byte{}}
	if kv, err := js.KeyValue(kvBucketMachineState); err == nil {
		watcher.kv = kv
	}
	if err := watcher.poll(true); err != nil {
		return RunWatchResult{}, err
	}

	ticker := time.NewTicker(opts.PollInterval)
	defer ticker.Stop()
	var leftAt time.Time
	if len(watcher.inRun) == 0 {
		leftAt = time.Now() // grace for a run whose start is still on its way
	}
	for {
		select {
		case <-ctx.Done():
			if errors.Is(ctx.Err(), context.DeadlineExceeded) {
				return RunWatchResult{Reason: RunWatchTimeout}, nil
			}
			return RunWatchResult{Reason: RunWatchInterrupted}, nil
		case msg := <-msgs:
			result, done, err := watcher.handle(msg)
			if err != nil || done {
				return result, err
			}
		case <-ticker.C:
			if err := watcher.poll(false); err != nil {
				return RunWatchResult{}, err
			}
			if len(watcher.inRun) > 0 {
				leftAt = time.Time{}
				continue
			}
			if leftAt.IsZero() {
				leftAt = time.Now()
			} else if time.Since(leftAt) >= opts.EndGrace {
				if len(watcher.members) == 0 {
					return RunWatchResult{Reason: RunWatchNotRunning}, nil
				}
				return RunWatchResult{Reason: RunWatchEndedWithoutEnd}, nil
			}
		}
	}
}

type runWatcher struct {
	runID   string
	emit    func(RunWatchRecord) error
	kv      natsio.KeyValue
	members map[string]bool   // machines whose state ever showed the run
	inRun   map[string]bool   // machines whose latest state shows the run
	last    map[string][]byte // latest state emitted per machine
}

func (w *runWatcher) record(kind, subject, machineID string, data []byte) error {
	return w.emit(RunWatchRecord{Type: kind, ReceivedAt: GetCurrentTimestamp(), Subject: subject, MachineID: machineID, Data: json.RawMessage(data)})
}

// poll reads MACHINE_STATE. The first poll emits a snapshot of the machines
// in the run; later polls emit state changes of machines in or leaving it.
func (w *runWatcher) poll(snapshot bool) error {
	if w.kv == nil {
		return nil
	}
	keys, err := w.kv.Keys()
	if err != nil {
		if errors.Is(err, natsio.ErrNoKeysFound) {
			keys = nil
		} else {
			return nil // transient; the next poll retries
		}
	}
	sort.Strings(keys)
	inRun := map[string]bool{}
	for _, machineID := range keys {
		entry, err := w.kv.Get(machineID)
		if err != nil {
			continue
		}
		plain, err := OpenKV(kvBucketMachineState, machineID, entry.Value())
		if err != nil {
			continue
		}
		var state struct {
			RunID *string `json:"run_id"`
		}
		if json.Unmarshal(plain, &state) != nil {
			continue
		}
		matches := state.RunID != nil && *state.RunID == w.runID
		if matches {
			inRun[machineID] = true
			w.members[machineID] = true
		}
		if !w.members[machineID] || bytes.Equal(w.last[machineID], plain) {
			continue
		}
		w.last[machineID] = plain
		kind := "state"
		if snapshot {
			kind = "snapshot"
		}
		if err := w.record(kind, "$KV."+kvBucketMachineState+"."+machineID, machineID, plain); err != nil {
			return err
		}
	}
	w.inRun = inRun
	return nil
}

func (w *runWatcher) handle(msg *natsio.Msg) (RunWatchResult, bool, error) {
	plain, err := Open(msg.Subject, msg.Data)
	if err != nil {
		return RunWatchResult{}, false, nil
	}
	switch msg.Subject {
	case RunStartSubject, RunNoteSubject, RunEndSubject:
		var event struct {
			RunID string `json:"run_id"`
		}
		if json.Unmarshal(plain, &event) != nil || event.RunID != w.runID {
			return RunWatchResult{}, false, nil
		}
		kind := msg.Subject[len("puda."):]
		if err := w.record(kind, msg.Subject, "", plain); err != nil {
			return RunWatchResult{}, false, err
		}
		if msg.Subject != RunEndSubject {
			return RunWatchResult{}, false, nil
		}
		var end RunEnd
		if err := json.Unmarshal(plain, &end); err != nil {
			return RunWatchResult{}, false, nil
		}
		return RunWatchResult{Reason: RunWatchEnded, Status: end.Status, End: &end}, true, nil
	}
	var message puda.NATSMessage
	if json.Unmarshal(plain, &message) != nil || message.Header.RunID == nil || *message.Header.RunID != w.runID {
		return RunWatchResult{}, false, nil
	}
	kind := "command"
	if message.Header.MessageType == puda.MessageTypeResponse {
		kind = "response"
	}
	return RunWatchResult{}, false, w.record(kind, msg.Subject, message.Header.MachineID, plain)
}
