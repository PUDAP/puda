package cli

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"io"
	"strings"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

// A step prompts only when a command requires confirmation, shows the whole
// command with its safety, and proceeds only on "yes".
func TestConfirmProtocolStep(t *testing.T) {
	move := puda.CommandRequest{
		StepNumber: 2,
		MachineID:  "machine-001",
		Name:       "move_to",
		Params:     map[string]interface{}{"x": float64(1), "y": float64(1), "z": float64(1)},
		Safety: &puda.CommandSafety{
			Summary:       "Confirm the workspace is clear before moving.",
			Hazards:       []string{"collision"},
			Requires:      "Machine must just have been homed and the workspace clear.",
			ForbiddenWhen: "Do not move if the workspace is occupied, human movement is detected",
			Confirm:       true,
		},
	}
	advisory := []puda.CommandRequest{
		{StepNumber: 2, MachineID: "machine-001", Name: "home"},
		{StepNumber: 2, MachineID: "machine-002", Name: "move", Safety: &puda.CommandSafety{Summary: "Advisory.", Confirm: false}},
	}
	for _, tc := range []struct {
		name, input string
		commands    []puda.CommandRequest
		err         string
		shown       []string
	}{
		{"yes", "yes\n", []puda.CommandRequest{move}, "", []string{
			"Safety confirmation required for step 2",
			`"machine_id": "machine-001"`,
			`"name": "move_to"`,
			`"summary": "Confirm the workspace is clear before moving."`,
			`"hazards": [`,
			`"requires": "Machine must just have been homed and the workspace clear."`,
			`"forbidden_when": "Do not move if the workspace is occupied, human movement is detected"`,
			`"confirm": true`,
			"Type yes to continue step 2:",
		}},
		{"anything else", "no\n", []puda.CommandRequest{move}, "not confirmed", nil},
		{"no confirmation required", "", advisory, "", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var output bytes.Buffer
			err := confirmProtocolStep(context.Background(), bufio.NewReader(strings.NewReader(tc.input)), &output, 2, tc.commands)
			if (tc.err == "") != (err == nil) || err != nil && !strings.Contains(err.Error(), tc.err) {
				t.Fatalf("error = %v, want %q", err, tc.err)
			}
			if tc.shown == nil && tc.err == "" && output.Len() != 0 {
				t.Fatalf("prompted without a required confirmation: %q", output.String())
			}
			for _, want := range tc.shown {
				if !strings.Contains(output.String(), want) {
					t.Fatalf("output missing %q:\n%s", want, output.String())
				}
			}
		})
	}
}

func TestConfirmProtocolStepReusesBufferedInputAcrossSteps(t *testing.T) {
	reader := bufio.NewReader(strings.NewReader("yes\nyes\n"))
	command := []puda.CommandRequest{{
		StepNumber: 1,
		MachineID:  "machine",
		Name:       "move",
		Safety:     &puda.CommandSafety{Summary: "Motion risk.", Confirm: true},
	}}
	var output bytes.Buffer

	if err := confirmProtocolStep(context.Background(), reader, &output, 1, command); err != nil {
		t.Fatal(err)
	}
	command[0].StepNumber = 2
	if err := confirmProtocolStep(context.Background(), reader, &output, 2, command); err != nil {
		t.Fatal(err)
	}
}

func TestConfirmProtocolStepStopsWaitingWhenContextIsCancelled(t *testing.T) {
	readEnd, writeEnd := io.Pipe()
	defer readEnd.Close()
	defer writeEnd.Close()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	commands := []puda.CommandRequest{{
		StepNumber: 1,
		MachineID:  "machine",
		Name:       "move",
		Safety:     &puda.CommandSafety{Summary: "Motion risk.", Confirm: true},
	}}

	err := confirmProtocolStep(ctx, bufio.NewReader(readEnd), io.Discard, 1, commands)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("error = %v, want context canceled", err)
	}
}

func TestAuthoritativeProtocolForRunReplacesEditableSafetyWithLiveCatalogSafety(t *testing.T) {
	protocol := validProtocol(puda.CommandRequest{
		StepNumber: 1,
		MachineID:  "machine-001",
		Name:       "move_to",
		Params:     map[string]interface{}{"x": float64(1), "y": float64(1), "z": float64(1)},
		Safety:     &puda.CommandSafety{Summary: "edited", Confirm: false},
	})

	resolved, validationErrors := authoritativeProtocolForRun(protocol, func(string) (nats.MachineCommands, error) {
		return moveCatalog(), nil
	})

	if len(validationErrors) != 0 || resolved == nil {
		t.Fatalf("resolved = %+v, validation errors = %v", resolved, validationErrors)
	}
	safety := resolved.Commands[0].Safety
	if safety == nil || !safety.Confirm || safety.Summary != "Confirm the workspace is clear before moving." {
		t.Fatalf("run safety was not replaced from the live catalog: %+v", safety)
	}
	if safety.Requires != "Machine must just have been homed and the workspace clear." || safety.ForbiddenWhen != "Do not move if the workspace is occupied, human movement is detected" {
		t.Fatalf("live safety prose was not preserved as strings: %+v", safety)
	}
	if protocol.Commands[0].Safety == nil || protocol.Commands[0].Safety.Summary != "edited" {
		t.Fatalf("input protocol was mutated: %+v", protocol.Commands[0].Safety)
	}
}

func TestAuthoritativeProtocolForRunPreservesWaitAndLiveMachineSafety(t *testing.T) {
	protocol := validProtocol(
		puda.CommandRequest{StepNumber: 1, Name: "wait", Params: map[string]interface{}{"seconds": float64(1)}},
		puda.CommandRequest{
			StepNumber: 2,
			MachineID:  "machine-001",
			Name:       "move_to",
			Params:     map[string]interface{}{"x": float64(1), "y": float64(1), "z": float64(1)},
			Safety:     &puda.CommandSafety{Summary: "edited", Confirm: false},
		},
	)

	resolved, validationErrors := authoritativeProtocolForRun(protocol, func(string) (nats.MachineCommands, error) {
		return moveCatalog(), nil
	})
	if len(validationErrors) != 0 || resolved == nil {
		t.Fatalf("resolved = %+v, validation errors = %v", resolved, validationErrors)
	}
	if resolved.Commands[0].Name != "wait" || resolved.Commands[0].Safety != nil {
		t.Fatalf("wait command = %+v", resolved.Commands[0])
	}
	safety := resolved.Commands[1].Safety
	if safety == nil || !safety.Confirm || safety.Summary != "Confirm the workspace is clear before moving." {
		t.Fatalf("run safety was not replaced from the live catalog: %+v", safety)
	}
}

func TestAuthoritativeProtocolForRunFailsClosedWhenLiveCatalogCannotBeResolved(t *testing.T) {
	protocol := validProtocol(puda.CommandRequest{StepNumber: 1, MachineID: "machine-001", Name: "move_to"})

	resolved, validationErrors := authoritativeProtocolForRun(protocol, func(string) (nats.MachineCommands, error) {
		return nats.MachineCommands{}, errors.New("catalog unavailable")
	})

	if resolved != nil || len(validationErrors) == 0 {
		t.Fatalf("resolved = %+v, validation errors = %v", resolved, validationErrors)
	}
}
