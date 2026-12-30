package cli

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"strings"

	"github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/spf13/cobra"
)

// protocolRunCmd is a subcommand of protocolCmd that runs a protocol on machines via NATS
//
// Usage: puda protocol run --file <path>
var protocolRunCmd = &cobra.Command{
	Use:   "run",
	Short: "Run a protocol on machines via NATS",
	Long: `Run a protocol on machines via NATS.
Loads a protocol JSON file from the given path and runs commands step-by-step, stopping on first error.
Commands with the same step_number are sent in parallel and must all finish before the next step runs.
Several of them may use the same machine only if its catalog marks each as concurrent.
A command named wait is handled by the CLI: it sleeps for params.seconds and is not sent to a machine.
Omit machine_id to pause the whole protocol. Set machine_id to pause only that machine while other machines at the same step run.
Before a step containing a command with safety.confirm=true, the complete
command and safety context are displayed and execution blocks until "yes" is entered.
Use --yes/-y to skip confirmation only after the user has confirmed.

Run record and events (Edge Protocol §12.2):
  Run it inside a PUDA project (a directory with puda.config): SQLite mirrors
  every run event the CLI sends, so a run needs a local project database and
  a real project in run.start.
  The run ID is logged as "Run ID: <uuid>" in the first lines of output.
  Before anything is recorded or sent it publishes puda.run.start (project,
  protocol, commands, --steps) to the RUN_EVENTS stream; then it records the
  run in the project database (run, and the commands in protocol keyed by
  their SHA-256) and sends the machine commands. On exit it publishes puda.run.end with status completed,
  failed (a step or the cleanup failed) or aborted (SIGINT/SIGTERM), and
  records the same status in the run row.

Stopping:
  SIGINT (Ctrl+C) or SIGTERM stops sending, aborts and ends the run on every
  started machine, then publishes run.end. A second Ctrl+C forces exit.
  kill -9 skips all of that and leaves the run active on the machines.
  To keep working while a long protocol runs, start it as a background process
  and follow it with "puda run watch --id <run_id> --timeout <s>".

Errors:
  run this inside a PUDA project: no puda.config in the current directory
                      Nothing was sent or published. cd to the project (or
                      create one with "puda init"), then rerun. A project
                      database without a project row fails the same way.
  no machine command was sent: run.start could not be published to the
  RUN_EVENTS stream   The broker is unreachable or the stream is missing;
                      nothing was recorded. Check the broker with "puda healthcheck" and the
                      stream with "nats stream info RUN_EVENTS"; provision it
                      with infra/nats/jetstream/setup_streams.sh, then rerun.
  A failed step or END prints the failing command and exits non-zero; the
  run.end and the run row carry the error.
  A run.end that cannot be published is a logged warning, not a failure: it
  is stored in the project outbox and a later puda command publishes it.

Example:
  puda protocol run --file protocol.json --steps 2-5
  puda protocol run --file protocol.json --steps 2-
  puda protocol run --file protocol.json --steps 4,6-7,10-
  puda protocol run --file protocol.json --yes`,
	RunE: runProtocol,
}

// Protocol run flags
var (
	protocolFilePath string
	protocolSteps    string
	protocolYes      bool
)

// init registers flags for the run command
func init() {
	protocolRunCmd.Flags().StringVarP(&protocolFilePath, "file", "f", "", "Path to JSON file containing protocol (required)")
	protocolRunCmd.Flags().StringVar(&protocolSteps, "steps", "", "Optional: comma-separated steps or inclusive ranges to run (e.g. 3, 2-5, 2-, 4,6-7,10-)")
	protocolRunCmd.Flags().BoolVarP(&protocolYes, "yes", "y", false, "Skip safety confirmation prompts")
	protocolRunCmd.MarkFlagRequired("file")
}

