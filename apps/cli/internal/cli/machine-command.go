package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/google/uuid"
	"github.com/nats-io/nats.go"
	"github.com/spf13/cobra"
)

const immediateCommandTimeoutSeconds = 5

var errMachineOffline = errors.New("offline or does not exist")

var machineStartRunID string
var machineEndRunID string
var machineEndAbort bool
var machineRunID string
var machineRunParams string
var machineRunKwargs string

var machinePauseCmd = newImmediateMachineCommand(immediateMachineCommandConfig{
	name:   "pause",
	short:  "Pause machine(s)",
	label:  "Pause",
	sender: pudanats.SendPauseCommand,
})

var machineResumeCmd = newImmediateMachineCommand(immediateMachineCommandConfig{
	name:   "resume",
	short:  "Resume machine(s)",
	label:  "Resume",
	sender: pudanats.SendResumeCommand,
})

var machineResetCmd = newImmediateMachineCommand(immediateMachineCommandConfig{
	name:   "reset",
	short:  "Reset machine(s)",
	label:  "Reset",
	sender: pudanats.SendResetCommand,
})

var machineStartCmd = newImmediateMachineCommand(immediateMachineCommandConfig{
	name:      "start",
	short:     "Start a run on machine(s)",
	label:     "Start",
	sender:    pudanats.SendStartCommand,
	runIDFlag: &machineStartRunID,
	runEvent:  "start",
	long: `Run it inside a PUDA project (a directory with puda.config): SQLite mirrors
every run event the CLI sends, so a run needs a local project database and a
real project in run.start.

Every start first publishes puda.run.start with "protocol": null
(Edge Protocol §12.2), also for a run ID used before such as "manual": the
broker and loggers drop the repeats. Only then is the run recorded in the
project database (an existing run is marked running again) and start sent.
The JSON result has "published": true.

Errors (non-zero exit):
  run this inside a PUDA project: no puda.config in the current directory
                      Nothing was sent or published. cd to the project (or
                      create one with "puda init"), then rerun. A project
                      database without a project row fails the same way.
  no start command was sent: run.start could not be published to the
  RUN_EVENTS stream   The broker is unreachable or the stream is missing;
                      nothing was recorded and no machine got start (the
                      JSON has "published": false and "publish_error"). Check
                      "puda healthcheck" and "nats stream info RUN_EVENTS"
                      (provision it with infra/nats/jetstream/setup_streams.sh),
                      then rerun. A run.start is never queued for later.`,
	example: `  puda machine start first --run-id manual
  puda machine start biologic,first --run-id manual`,
})

var machineEndCmd = newImmediateMachineCommand(immediateMachineCommandConfig{
	name:  "end",
	short: "End a run on machine(s)",
	long: `--run-id is required. Without it nothing is sent and the error names each
machine's active run.

end is refused with EXECUTION_LOCKED while a queued command of the run
is running; data.running names it and data.queued counts the commands behind
it. Wait and end again, or use --abort to end the run at once: the edge starts
the driver abort (data.driver_abort) and answers the running command
COMMAND_CANCELLED when its driver call returns; until then the machine stays
busy and runs nothing else. --abort is a soft stop; use estop for hazards.
Ending a run that already ended succeeds with data.already_ended, so repeating
end is safe. RUN_ID_MISMATCH means the run is not active on that machine and
it has no record of it ending (never started there, or the edge restarted).

When at least one edge confirms the end (not data.already_ended), end records
it in the project database and publishes puda.run.end (Edge Protocol §12.2)
with status "aborted" for --abort, else "completed". The JSON result then has
"published" and "publish_error"; a failed publish is reported, not fatal, and
the run.end is stored in the project outbox ("queued": true) for a later puda
command to publish.

end works anywhere, so a machine can always be freed. Outside a PUDA project
it only sends end: no run.end is published (run events are only sent where the
project database mirrors them) and the JSON has no "published".`,
	example: `  puda machine end first --run-id <run_id>
  puda machine end biologic,first --run-id manual
  puda machine end first --run-id <run_id> --abort`,
	label:     "End",
	sender:    sendEndCommand,
	runIDFlag: &machineEndRunID,
	runEvent:  "end",
})

