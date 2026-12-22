package nats

import (
	"fmt"
	"io"
	"log"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/nats-io/nats.go"
)

// SingleRun is the outcome of RunSingleCommand. Response is the edge's answer
// to the command, or to a refused start; nil when none arrived. Ended is false
// when run.start could not be published, so there was no run to end.
type SingleRun struct {
	Response  *puda.NATSMessage
	Ended     bool
	EndErr    error
	EndQueued bool
}

// RunSingleCommand runs request as a run of its own, runID, in project (store
// and project from OpenRunProject): start, the command, end. Like a manual
// start it first publishes run.start (protocol null); when that fails nothing
// is recorded and no machine command is sent. SIGINT/SIGTERM aborts the
// command. However it ends, run.end is recorded and published, or queued in
// the outbox when it cannot be published.
func RunSingleCommand(nc *nats.Conn, js nats.JetStreamContext, dispatcher *ResponseDispatcher, store *db.Store, project RunProject, request puda.CommandRequest, runID, userID, username string) (SingleRun, error) {
	FlushOutbox(js, store)
	if err := PublishRunStart(js, RunStart{RunID: runID, StartedAt: GetCurrentTimestamp(), Username: username, UserID: userID, Project: project}); err != nil {
		return SingleRun{}, fmt.Errorf("no machine command was sent: run.start could not be published to the %s stream (check that it is provisioned, e.g. with infra/nats/jetstream/setup_streams.sh, and that the broker is reachable): %w", RunEventsStream, err)
	}
	progress := &RunProgress{}
	_, err := store.EnsureRun(runID, username, userID)
	if err != nil {
		err = fmt.Errorf("no machine command was sent: failed to record the run: %w", err)
	} else {
		// The caller prints the one result; the protocol runner's progress log
		// would repeat it on stderr.
		logOutput := log.Writer()
		log.SetOutput(io.Discard)
		err = SendQueueCommandsWithProgress(nc, js, dispatcher, []puda.CommandRequest{request}, runID, userID, username, store, nil, progress)
		log.SetOutput(logOutput)
	}

	status, errText := progress.Outcome(err)
	end := RunEnd{RunID: runID, EndedAt: GetCurrentTimestamp(), Username: username, UserID: userID, Status: status, Error: errText, LastStep: progress.LastStep()}
	if dbErr := store.EndRun(runID, status, end.EndedAt, errText); dbErr != nil {
		log.Printf("Warning: %v", dbErr)
	}
	run := SingleRun{Response: progress.Response(), Ended: true}
	if run.EndErr = PublishRunEnd(js, end); run.EndErr != nil {
		run.EndQueued = QueueRunEvent(store, end, run.EndErr)
	}
	return run, err
}
