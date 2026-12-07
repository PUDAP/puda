package nats

import (
	"fmt"
	"log"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/nats-io/nats.go"
)

// HomeRunID is the run puda machine home uses: the manual session's run ID,
// so homing joins a session a UI opened with "machine start --run-id manual".
const HomeRunID = "manual"

// HomeMachines homes machineIDs in run HomeRunID: start, "home" on each
// machine (steps continuing after the highest step logged for the run), end.
// Like a manual start it first publishes run.start (protocol null), every
// time: when that fails nothing is recorded and no machine command is sent.
// Then it creates the run row, or marks an existing one running again. After
// homing it publishes run.end and returns its publish error, queueing the
// run.end in the outbox when that fails (queued). Without a store nothing is
// recorded or published.
func HomeMachines(nc *nats.Conn, js nats.JetStreamContext, dispatcher *ResponseDispatcher, store *db.Store, machineIDs []string, userID, username string) (endErr error, queued bool, err error) {
	runID := HomeRunID
	next := 1
	if store != nil {
		FlushOutbox(js, store)
		if err := PublishRunStart(js, RunStart{RunID: runID, StartedAt: GetCurrentTimestamp(), Username: username, UserID: userID, Project: ProjectForRun(store)}); err != nil {
			return nil, false, fmt.Errorf("no home command was sent: run.start could not be published to the %s stream (check that it is provisioned, e.g. with infra/nats/jetstream/setup_streams.sh, and that the broker is reachable): %w", RunEventsStream, err)
		}
		created, err := store.EnsureRun(runID, username, userID)
		if err != nil {
			return nil, false, fmt.Errorf("failed to create run for home command: %w", err)
		}
		if !created {
			_ = store.ReopenRun(runID)
		}
		if n, err := store.NextStepNumber(runID); err == nil && n > 1 {
			next = n
		}
	}

	requests := make([]puda.CommandRequest, 0, len(machineIDs))
	for i, machineID := range machineIDs {
		requests = append(requests, puda.CommandRequest{Name: "home", Params: map[string]any{}, StepNumber: next + i, MachineID: machineID})
	}
	progress := &RunProgress{}
	err = SendQueueCommandsWithProgress(nc, js, dispatcher, requests, runID, userID, username, store, nil, progress)
	if store == nil {
		return nil, false, err
	}
	status, errText := progress.Outcome(err)
	end := RunEnd{RunID: runID, EndedAt: GetCurrentTimestamp(), Username: username, UserID: userID, Status: status, Error: errText, LastStep: progress.LastStep()}
	if dbErr := store.EndRun(runID, status, end.EndedAt, errText); dbErr != nil {
		log.Printf("Warning: %v", dbErr)
	}
	if endErr = PublishRunEnd(js, end); endErr != nil {
		queued = QueueRunEvent(store, end, endErr)
	}
	return endErr, queued, err
}