var machineRunCmd = &cobra.Command{
	Use:   "run <machine_id> <command_name> [params_json]",
	Short: "Run a single machine command",
	Long: `Run one command on a machine and print its result.

Without --run-id the command is a run of its own: it starts a run with a new
UUIDv4 run ID, runs the command and ends the run. If another run is active on
the machine, the start is refused and the command is not sent. Run it inside a
PUDA project (a directory with puda.config), which records the run; run.start
and run.end are published like those of "puda machine start" and "end", and
"published", "publish_error" and "queued" in the result describe the run.end.
SIGINT/SIGTERM aborts the command and ends the run.

With --run-id the command joins that run, which "puda machine start" must have
started, and leaves it open; no START or END is sent. The step number is picked
automatically: one more than the highest step logged for the run in this
project (1 without a project). Replies are matched to each command by its
command_id, so commands of one run can be queued at the same time from
different processes.

Pass command parameters as a JSON object, either as the optional argument or
with --params. Use --kwargs for protocol kwargs when required.
Commands with safety.confirm=true prompt unless --yes/-y is set.
Results are a JSON object by default; use --human for a text summary. Each
result carries the edge's response "code" on errors (for example
RUN_ID_MISMATCH: the run is not active, the message says why; COMMAND_CANCELLED:
the command was stopped or skipped and did not complete) and the command's
return value in "data".

Examples:
  puda machine run first home
  puda machine run first move_electrode '{"deck_slot":"A2","well_name":"A1"}'
  puda machine run biologic CV --params '{"voltage_min":-0.1,"voltage_max":0.1,"cycles":1}' --kwargs '{"channels":[0]}'
  puda machine run first home --run-id manual`,
	Args: cobra.RangeArgs(2, 3),
	RunE: func(cmd *cobra.Command, args []string) error {
		paramsJSON := machineRunParams
		if len(args) == 3 {
			if strings.TrimSpace(paramsJSON) != "" {
				return fmt.Errorf("provide parameters as either [params_json] or --params, not both")
			}
			paramsJSON = args[2]
		}

		params, err := parseMachineRunObject("params", paramsJSON)
		if err != nil {
			return err
		}
		kwargs, err := parseMachineRunObject("kwargs", machineRunKwargs)
		if err != nil {
			return err
		}

		return runSingleMachineCommand(cmd, args[0], args[1], params, kwargs, machineRunID)
	},
}

// machineHomeCmd only points to its replacement: without it "machine home"
// would print the machine help and exit 0.
var machineHomeCmd = &cobra.Command{
	Use:    "home",
	Hidden: true,
	RunE: func(cmd *cobra.Command, args []string) error {
		return errors.New("puda machine home was removed: use puda machine run <machine_id> home, once per machine")
	},
}

func init() {
	machineStartCmd.Flags().StringVar(&machineStartRunID, "run-id", "", "Run ID (default: random UUIDv4)")
	machineEndCmd.Flags().StringVar(&machineEndRunID, "run-id", "", "Run ID to end (required)")
	machineEndCmd.Flags().BoolVar(&machineEndAbort, "abort", false, "Stop the running command instead of refusing")
	machineRunCmd.Flags().StringVar(&machineRunID, "run-id", "", "Run to join (default: start and end a run for this command)")
	machineRunCmd.Flags().StringVar(&machineRunParams, "params", "", "Command parameters as a JSON object")
	machineRunCmd.Flags().StringVar(&machineRunKwargs, "kwargs", "", "Command keyword arguments as a JSON object")
	machineCmd.AddCommand(machinePauseCmd)
	machineCmd.AddCommand(machineResumeCmd)
	machineCmd.AddCommand(machineResetCmd)
	machineCmd.AddCommand(machineStartCmd)
	machineCmd.AddCommand(machineEndCmd)
	machineCmd.AddCommand(machineRunCmd)
	machineCmd.AddCommand(machineHomeCmd)
}

