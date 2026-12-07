package cli

import (
	"fmt"
	"io"
	"os"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/google/uuid"
	"github.com/spf13/cobra"
)

var machineHomeCmd = &cobra.Command{
	Use:   "home <machine_id> [machine_id...]",
	Short: "Home machine(s)",
	Long: `Home machine(s) in a new run: start a run with a random UUIDv4 run ID on
each machine, queue "home" (step 1, 2, ... in argument order), and end the run.
SIGINT/SIGTERM aborts and ends the run on the started machines.

The run is recorded in the project database and published like a protocol run
without a protocol (Edge Protocol §12.2): puda.run.start ("protocol": null)
before the first command, puda.run.end (completed, failed or aborted) after.
Prints JSON with command, run_id, machines, count and status; "published" is
true when the broker accepted both events, false with "publish_error"
otherwise. A failed publish is reported, not fatal; an unpublished run.end is
stored in the project outbox ("queued": true) for a later puda command to
publish, a run.start never is.

Errors: a machine that is offline or fails to home fails the command (non-zero
exit); check it with "puda machine state <machine_id>" and "puda machine info".

Example:
  puda machine home first
  puda machine home first,biologic --human`,
	Args: cobra.MinimumNArgs(1),
	RunE: func(cmd *cobra.Command, args []string) error {
		return homeMachines(cmd.OutOrStdout(), args)
	},
}

func init() {
	machineCmd.AddCommand(machineHomeCmd)
}

func homeMachines(w io.Writer, machineIDs []string) error {
	globalConfig, err := puda.LoadGlobalConfig()
	if err != nil {
		return fmt.Errorf("failed to load global config: %w", err)
	}
	userID := globalConfig.User.UserID
	username := globalConfig.User.Username

	nc, err := connectMachineNATS()
	if err != nil {
		return err
	}
	defer nc.Close()

	store, err := db.Connect()
	if err != nil {
		store = nil
	} else {
		defer store.Disconnect()
	}

	js, err := nc.JetStream()
	if err != nil {
		return fmt.Errorf("failed to get JetStream context: %w", err)
	}

	dispatcher := pudanats.NewResponseDispatcher(js, userID)
	if err := dispatcher.Start(); err != nil {
		return fmt.Errorf("failed to start response dispatcher: %w", err)
	}
	defer dispatcher.Close()

	runID := uuid.New().String()
	event := &runEventResult{}
	if store != nil {
		if err := store.InsertRun(db.Run{RunID: runID, Username: username, UserID: userID}); err != nil {
			return fmt.Errorf("failed to create run for home command: %w", err)
		}
		publishManualRunStart(nc, store, runID, username, userID, event)
	}

	requests := make([]puda.CommandRequest, 0, len(machineIDs))
	for i, machineID := range machineIDs {
		requests = append(requests, puda.CommandRequest{
			Name:       "home",
			Params:     make(map[string]interface{}),
			StepNumber: i + 1,
			MachineID:  machineID,
		})
	}

	progress := &pudanats.RunProgress{}
	err = pudanats.SendQueueCommandsWithProgress(nc, js, dispatcher, requests, runID, userID, username, store, nil, progress)
	if store != nil {
		status, errText := progress.Outcome(err)
		end := pudanats.RunEnd{RunID: runID, EndedAt: pudanats.GetCurrentTimestamp(), Username: username, UserID: userID,
			Status: status, Error: errText, LastStep: progress.LastStep()}
		if endErr := store.EndRun(runID, status, end.EndedAt, errText); endErr != nil {
			fmt.Fprintf(os.Stderr, "Warning: %v\n", endErr)
		}
		event.publish(nc, store, end)
	}
	if err != nil {
		return fmt.Errorf("home command failed: %w", err)
	}

	if event.Published == nil {
		event = nil
	}
	if machineHuman {
		fmt.Fprintf(w, "Home commands sent successfully to %d machine(s)\n", len(machineIDs))
		if event != nil && !*event.Published {
			fmt.Fprintf(w, "Run event not published: %s\n", event.PublishError)
			if event.Queued {
				fmt.Fprintln(w, "Run event queued; a later puda command publishes it")
			}
		}
		return nil
	}
	return writeJSON(w, struct {
		Command  string   `json:"command"`
		RunID    string   `json:"run_id"`
		Machines []string `json:"machines"`
		Count    int      `json:"count"`
		Status   string   `json:"status"`
		*runEventResult
	}{"home", runID, machineIDs, len(machineIDs), "ok", event})
}
