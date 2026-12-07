package cli

import (
	"fmt"
	"io"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/spf13/cobra"
)

var machineHomeCmd = &cobra.Command{
	Use:   "home <machine_id> [machine_id...]",
	Short: "Home machine(s)",
	Long: `Home machine(s) in the run "manual", the run ID of manual sessions: start
the run on each machine, queue "home" (one step per machine, in argument
order, numbered after the highest step already logged for "manual"), and end
the run. If a manual session is open on a machine (e.g. a UI ran "puda
machine start <id> --run-id manual"), home joins it (start answers
already_started) and its end ends that session. SIGINT/SIGTERM aborts and
ends the run on the started machines.

In a project, the run is recorded and published like a manual start
(Edge Protocol §12.2): when the "manual" run row does not exist yet, home
creates it and publishes puda.run.start ("protocol": null) and waits for the
broker before sending any machine command; when the row exists, it is marked
running again and no run.start is published. After homing (done, failed or
interrupted) home records the end and publishes puda.run.end (completed,
failed or aborted). Outside a project nothing is recorded or published.

Prints JSON with command, run_id ("manual"), machines, count and status;
"published" and "publish_error" describe the run.end only. A run.end that
cannot be published is not fatal: it is stored in the project outbox
("queued": true) and a later puda command publishes it.

Errors (non-zero exit):
  no home command was sent: run.start could not be published to the
  RUN_EVENTS stream   The broker is unreachable or the stream is missing; the
                      run row is marked failed. Check "puda healthcheck" and
                      "nats stream info RUN_EVENTS" (provision it with
                      infra/nats/jetstream/setup_streams.sh), then rerun.
  A machine that is offline or fails to home fails the command; check it with
  "puda machine state <machine_id>" and "puda machine info".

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

	endErr, queued, err := pudanats.HomeMachines(nc, js, dispatcher, store, machineIDs, userID, username)
	if err != nil {
		return fmt.Errorf("home command failed: %w", err)
	}

	var event *runEventResult
	if store != nil {
		event = &runEventResult{Queued: queued}
		event.record(endErr)
	}
	if machineHuman {
		fmt.Fprintf(w, "Home commands sent successfully to %d machine(s)\n", len(machineIDs))
		if event != nil && !*event.Published {
			fmt.Fprintf(w, "run.end not published: %s\n", event.PublishError)
			if event.Queued {
				fmt.Fprintln(w, "run.end queued; a later puda command publishes it")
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
	}{"home", pudanats.HomeRunID, machineIDs, len(machineIDs), "ok", event})
}