func resolveRunID(runID string) string {
	if runID != "" {
		return runID
	}
	return uuid.New().String()
}

func catalogCommandSafety(catalog pudanats.MachineCommands, name string) *puda.CommandSafety {
	for _, entry := range catalog.Catalog {
		if entry.Name != name || entry.Safety == nil || entry.Safety.Confirm == nil {
			continue
		}
		return &puda.CommandSafety{
			Summary:       entry.Safety.Summary,
			Hazards:       entry.Safety.Hazards,
			Requires:      optionalStringValue(entry.Safety.Requires),
			ForbiddenWhen: optionalStringValue(entry.Safety.ForbiddenWhen),
			Confirm:       *entry.Safety.Confirm,
		}
	}
	return nil
}

func confirmMachineCommand(cmd *cobra.Command, request puda.CommandRequest) error {
	confirmation := safetyConfirmation(cmd, machineYes)
	if confirmation == nil {
		return nil
	}
	return confirmation(cmd.Context(), request.StepNumber, []puda.CommandRequest{request})
}

func sendEndCommand(
	nc *nats.Conn,
	machineID, runID, userID, username string,
	timeoutSeconds int,
	store *db.Store,
) (*puda.NATSMessage, error) {
	return pudanats.SendEndCommand(nc, machineID, runID, userID, username, timeoutSeconds, 0, machineEndAbort, store)
}

func parseMachineIDs(args []string) []string {
	ids := make([]string, 0, len(args))
	for _, arg := range args {
		for _, part := range strings.Split(arg, ",") {
			part = strings.TrimSpace(part)
			if part != "" {
				ids = append(ids, part)
			}
		}
	}
	return ids
}

func parseMachineRunObject(field, value string) (map[string]interface{}, error) {
	if strings.TrimSpace(value) == "" {
		return make(map[string]interface{}), nil
	}

	var object map[string]interface{}
	if err := json.Unmarshal([]byte(value), &object); err != nil {
		return nil, fmt.Errorf("%s must be a valid JSON object: %w", field, err)
	}
	if object == nil {
		return nil, fmt.Errorf("%s must be a JSON object, not null", field)
	}
	return object, nil
}

