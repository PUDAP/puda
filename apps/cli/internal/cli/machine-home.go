package cli

import (
	"fmt"
	"io"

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

Run it inside a PUDA project (a directory with puda.config): SQLite mirrors
every run event the CLI sends, so a run needs a local project database and a
real project in run.start.

The run is recorded and published like a manual start (Edge Protocol
§12.2): home first publishes puda.run.start ("protocol": null)
and waits for the broker, every time (the broker and loggers drop repeats of
"manual"); only then does it record the "manual" run (or mark the existing one
running again) and send machine commands. After homing (done, failed or
interrupted) home records the end and publishes puda.run.end (completed,
failed or aborted).

Prints JSON with command, run_id ("manual"), machines, count and status;
"published" and "publish_error" describe the run.end only. A run.end that
cannot be published is not fatal: it is stored in the project outbox
("queued": true) and a later puda command publishes it.

Errors (non-zero exit):
  run this inside a PUDA project: no puda.config in the current directory
                      Nothing was sent or published. cd to the project (or
                      create one with "puda init"), then rerun. A project
                      database without a project row fails the same way.
  no home command was sent: run.start could not be published to the
  RUN_EVENTS stream   The broker is unreachable or the stream is missing;
                      nothing was recorded. Check "puda healthcheck" and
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

	// A run requires a PUDA project (see pudanats.OpenRunProject): fail
	// before connecting or sending anything.
	store, project, err := pudanats.OpenRunProject()
	if err != nil {
		return err
	}
	defer store.Disconnect()

	nc, err := connectMachineNATS()
	if err != nil {
		return err
	}
	defer nc.Close()

	js, err := nc.JetStream()
	if err != nil {
		return fmt.Errorf("failed to get JetStream context: %w", err)
	}

	dispatcher := pudanats.NewResponseDispatcher(js, userID)
	if err := dispatcher.Start(); err != nil {
		return fmt.Errorf("failed to start response dispatcher: %w", err)
	}
	defer dispatcher.Close()

	endErr, queued, err := pudanats.HomeMachines(nc, js, dispatcher, store, project, machineIDs, userID, username)
	if err != nil {
		return fmt.Errorf("home command failed: %w", err)
	}

	event := &runEventResult{Queued: queued}
	event.record(endErr)
	if machineHuman {
		fmt.Fprintf(w, "Home commands sent successfully to %d machine(s)\n", len(machineIDs))
		if !*event.Published {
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