// runProtocol executes the run command
func runProtocol(cmd *cobra.Command, args []string) error {
	// A run requires a PUDA project (see nats.OpenRunProject): fail before
	// connecting or sending anything. RunProtocol reopens it.
	store, _, err := nats.OpenRunProject()
	if err != nil {
		return err
	}
	store.Disconnect()

	// Load and parse protocol file
	protocolJSON, err := puda.LoadProtocol(protocolFilePath)
	if err != nil {
		return fmt.Errorf("failed to load protocol file: %w", err)
	}

	var protocolFile puda.ProtocolFile
	if err := json.Unmarshal(protocolJSON, &protocolFile); err != nil {
		return fmt.Errorf("failed to parse protocol JSON: %w", err)
	}

	// Validate protocol
	_, err = puda.ValidateProtocol(&protocolFile)
	if err != nil {
		return err // Error already formatted by ValidateProtocol
	}

	// Resolve safety from the live catalog immediately before execution. The
	// protocol copy is editable planning context and is never authoritative.
	nc, err := connectNATS()
	if err != nil {
		return fmt.Errorf("failed to resolve live command safety: %w", err)
	}
	resolvedProtocol, validationErrors := authoritativeProtocolForRun(&protocolFile, func(machineID string) (nats.MachineCommands, error) {
		return nats.GetMachineCommands(nc, machineID)
	})
	nc.Close()
	if len(validationErrors) > 0 {
		return formatProtocolValidationErrors(validationErrors)
	}
	protocolFile = *resolvedProtocol

	var stepsExpr *string
	if cmd.Flags().Changed("steps") {
		stepsExpr = &protocolSteps
	}
	confirmation := safetyConfirmation(cmd, protocolYes)
	if err := nats.RunProtocol(&protocolFile, stepsExpr, confirmation); err != nil {
		return fmt.Errorf("failed to run protocol: %w", err)
	}
	return nil
}

func authoritativeProtocolForRun(protocol *puda.ProtocolFile, fetchCatalog func(string) (nats.MachineCommands, error)) (*puda.ProtocolFile, []puda.ValidationError) {
	validated, validationErrors := validateAndEnrichProtocol(protocol, fetchCatalog)
	if len(validationErrors) > 0 {
		return nil, validationErrors
	}

	resolved := *protocol
	resolved.Commands = append([]puda.CommandRequest(nil), protocol.Commands...)
	for index := range resolved.Commands {
		resolved.Commands[index].Safety = validated.Commands[index].Safety
	}
	return &resolved, nil
}

func safetyConfirmation(cmd *cobra.Command, skip bool) nats.StepConfirmationFunc {
	if skip {
		return nil
	}
	reader := bufio.NewReader(cmd.InOrStdin())
	return func(ctx context.Context, stepNumber int, commands []puda.CommandRequest) error {
		return confirmProtocolStep(ctx, reader, cmd.ErrOrStderr(), stepNumber, commands)
	}
}

func confirmProtocolStep(ctx context.Context, input *bufio.Reader, output io.Writer, stepNumber int, commands []puda.CommandRequest) error {
	requiringConfirmation := make([]puda.CommandRequest, 0)
	for _, command := range commands {
		if command.Safety != nil && command.Safety.Confirm {
			requiringConfirmation = append(requiringConfirmation, command)
		}
	}
	if len(requiringConfirmation) == 0 {
		return nil
	}

	fmt.Fprintf(output, "Safety confirmation required for step %d:\n", stepNumber)
	for _, command := range requiringConfirmation {
		commandJSON, err := json.MarshalIndent(command, "", "  ")
		if err != nil {
			return fmt.Errorf("failed to display safety confirmation for step %d: %w", stepNumber, err)
		}
		fmt.Fprintln(output, string(commandJSON))
	}
	fmt.Fprintf(output, "Type yes to continue step %d: ", stepNumber)

	type readResult struct {
		line string
		err  error
	}
	resultChannel := make(chan readResult, 1)
	go func() {
		line, err := input.ReadString('\n')
		resultChannel <- readResult{line: line, err: err}
	}()

	var result readResult
	select {
	case <-ctx.Done():
		return ctx.Err()
	case result = <-resultChannel:
	}
	if result.err != nil && !(result.err == io.EOF && strings.TrimSpace(result.line) != "") {
		if result.err == io.EOF {
			return fmt.Errorf("step %d was not confirmed: confirmation input closed", stepNumber)
		}
		return fmt.Errorf("failed to read safety confirmation for step %d: %w", stepNumber, result.err)
	}
	if !strings.EqualFold(strings.TrimSpace(result.line), "yes") {
		return fmt.Errorf("step %d was not confirmed", stepNumber)
	}
	return nil
}
