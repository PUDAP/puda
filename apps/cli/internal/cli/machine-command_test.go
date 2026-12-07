package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/spf13/cobra"
)

func TestWriteMachineCommandResultsJSONIsDefault(t *testing.T) {
	results := []machineCommandResult{
		{MachineID: "first", Status: "ok"},
		{MachineID: "offline", Status: "error", Error: "offline or does not exist"},
	}
	var buf bytes.Buffer
	if err := writeMachineCommandResults(&buf, "reset", "run-1", "sent", results, false); err != nil {
		t.Fatal(err)
	}
	var payload struct {
		Command   string                 `json:"command"`
		RunID     string                 `json:"run_id"`
		Results   []machineCommandResult `json:"results"`
		Count     int                    `json:"count"`
		Succeeded int                    `json:"succeeded"`
		Failed    int                    `json:"failed"`
	}
	if err := json.Unmarshal(buf.Bytes(), &payload); err != nil {
		t.Fatalf("default output is not JSON: %v\n%s", err, buf.String())
	}
	if payload.Command != "reset" || payload.RunID != "run-1" || payload.Count != 2 || payload.Succeeded != 1 || payload.Failed != 1 {
		t.Fatalf("got %+v", payload)
	}

	// A run event's publish outcome is reported only when one was attempted.
	ok := false
	buf.Reset()
	if err := writeMachineCommandResultsWithEvent(&buf, "end", "manual", "sent", results[:1], false,
		&runEventResult{Published: &ok, PublishError: "no responders"}); err != nil {
		t.Fatal(err)
	}
	var event map[string]any
	if err := json.Unmarshal(buf.Bytes(), &event); err != nil || event["published"] != false || event["publish_error"] != "no responders" {
		t.Fatalf("%s %v", buf.String(), err)
	}
	buf.Reset()
	if err := writeMachineCommandResultsWithEvent(&buf, "end", "manual", "sent", nil, false, &runEventResult{}); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(buf.String(), "published") {
		t.Fatalf("nothing was published but the result says: %s", buf.String())
	}
}

func TestParseMachineRunObject(t *testing.T) {
	tests := []struct {
		name  string
		value string
		want  map[string]interface{}
		err   string
	}{
		{
			name: "empty value produces an empty object",
			want: map[string]interface{}{},
		},
		{
			name:  "parses JSON values without converting their types",
			value: `{"slot":"A2","volume":12.5,"enabled":true,"channels":[0,1]}`,
			want: map[string]interface{}{
				"slot":     "A2",
				"volume":   12.5,
				"enabled":  true,
				"channels": []interface{}{float64(0), float64(1)},
			},
		},
		{
			name:  "rejects non objects",
			value: `["A2"]`,
			err:   "params must be a valid JSON object",
		},
		{
			name:  "rejects null",
			value: `null`,
			err:   "params must be a JSON object, not null",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := parseMachineRunObject("params", tt.value)
			if tt.err != "" {
				if err == nil || !strings.Contains(err.Error(), tt.err) {
					t.Fatalf("parseMachineRunObject() error = %v, want containing %q", err, tt.err)
				}
				return
			}
			if err != nil {
				t.Fatalf("parseMachineRunObject() error = %v", err)
			}
			if !reflect.DeepEqual(got, tt.want) {
				t.Fatalf("parseMachineRunObject() = %#v, want %#v", got, tt.want)
			}
		})
	}
}

func TestImmediateCommandResponseError(t *testing.T) {
	message := "machine is busy"
	tests := []struct {
		name     string
		response *puda.NATSMessage
		want     string
	}{
		{name: "no response"},
		{
			name: "successful response",
			response: &puda.NATSMessage{Response: &puda.CommandResponse{
				Status: puda.StatusSuccess,
			}},
		},
		{
			name: "error response without message",
			response: &puda.NATSMessage{Response: &puda.CommandResponse{
				Status: puda.StatusError,
			}},
			want: "unknown error",
		},
		{
			name: "error response with message",
			response: &puda.NATSMessage{Response: &puda.CommandResponse{
				Status:  puda.StatusError,
				Message: &message,
			}},
			want: message,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := immediateCommandResponseError(tt.response)
			if tt.want == "" && err != nil {
				t.Fatalf("immediateCommandResponseError() = %v, want nil", err)
			}
			if tt.want != "" && (err == nil || err.Error() != tt.want) {
				t.Fatalf("immediateCommandResponseError() = %v, want %q", err, tt.want)
			}
		})
	}
}

