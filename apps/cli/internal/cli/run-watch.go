package cli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/spf13/cobra"
)

// Exit codes of puda run watch: 0 only when the run completed. Everything else
// is 1; the last line's reason and message say which case it was.
const (
	runWatchExitCompleted    = 0
	runWatchExitNotCompleted = 1
)

var runWatchCmd = &cobra.Command{
	Use:   "watch --id <run_id> [--timeout <seconds>] [--human]",
	Short: "Follow a run in progress until it ends",
	Long: `Follow one run from any host, read-only, until it ends. Use it to watch a
protocol run started in another shell, by another agent or on another host.

What it does:
  1. Snapshot: reads MACHINE_STATE and prints the machines whose state run_id
     is the run (state, the running command, machine fields such as
     last_error).
  2. Live: follows the run's queued commands and their responses
     (puda.*.cmd.queue, puda.*.cmd.response.queue), its run events
     (puda.run.start, puda.run.note, puda.run.end) and the state changes of its
     machines. Payloads are decrypted as in "puda machine watch". It uses core
     NATS subscriptions, not JetStream consumers, so it never changes what the
     streams keep for loggers.
  3. Exits when run.end arrives, on --timeout, or when every machine that was
     in the run has left it (MACHINE_STATE run_id changed) and no run.end came
     within 15 s, or when no machine is in the run for 15 s.

Output: one JSON object per line (NDJSON) on stdout:
  {"type": "...", "received_at": "...", "subject": "...", "machine_id": "...", "data": {...}}
  type is snapshot, state, command, response, run.start, run.note or run.end;
  data is the decrypted payload (machine state, command/response message, or
  run event). The last line is {"type": "exit", "exit_code": N, "reason": "...",
  "run_id": "...", "message": "...", "run_end": {...}}: run_end is the run.end
  event (status, error, last_step, ended_at) when one arrived, and message
  explains any non-zero exit.
  --human prints one text line per record instead.

Exit codes:
  0  run.end with status completed
  1  anything else; the last line's reason says which:
     - "run.end failed" / "run.end aborted": message carries the run's error
     - "timeout": --timeout expired before the run ended; the run may still be
       going: watch again, or check "puda machine state"
     - "run ended without run.end": every machine left the run but no run.end
       arrived (the runner was killed with kill -9, lost its host, or could not
       publish to RUN_EVENTS); check the runner's output and the run's commands
       with puda db exec on the host that ran it
     - "not running": no machine joined the run within 15 s: it already
       ended or never started; check the run's notes and status with puda-data
     - "interrupted": the watcher was stopped with SIGINT/SIGTERM
     Could not watch at all (missing --id, NATS not configured or unreachable):
     exit 1 with the error on stderr and no exit line.

Limits:
  - No replay: commands, responses and events sent before the watcher joined
    are not shown, beyond the MACHINE_STATE snapshot.
  - wait steps run inside "puda protocol run" and produce no messages.
  - For a manual run ID such as "manual", it follows the current session and
    exits at that session's "puda machine end".
  - Without --timeout it waits indefinitely; always pass --timeout from scripts
    and agents.

Example:
  puda run watch --id 7d0c9a7e-3c2b-4b8e-9a51-2f7e6d1c0b44 --timeout 3600
  puda run watch --id manual --timeout 600 --human`,
	Args: func(cmd *cobra.Command, args []string) error {
		if len(args) > 0 {
			return &exitError{code: runWatchExitNotCompleted, msg: fmt.Sprintf("unexpected argument %q: pass the run ID with --id", args[0])}
		}
		return nil
	},
	RunE: runRunWatch,
}

var (
	runWatchID      string
	runWatchTimeout int
	runWatchHuman   bool
	// runWatchEndGrace and runWatchPoll are shortened by tests.
	runWatchEndGrace = 15 * time.Second
	runWatchPoll     = time.Second
)

func init() {
	runWatchCmd.Flags().StringVar(&runWatchID, "id", "", "Run ID to follow (required)")
	runWatchCmd.Flags().IntVar(&runWatchTimeout, "timeout", 0, "Give up after N seconds (exit 1, reason timeout; 0 = wait indefinitely)")
	runWatchCmd.Flags().BoolVar(&runWatchHuman, "human", false, "Print text lines instead of NDJSON")
	runWatchCmd.SetFlagErrorFunc(func(cmd *cobra.Command, err error) error {
		return &exitError{code: runWatchExitNotCompleted, msg: err.Error()}
	})
}

func runRunWatch(cmd *cobra.Command, args []string) error {
	if strings.TrimSpace(runWatchID) == "" {
		return &exitError{code: runWatchExitNotCompleted, msg: "--id is required: the run ID printed as \"Run ID:\" by puda protocol run, or e.g. manual"}
	}
	if runWatchTimeout < 0 {
		return &exitError{code: runWatchExitNotCompleted, msg: "--timeout must be 0 or more seconds"}
	}
	nc, err := connectNATS()
	if err != nil {
		return &exitError{code: runWatchExitNotCompleted, msg: err.Error()}
	}
	defer nc.Close()

	ctx, cancel := context.WithCancel(cmd.Context())
	defer cancel()
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, os.Interrupt, syscall.SIGTERM)
	defer signal.Stop(signals)
	go func() {
		select {
		case <-signals:
			cancel()
		case <-ctx.Done():
		}
	}()
	if runWatchTimeout > 0 {
		var timeoutCancel context.CancelFunc
		ctx, timeoutCancel = context.WithTimeout(ctx, time.Duration(runWatchTimeout)*time.Second)
		defer timeoutCancel()
	}

	out := cmd.OutOrStdout()
	emit := func(record pudanats.RunWatchRecord) error {
		if runWatchHuman {
			_, err := fmt.Fprintln(out, humanRunWatchRecord(record))
			return err
		}
		return json.NewEncoder(out).Encode(record)
	}
	result, err := pudanats.WatchRun(ctx, nc, pudanats.RunWatchOptions{RunID: runWatchID, PollInterval: runWatchPoll, EndGrace: runWatchEndGrace}, emit)
	if err != nil {
		return &exitError{code: runWatchExitNotCompleted, msg: err.Error()}
	}
	return finishRunWatch(out, result)
}

