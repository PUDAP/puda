package cli

import (
	"bytes"
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/nats"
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