// runSingleMachineCommand runs one command in the open run runID, or, when
// runID is empty, in a run of its own that it starts and ends.
func runSingleMachineCommand(cmd *cobra.Command, machineID, commandName string, params, kwargs map[string]interface{}, runID string) error {
	w := cmd.OutOrStdout()
	globalConfig, err := puda.LoadGlobalConfig()
	if err != nil {
		return fmt.Errorf("failed to load global config: %w", err)
	}
	userID := globalConfig.User.UserID
	username := globalConfig.User.Username

	ownRun := runID == ""
	var store *db.Store
	var project pudanats.RunProject
	if ownRun {
		// Starting a run requires a PUDA project (see
		// pudanats.OpenRunProject): fail before connecting.
		if store, project, err = pudanats.OpenRunProject(); err != nil {
			return err
		}
		runID = uuid.New().String()
	} else if store, err = db.Connect(); err != nil {
		store = nil
	}
	if store != nil {
		defer store.Disconnect()
	}

	nc, err := connectMachineNATS()
	if err != nil {
		return err
	}
	defer nc.Close()

	request := puda.CommandRequest{
		Name:       commandName,
		Params:     params,
		Kwargs:     kwargs,
		StepNumber: nextMachineRunStep(store, runID),
		MachineID:  machineID,
	}
	if ownRun {
		if ping := pudanats.PingMachines(nc, []string{machineID}, heartbeatTimeout); len(ping) == 0 || ping[0].Status != "pong" {
			return fmt.Errorf("%s: %w; nothing was sent", machineID, errMachineOffline)
		}
	}
	if catalog, err := pudanats.GetMachineCommands(nc, machineID); err == nil {
		request.Safety = catalogCommandSafety(catalog, commandName)
	} else if ownRun {
		return fmt.Errorf("nothing was sent: cannot check the command's safety metadata: %w", err)
	}
	if err := confirmMachineCommand(cmd, request); err != nil {
		return err
	}
	if store != nil && !ownRun {
		if _, err := store.EnsureRun(runID, username, userID); err != nil {
			return fmt.Errorf("failed to create run for command: %w", err)
		}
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

	var response *puda.NATSMessage
	var event *runEventResult
	if ownRun {
		var run pudanats.SingleRun
		run, err = pudanats.RunSingleCommand(nc, js, dispatcher, store, project, request, runID, userID, username)
		response = run.Response
		if response != nil {
			// The edge's own message, without the run bookkeeping around it.
			if responseErr := queueCommandResponseError(response); responseErr != nil {
				err = responseErr
			}
		}
		event = &runEventResult{Queued: run.EndQueued}
		if run.Ended {
			event.record(run.EndErr)
		}
	} else {
		response, err = pudanats.SendQueueCommand(js, dispatcher, request, runID, userID, username, store)
		if err == nil {
			err = queueCommandResponseError(response)
		}
	}
	result := edgeCommandResult(machineID, response, err)
	if writeErr := writeMachineCommandResultsWithEvent(w, commandName, runID, "completed", []machineCommandResult{result}, machineHuman, event); writeErr != nil {
		return writeErr
	}
	if err != nil {
		return fmt.Errorf("%s command failed: %w", commandName, err)
	}
	return nil
}

// nextMachineRunStep is the step number for the next machine run command of
// runID: one past the run's highest logged step, or 1 without a project.
func nextMachineRunStep(store *db.Store, runID string) int {
	if store == nil {
		return 1
	}
	next, err := store.NextStepNumber(runID)
	if err != nil || next < 1 {
		return 1
	}
	return next
}

func newImmediateMachineCommand(config immediateMachineCommandConfig) *cobra.Command {
	commandName := strings.ToLower(config.label)
	long := fmt.Sprintf(`Send %s immediate command to machine(s) and report results as JSON.
Machine IDs can be comma-separated, e.g. puda machine %s biologic,first
Use --human for a text summary.`, commandName, config.name)
	if config.long != "" {
		long += "\n\n" + config.long
	}
	if config.runEvent == "start" {
		long += "\n\nUse --run-id to set the run ID. If omitted, a random UUIDv4 is generated."
	}

	return &cobra.Command{
		Use:     config.name + " <machine_ids>",
		Short:   config.short,
		Long:    long,
		Example: config.example,
		Args:    cobra.MinimumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			runID := ""
			if config.runIDFlag != nil {
				if config.runEvent == "end" && *config.runIDFlag == "" {
					return missingEndRunID(parseMachineIDs(args))
				}
				runID = resolveRunID(*config.runIDFlag)
			}
			var event *runEventResult
			if config.runEvent != "" {
				event = &runEventResult{}
			}
			return runImmediateCommandForMachines(cmd.OutOrStdout(), parseMachineIDs(args), config.label, runID, config.sender, config.runEvent, event)
		},
	}
}

// missingEndRunID is the error for end without --run-id. It names each
// machine's active run when the broker can be read, so the caller can decide
// whether that is the run to end.
func missingEndRunID(machineIDs []string) error {
	const message = "--run-id is required; nothing was sent"
	nc, err := connectMachineNATS()
	if err != nil {
		return errors.New(message)
	}
	defer nc.Close()
	active := make([]string, 0, len(machineIDs))
	for _, machineID := range machineIDs {
		var state struct {
			RunID string `json:"run_id"`
		}
		raw, err := pudanats.GetMachineState(nc, machineID)
		switch {
		case err != nil || json.Unmarshal(raw, &state) != nil:
			active = append(active, machineID+": unknown")
		case state.RunID == "":
			active = append(active, machineID+": none")
		default:
			active = append(active, machineID+": "+state.RunID)
		}
	}
	return fmt.Errorf("%s. Active run: %s", message, strings.Join(active, ", "))
}