// finishRunWatch prints the exit record and returns the exit code as an
// exitError (nil for a completed run).
func finishRunWatch(out io.Writer, result pudanats.RunWatchResult) error {
	code, message := runWatchExitCompleted, ""
	reason := result.Reason
	switch result.Reason {
	case pudanats.RunWatchEnded:
		reason = "run.end " + result.Status
		if result.Status != "completed" {
			code = runWatchExitNotCompleted
			message = fmt.Sprintf("run %s %s", runWatchID, result.Status)
			if result.End != nil && result.End.Error != nil {
				message += ": " + *result.End.Error
			}
		}
	case pudanats.RunWatchTimeout:
		code, message = runWatchExitNotCompleted, fmt.Sprintf("timed out after %ds before run %s ended", runWatchTimeout, runWatchID)
	case pudanats.RunWatchEndedWithoutEnd:
		code, message = runWatchExitNotCompleted, fmt.Sprintf("run ended without run.end: every machine left run %s and no run.end arrived", runWatchID)
	case pudanats.RunWatchNotRunning:
		code, message = runWatchExitNotCompleted, fmt.Sprintf("no machine is in run %s: it already ended or has not started", runWatchID)
	default:
		code, message = runWatchExitNotCompleted, "interrupted"
	}
	if runWatchHuman {
		fmt.Fprintf(out, "exit %d: %s\n", code, reason)
	} else {
		// The exit record repeats the outcome so an agent reading only the
		// last line knows how the run ended, not just the exit code.
		record := struct {
			Type     string           `json:"type"`
			ExitCode int              `json:"exit_code"`
			Reason   string           `json:"reason"`
			RunID    string           `json:"run_id"`
			Message  string           `json:"message,omitempty"`
			End      *pudanats.RunEnd `json:"run_end,omitempty"`
		}{Type: "exit", ExitCode: code, Reason: reason, RunID: runWatchID, Message: message, End: result.End}
		_ = json.NewEncoder(out).Encode(record)
	}
	if code == runWatchExitCompleted {
		return nil
	}
	return &exitError{code: code, msg: message}
}

// runningCommands describes each entry of a machine state's running list.
func runningCommands(state map[string]any) []string {
	var commands []string
	running, _ := state["running"].([]any)
	for _, entry := range running {
		if command, ok := entry.(map[string]any); ok {
			params, _ := json.Marshal(command["params"])
			text := fmt.Sprintf("step %v %v %s", command["step_number"], command["name"], params)
			if command["started_at"] != nil {
				text += fmt.Sprintf(" started %v", command["started_at"])
			}
			commands = append(commands, text)
		}
	}
	return commands
}

func humanRunWatchRecord(record pudanats.RunWatchRecord) string {
	prefix := record.ReceivedAt + " "
	switch record.Type {
	case "snapshot", "state":
		var state map[string]any
		_ = json.Unmarshal(record.Data, &state)
		text := fmt.Sprintf("%s%s %s state=%v run_id=%v", prefix, record.MachineID, record.Type, state["state"], state["run_id"])
		if commands := runningCommands(state); len(commands) > 0 {
			text += " running=" + strings.Join(commands, ", ")
		}
		if lastError, ok := state["last_error"]; ok && lastError != nil {
			text += fmt.Sprintf(" last_error=%v", lastError)
		}
		return text
	case "command", "response":
		var message puda.NATSMessage
		_ = json.Unmarshal(record.Data, &message)
		text := prefix + record.MachineID + " " + record.Type
		if message.Command != nil {
			text += fmt.Sprintf(" step %d %s", message.Command.StepNumber, message.Command.Name)
		}
		if message.Response != nil {
			text += " " + string(message.Response.Status)
			if message.Response.Code != nil {
				text += " " + *message.Response.Code
			}
			if message.Response.Message != nil {
				text += ": " + *message.Response.Message
			}
		}
		return text
	case "run.start":
		var start pudanats.RunStart
		_ = json.Unmarshal(record.Data, &start)
		text := fmt.Sprintf("%srun.start by %s", prefix, start.Username)
		if start.Protocol != nil {
			text += " protocol=" + start.Protocol.ProtocolID
		} else {
			text += " (manual)"
		}
		if start.Steps != nil {
			text += " steps=" + *start.Steps
		}
		return text
	case "run.note":
		var note pudanats.RunNote
		_ = json.Unmarshal(record.Data, &note)
		return prefix + "run.note " + note.Text
	case "run.end":
		var end pudanats.RunEnd
		_ = json.Unmarshal(record.Data, &end)
		text := prefix + "run.end " + end.Status
		if end.LastStep != nil {
			text += fmt.Sprintf(" last_step=%d", *end.LastStep)
		}
		if end.Error != nil {
			text += " error=" + *end.Error
		}
		return text
	}
	return prefix + record.Type + " " + string(record.Data)
}

// exitError ends the process with code after printing msg (when not empty)
// as "Error: msg" on stderr.
type exitError struct {
	code int
	msg  string
}

func (e *exitError) Error() string { return e.msg }

// ExitCode is the process exit code for an error returned by Execute: the
// code of an exitError, 1 otherwise.
func ExitCode(err error) int {
	var exit *exitError
	if errors.As(err, &exit) {
		return exit.code
	}
	return 1
}
