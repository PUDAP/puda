package cli

import (
	"fmt"
	"io"
	"sync"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/spf13/cobra"
)

var machineEstopCmd = &cobra.Command{
	Use:   "estop <machine_ids>",
	Short: "Emergency stop machine(s) immediately",
	Long: `Send the estop immediate command to machine(s) and report results as JSON.
Machine IDs can be comma-separated, e.g. puda machine estop biologic,first

Use this when a machine must stop now. It never asks for confirmation and does
not ping first: estop is sent to every machine in parallel. On each edge it:
  - runs the driver's estop hook on its own thread, even while a queued
    command is executing (the driver stops the hardware);
  - cancels the running queued command and ends the active run;
  - latches the machine in state "estopped": queued commands, start and resume
    are rejected until "puda machine reset <machine_id>" succeeds.

A result is "ok" when the driver estop returned successfully, or, with
"hardware_stop": false in its data, when the driver has no estop hook: new
commands are blocked, but nothing stopped the hardware and a running command
finishes. Use the machine's physical stop then.

An error result carries the edge's "code" (below). Errors mean the hardware
stop may not have happened; check the machine physically:
  - ESTOP_NOT_SUPPORTED: an edge on an older SDK whose driver has no estop
    hook; same as "hardware_stop": false.
  - Unknown immediate command: the edge SDK predates estop (needs SDK 0.0.23+).
  - no responders: machine offline: nothing is listening for that machine,
    so the estop was not delivered and no hardware action happened.
  - no reply within ...; outcome unknown: the estop may have run; it is safe
    to send estop again.
Use --human for a text summary.`,
	Args: cobra.MinimumNArgs(1),
	RunE: func(cmd *cobra.Command, args []string) error {
		return runEstopForMachines(cmd.OutOrStdout(), parseMachineIDs(args), pudanats.SendEstopCommand)
	},
}

func init() {
	machineCmd.AddCommand(machineEstopCmd)
}

// runEstopForMachines sends estop to all machines concurrently, without a ping,
// and reports one result per machine in argument order.
func runEstopForMachines(w io.Writer, machineIDs []string, send immediateCommandSender) error {
	if len(machineIDs) == 0 {
		return fmt.Errorf("at least one machine ID is required")
	}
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

	results := make([]machineCommandResult, len(machineIDs))
	var wg sync.WaitGroup
	for i, machineID := range machineIDs {
		wg.Add(1)
		go func(i int, machineID string) {
			defer wg.Done()
			response, err := send(nc, machineID, "", userID, username, immediateCommandTimeoutSeconds, store)
			if err == nil {
				err = immediateCommandResponseError(response)
			}
			results[i] = edgeCommandResult(machineID, response, err)
		}(i, machineID)
	}
	wg.Wait()

	if err := writeMachineCommandResults(w, "estop", "", "sent", results, machineHuman); err != nil {
		return err
	}
	failed := 0
	for _, result := range results {
		if result.Status != "ok" {
			failed++
		} else if machineHuman && result.Data["hardware_stop"] == false {
			fmt.Fprintf(w, "%s: no hardware stop was sent (the driver has no estop hook); use the physical stop\n", result.MachineID)
		}
	}
	if failed > 0 {
		return immediateCommandFailure("estop", failed)
	}
	return nil
}
