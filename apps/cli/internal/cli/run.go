package cli

import (
	"fmt"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	natsio "github.com/nats-io/nats.go"
	"github.com/spf13/cobra"
)

// runCmd is the parent command for working with runs that exist already.
var runCmd = &cobra.Command{
	Use:   "run",
	Short: "Notes on runs and following runs in progress",
	Long: `Work with runs that were started by "puda protocol run", "puda machine start"
or "puda machine home".

Subcommands:
  note  - Append a note to a run in the project database and publish it
  watch - Follow a run in progress from any host, until it ends

Runs, their protocols, notes and ends are published on the RUN_EVENTS stream
(puda.run.start, puda.run.note, puda.run.end; Edge Protocol §12.2), so a
logger can store them centrally and "puda run watch" can follow them.

For help on subcommands, add --help after: "puda run watch --help"`,
}

func init() {
	runCmd.AddCommand(runNoteCmd, runWatchCmd)
}

// publishRunEvent publishes one run event (pudanats.RunStart, RunNote or
// RunEnd) through JetStream on nc, or on a new connection when nc is nil.
// Tests replace it.
var publishRunEvent = func(nc *natsio.Conn, event any) error {
	if nc == nil {
		conn, err := connectNATS()
		if err != nil {
			return err
		}
		defer conn.Close()
		nc = conn
	}
	js, err := nc.JetStream()
	if err != nil {
		return fmt.Errorf("failed to create JetStream context: %w", err)
	}
	switch event := event.(type) {
	case pudanats.RunStart:
		return pudanats.PublishRunStart(js, event)
	case pudanats.RunNote:
		return pudanats.PublishRunNote(js, event)
	case pudanats.RunEnd:
		return pudanats.PublishRunEnd(js, event)
	default:
		return fmt.Errorf("unknown run event %T", event)
	}
}

// runEventResult reports a run event publish in a command's JSON result:
// "published" is absent when the command published nothing.
type runEventResult struct {
	Published    *bool  `json:"published,omitempty"`
	PublishError string `json:"publish_error,omitempty"`
}

func (r *runEventResult) record(err error) {
	if r == nil {
		return
	}
	ok := err == nil
	if r.Published != nil && !*r.Published {
		return // keep the first failure
	}
	r.Published = &ok
	if err != nil {
		r.PublishError = err.Error()
	}
}

// publishManualRunStart publishes run.start (protocol null) for a manual run
// whose row was just created in store.
func publishManualRunStart(nc *natsio.Conn, store *db.Store, runID, username, userID string, result *runEventResult) {
	result.record(publishRunEvent(nc, pudanats.RunStart{
		RunID:     runID,
		StartedAt: pudanats.GetCurrentTimestamp(),
		Username:  username,
		UserID:    userID,
		Project:   pudanats.ProjectForRun(store),
	}))
}

// endManualRun records the end of a manual run in store (when the run is
// there) and publishes run.end. last_step is the highest step logged for the
// run in this project, nil without one.
func endManualRun(nc *natsio.Conn, store *db.Store, runID, username, userID, status string, errText *string, result *runEventResult) {
	end := pudanats.RunEnd{RunID: runID, EndedAt: pudanats.GetCurrentTimestamp(), Username: username, UserID: userID, Status: status, Error: errText}
	if store != nil {
		if last, err := store.LastQueuedStep(runID); err == nil {
			end.LastStep = last
		}
		_ = store.EndRun(runID, status, end.EndedAt, errText) // the run may not be in this project
	}
	result.record(publishRunEvent(nc, end))
}