func runImmediateCommandForMachines(
	w io.Writer,
	machineIDs []string,
	commandLabel string,
	runID string,
	send immediateCommandSender,
	runEvent string,
	event *runEventResult,
) error {
	if len(machineIDs) == 0 {
		return fmt.Errorf("at least one machine ID is required")
	}
	if runEvent == "start" {
		// A run requires a PUDA project (see pudanats.OpenRunProject): fail
		// before connecting or sending anything.
		store, _, err := pudanats.OpenRunProject()
		if err != nil {
			return err
		}
		store.Disconnect()
	}

	nc, err := connectMachineNATS()
	if err != nil {
		return err
	}
	defer nc.Close()

	pingResults := pudanats.PingMachines(nc, machineIDs, heartbeatTimeout)
	onlineMachines := make(map[string]struct{}, len(pingResults))
	for _, result := range pingResults {
		if result.Status == "pong" {
			onlineMachines[result.MachineID] = struct{}{}
		}
	}

	commandName := strings.ToLower(commandLabel)
	write := func(results []machineCommandResult) error {
		return writeMachineCommandResultsWithEvent(w, commandName, runID, "sent", results, machineHuman, event)
	}

	onlineMachineIDs, offlineMachineIDs := splitImmediateCommandTargets(machineIDs, onlineMachines)
	if len(onlineMachineIDs) == 0 {
		results := make([]machineCommandResult, 0, len(machineIDs))
		for _, machineID := range machineIDs {
			results = append(results, machineCommandResultFromError(machineID, errMachineOffline))
		}
		if err := write(results); err != nil {
			return err
		}
		return immediateCommandFailure(commandLabel, len(machineIDs))
	}

	results := make([]machineCommandResult, 0, len(machineIDs))
	pendingOnlineMachineIDs := make([]string, 0, len(onlineMachineIDs))
	var batchErr error
	for _, machineID := range machineIDs {
		if _, found := onlineMachines[machineID]; found {
			pendingOnlineMachineIDs = append(pendingOnlineMachineIDs, machineID)
			continue
		}
		var batchResults []machineCommandResult
		batchResults, batchErr = sendImmediateCommandBatch(pendingOnlineMachineIDs, commandLabel, runID, send, runEvent, event)
		results = append(results, batchResults...)
		if batchErr != nil {
			break
		}
		pendingOnlineMachineIDs = pendingOnlineMachineIDs[:0]
		results = append(results, machineCommandResultFromError(machineID, errMachineOffline))
	}
	if batchErr == nil {
		var batchResults []machineCommandResult
		batchResults, batchErr = sendImmediateCommandBatch(pendingOnlineMachineIDs, commandLabel, runID, send, runEvent, event)
		results = append(results, batchResults...)
	}
	if runEvent == "end" && runID != "" && endConfirmed(results) {
		publishManualRunEnd(nc, runID, event)
	}
	if writeErr := write(results); writeErr != nil {
		return writeErr
	}
	if batchErr != nil {
		return batchErr
	}

	if len(offlineMachineIDs) > 0 {
		return immediateCommandFailure(commandLabel, len(offlineMachineIDs))
	}
	return nil
}

// endConfirmed reports whether an edge ended the run now, rather than
// answering that it had already ended.
func endConfirmed(results []machineCommandResult) bool {
	for _, result := range results {
		if result.Status == "ok" && result.Data["already_ended"] != true {
			return true
		}
	}
	return false
}

// publishManualRunEnd records and publishes the end of a manual run after
// puda machine end: aborted with --abort, else completed. Outside a PUDA
// project it publishes nothing: ending a run is possible anywhere (e.g. to
// free a machine), but run events are only sent where SQLite mirrors them.
func publishManualRunEnd(nc *nats.Conn, runID string, event *runEventResult) {
	store, err := db.Connect()
	if err != nil {
		return
	}
	defer store.Disconnect()
	var username, userID string
	if cfg, err := puda.LoadGlobalConfig(); err == nil {
		username, userID = cfg.User.Username, cfg.User.UserID
	}
	status := db.RunCompleted
	if machineEndAbort {
		status = db.RunAborted
	}
	endManualRun(nc, store, runID, username, userID, status, nil, event)
}

