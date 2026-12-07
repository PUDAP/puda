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
	Args:  cobra.MinimumNArgs(1),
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
	if store != nil {
		if err := store.InsertRun(db.Run{RunID: runID, Username: username, UserID: userID}); err != nil {
			return fmt.Errorf("failed to create run for home command: %w", err)
		}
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
		if endErr := store.EndRun(runID, status, pudanats.GetCurrentTimestamp(), errText); endErr != nil {
			fmt.Fprintf(os.Stderr, "Warning: %v\n", endErr)
		}
	}
	if err != nil {
		return fmt.Errorf("home command failed: %w", err)
	}

	if machineHuman {
		fmt.Fprintf(w, "Home commands sent successfully to %d machine(s)\n", len(machineIDs))
		return nil
	}
	return writeJSON(w, struct {
		Command  string   `json:"command"`
		RunID    string   `json:"run_id"`
		Machines []string `json:"machines"`
		Count    int      `json:"count"`
		Status   string   `json:"status"`
	}{"home", runID, machineIDs, len(machineIDs), "ok"})
}