func TestQueueCommandResponseError(t *testing.T) {
	if err := queueCommandResponseError(nil); err == nil || err.Error() != "command returned no response data" {
		t.Fatalf("queueCommandResponseError(nil) = %v, want missing response error", err)
	}

	response := &puda.NATSMessage{Response: &puda.CommandResponse{Status: puda.StatusSuccess}}
	if err := queueCommandResponseError(response); err != nil {
		t.Fatalf("queueCommandResponseError(success) = %v, want nil", err)
	}
}

func TestEdgeCommandResultKeepsCodeAndData(t *testing.T) {
	message := "Tip not attached"
	code := "EXECUTION_ERROR"
	failed := &puda.NATSMessage{Response: &puda.CommandResponse{Status: puda.StatusError, Message: &message, Code: &code}}
	got := edgeCommandResult("first", failed, immediateCommandResponseError(failed))
	if got.Status != "error" || got.Error != message || got.Code != code {
		t.Fatalf("error result = %+v, want status error, message and code %s", got, code)
	}

	ok := &puda.NATSMessage{Response: &puda.CommandResponse{Status: puda.StatusSuccess, Data: map[string]interface{}{"A2": "MEA_cell_MTP"}}}
	got = edgeCommandResult("first", ok, nil)
	if got.Status != "ok" || got.Code != "" || got.Data["A2"] != "MEA_cell_MTP" {
		t.Fatalf("success result = %+v, want status ok with the command's data", got)
	}

	got = edgeCommandResult("first", nil, errors.New("no responders"))
	if got.Status != "error" || got.Code != "" || got.Data != nil {
		t.Fatalf("transport error result = %+v", got)
	}
}

func TestCatalogCommandSafetyUsesMatchingConfirmCommand(t *testing.T) {
	doc := "Move."
	catalog := nats.MachineCommands{
		Commands: "move()",
		Catalog: []nats.MachineCommand{
			{
				Name: "move", Signature: "()", Doc: &doc, DocPresent: true, SafetyPresent: true,
				Safety: &nats.MachineCommandSafety{
					Summary: "Motion risk.", Hazards: []string{"collision"}, Confirm: boolPointer(true),
				},
			},
		},
	}
	safety := catalogCommandSafety(catalog, "move")
	if safety == nil || !safety.Confirm || safety.Summary != "Motion risk." {
		t.Fatalf("safety=%+v", safety)
	}
	if catalogCommandSafety(catalog, "home") != nil {
		t.Fatal("unexpected safety for missing command")
	}
}

func TestConfirmMachineCommandSkippedWithYes(t *testing.T) {
	previous := machineYes
	machineYes = true
	defer func() { machineYes = previous }()

	cmd := &cobra.Command{}
	cmd.SetIn(strings.NewReader(""))
	err := confirmMachineCommand(cmd, puda.CommandRequest{
		Name:   "move",
		Safety: &puda.CommandSafety{Summary: "Motion risk.", Confirm: true},
	})
	if err != nil {
		t.Fatal(err)
	}
}

// Estop is a registered machine command with no confirmation flag.
func TestMachineEstopCommandRegisteredWithoutConfirmation(t *testing.T) {
	if cmd, _, err := machineCmd.Find([]string{"estop"}); err != nil || cmd != machineEstopCmd {
		t.Fatal("puda machine estop is not registered")
	}
	if machineEstopCmd.Flags().Lookup("yes") != nil {
		t.Fatal("estop must not have a confirmation flag")
	}
}