func sendImmediateCommandBatch(
	machineIDs []string,
	commandLabel string,
	runID string,
	send immediateCommandSender,
	runEvent string,
	event *runEventResult,
) ([]machineCommandResult, error) {
	if len(machineIDs) == 0 {
		return nil, nil
	}
	return sendImmediateCommandToMachinesWithEvent(machineIDs, commandLabel, runID, send, runEvent, event)
}

func immediateCommandFailure(commandLabel string, failedCount int) error {
	return fmt.Errorf("%s command failed for %d machine(s)", strings.ToLower(commandLabel), failedCount)
}

func sendImmediateCommandToMachines(
	machineIDs []string,
	commandLabel string,
	runID string,
	send immediateCommandSender,
) ([]machineCommandResult, error) {
	return sendImmediateCommandToMachinesWithEvent(machineIDs, commandLabel, runID, send, "", nil)
}

// sendImmediateCommandToMachinesWithEvent sends an immediate command. For
// runEvent "start" it first publishes run.start, recording the outcome in
// event, and fails without recording the run or sending anything when that
// publish fails.
func sendImmediateCommandToMachinesWithEvent(
	machineIDs []string,
	commandLabel string,
	runID string,
	send immediateCommandSender,
	runEvent string,
	event *runEventResult,
) ([]machineCommandResult, error) {
	if len(machineIDs) == 0 {
		return nil, fmt.Errorf("at least one machine ID is required")
	}

	globalConfig, err := puda.LoadGlobalConfig()
	if err != nil {
		return nil, fmt.Errorf("failed to load global config: %w", err)
	}
	userID := globalConfig.User.UserID
	username := globalConfig.User.Username

	nc, err := connectMachineNATS()
	if err != nil {
		return nil, err
	}
	defer nc.Close()

	// A start requires a PUDA project (see pudanats.OpenRunProject); other
	// commands use the project database when there is one.
	var store *db.Store
	var project pudanats.RunProject
	if runEvent == "start" {
		if store, project, err = pudanats.OpenRunProject(); err != nil {
			return nil, err
		}
	} else if store, err = db.Connect(); err != nil {
		store = nil
	}
	if store != nil {
		defer store.Disconnect()
	}

	// run.start is published before the run is recorded or any start is sent,
	// once per command (in its first batch) and on every start of a reused run
	// ID: the broker and observers drop the repeats. When it fails nothing is
	// recorded and nothing is sent.
	if runID != "" && runEvent == "start" && (event == nil || event.Published == nil) {
		err := publishManualRunStart(nc, store, project, runID, username, userID)
		event.record(err)
		if err != nil {
			return nil, fmt.Errorf("no start command was sent: run.start could not be published to the %s stream (check that it is provisioned, e.g. with infra/nats/jetstream/setup_streams.sh, and that the broker is reachable): %w", pudanats.RunEventsStream, err)
		}
	}
	// Lifecycle responses are logged against this run before the sender returns.
	created := false
	if store != nil && runID != "" {
		if created, err = store.EnsureRun(runID, username, userID); err != nil {
			return nil, fmt.Errorf("failed to create run for command: %w", err)
		}
	}

	results := make([]machineCommandResult, 0, len(machineIDs))
	failedCount := 0
	for _, machineID := range machineIDs {
		response, err := send(nc, machineID, runID, userID, username, immediateCommandTimeoutSeconds, store)
		if err == nil {
			err = immediateCommandResponseError(response)
		}
		results = append(results, machineCommandResultFromError(machineID, err).withResponse(response))
		if err != nil {
			failedCount++
		}
	}

	if runEvent == "start" && !created && failedCount < len(machineIDs) {
		// A new session of a reused run ID (e.g. manual) is running again.
		_ = store.ReopenRun(runID)
	}
	if failedCount > 0 {
		return results, immediateCommandFailure(commandLabel, failedCount)
	}
	return results, nil
}

func immediateCommandResponseError(response *puda.NATSMessage) error {
	if response == nil || response.Response == nil || response.Response.Status != puda.StatusError {
		return nil
	}
	if response.Response.Message == nil {
		return errors.New("unknown error")
	}
	return errors.New(*response.Response.Message)
}

