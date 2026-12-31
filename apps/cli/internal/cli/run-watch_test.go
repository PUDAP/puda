package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
)

func TestRunWatchExitCodes(t *testing.T) {
	failure := "command 2/3 failed"
	for _, tc := range []struct {
		result  pudanats.RunWatchResult
		code    int
		reason  string
		message string
	}{
		{pudanats.RunWatchResult{Reason: pudanats.RunWatchEnded, Status: "completed"}, 0, "run.end completed", ""},
		{pudanats.RunWatchResult{Reason: pudanats.RunWatchEnded, Status: "failed", End: &pudanats.RunEnd{Error: &failure}}, 1, "run.end failed", "run r1 failed: command 2/3 failed"},
		{pudanats.RunWatchResult{Reason: pudanats.RunWatchEnded, Status: "aborted", End: &pudanats.RunEnd{}}, 1, "run.end aborted", "run r1 aborted"},
		{pudanats.RunWatchResult{Reason: pudanats.RunWatchTimeout}, 1, "timeout", "timed out after 0s before run r1 ended"},
		{pudanats.RunWatchResult{Reason: pudanats.RunWatchEndedWithoutEnd}, 1, "run ended without run.end", "run ended without run.end"},
		{pudanats.RunWatchResult{Reason: pudanats.RunWatchNotRunning}, 1, "not running", "no machine is in run"},
		{pudanats.RunWatchResult{Reason: pudanats.RunWatchInterrupted}, 1, "interrupted", "interrupted"},
	} {
		runWatchID, runWatchHuman = "r1", false
		var out bytes.Buffer
		err := finishRunWatch(&out, tc.result)
		if got := ExitCode(err); (err == nil) != (tc.code == 0) || (err != nil && got != tc.code) {
			t.Errorf("%+v: exit %d (%v), want %d", tc.result, got, err, tc.code)
		}
		if err != nil && !strings.HasPrefix(err.Error(), tc.message) {
			t.Errorf("%+v: message %q, want %q", tc.result, err, tc.message)
		}
		var exit struct {
			Type     string           `json:"type"`
			ExitCode int              `json:"exit_code"`
			Reason   string           `json:"reason"`
			RunID    string           `json:"run_id"`
			Message  string           `json:"message"`
			End      *pudanats.RunEnd `json:"run_end"`
		}
		if json.Unmarshal(out.Bytes(), &exit) != nil || exit.Type != "exit" || exit.ExitCode != tc.code || exit.Reason != tc.reason || exit.RunID != "r1" || !strings.HasPrefix(exit.Message, tc.message) || (exit.End == nil) != (tc.result.End == nil) {
			t.Errorf("%+v: exit line %s", tc.result, out.String())
		}
		if tc.result.End != nil && tc.result.End.Error != nil && (exit.End.Error == nil || *exit.End.Error != failure) {
			t.Errorf("%+v: exit line must carry the run.end error: %s", tc.result, out.String())
		}
	}
	if ExitCode(errors.New("other")) != 1 {
		t.Fatal("other errors must exit 1")
	}
}

func TestRunWatchUsageErrorsExitOne(t *testing.T) {
	runWatchID, runWatchTimeout = "", 0
	if err := runRunWatch(runWatchCmd, nil); ExitCode(err) != runWatchExitNotCompleted {
		t.Fatalf("missing --id: %v (exit %d)", err, ExitCode(err))
	}
	if err := runWatchCmd.Args(runWatchCmd, []string{"r1"}); ExitCode(err) != runWatchExitNotCompleted {
		t.Fatalf("positional run ID: %v", err)
	}
	isolatedConfigPath(t) // no NATS profile
	runWatchID = "r1"
	if err := runRunWatch(runWatchCmd, nil); ExitCode(err) != runWatchExitNotCompleted {
		t.Fatalf("no NATS profile: %v (exit %d)", err, ExitCode(err))
	}
}

func TestHumanRunWatchShowsEveryRunningCommand(t *testing.T) {
	state, err := os.ReadFile("../../../../docs/edge-protocol/v1.0/examples/machine-state-concurrent.json")
	if err != nil {
		t.Fatal(err)
	}
	got := humanRunWatchRecord(pudanats.RunWatchRecord{Type: "state", MachineID: "m", Data: state})
	if want := `running=step 1 record {"channel":1} started 2026-12-30T07:58:10.512345678Z, step 1 record {"channel":2} started 2026-12-30T08:00:00.112345678Z`; !strings.HasSuffix(got, want) {
		t.Fatalf("%q does not end with %q", got, want)
	}
}