func queueCommandResponseError(response *puda.NATSMessage) error {
	if response == nil || response.Response == nil {
		return errors.New("command returned no response data")
	}
	return immediateCommandResponseError(response)
}

func splitImmediateCommandTargets(machineIDs []string, onlineMachines map[string]struct{}) ([]string, []string) {
	online := make([]string, 0, len(machineIDs))
	offline := make([]string, 0)
	for _, machineID := range machineIDs {
		if _, found := onlineMachines[machineID]; found {
			online = append(online, machineID)
			continue
		}
		offline = append(offline, machineID)
	}
	return online, offline
}

func writeImmediateCommandResult(w io.Writer, commandLabel, machineID string, err error) {
	_ = writeMachineCommandResults(w, strings.ToLower(commandLabel), "", "sent", []machineCommandResult{machineCommandResultFromError(machineID, err)}, true)
}

type machineCommandResult struct {
	MachineID string                 `json:"machine_id"`
	Status    string                 `json:"status"`
	Error     string                 `json:"error,omitempty"`
	Code      string                 `json:"code,omitempty"`
	Data      map[string]interface{} `json:"data,omitempty"`
}

// withResponse adds the edge's response code and data to a result.
func (result machineCommandResult) withResponse(response *puda.NATSMessage) machineCommandResult {
	if response == nil || response.Response == nil {
		return result
	}
	if response.Response.Code != nil {
		result.Code = *response.Response.Code
	}
	result.Data = response.Response.Data
	return result
}

// edgeCommandResult is the result of a command the edge answered: the error text
// plus the edge's response code and data, so agents can branch on the code
// (RUN_ID_MISMATCH, COMMAND_CANCELLED, ...) and read a command's return value.
func edgeCommandResult(machineID string, response *puda.NATSMessage, err error) machineCommandResult {
	return machineCommandResultFromError(machineID, err).withResponse(response)
}

func machineCommandResultFromError(machineID string, err error) machineCommandResult {
	if err != nil {
		return machineCommandResult{MachineID: machineID, Status: "error", Error: err.Error()}
	}
	return machineCommandResult{MachineID: machineID, Status: "ok"}
}

func writeMachineCommandResults(w io.Writer, command, runID, successVerb string, results []machineCommandResult, human bool) error {
	return writeMachineCommandResultsWithEvent(w, command, runID, successVerb, results, human, nil)
}

// writeMachineCommandResultsWithEvent also reports a run event publish
// ("published", "publish_error") when event recorded one.
func writeMachineCommandResultsWithEvent(w io.Writer, command, runID, successVerb string, results []machineCommandResult, human bool, event *runEventResult) error {
	if event != nil && event.Published == nil {
		event = nil
	}
	succeeded := 0
	for _, result := range results {
		if result.Status == "ok" {
			succeeded++
		}
	}
	if !human {
		return writeJSON(w, struct {
			Command   string                 `json:"command"`
			RunID     string                 `json:"run_id,omitempty"`
			Results   []machineCommandResult `json:"results"`
			Count     int                    `json:"count"`
			Succeeded int                    `json:"succeeded"`
			Failed    int                    `json:"failed"`
			*runEventResult
		}{command, runID, results, len(results), succeeded, len(results) - succeeded, event})
	}
	if runID != "" {
		fmt.Fprintf(w, "Run ID: %s\n", runID)
	}
	if event != nil {
		if *event.Published {
			fmt.Fprintln(w, "Run event published")
		} else {
			fmt.Fprintf(w, "Run event not published: %s\n", event.PublishError)
			if event.Queued {
				fmt.Fprintln(w, "Run event queued; a later puda command publishes it")
			}
		}
	}
	for _, result := range results {
		if result.Status != "ok" {
			fmt.Fprintf(w, "%s: %s command failed: %s\n", result.MachineID, command, result.Error)
			continue
		}
		fmt.Fprintf(w, "%s: %s command %s successfully\n", result.MachineID, command, successVerb)
	}
	return nil
}
