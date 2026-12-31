package cli

import (
	"bytes"
	"encoding/json"
	"reflect"
	"testing"
	"time"
)

// One machine returns its bare state; several return the snapshot, which
// never encodes an offline status.
func TestMachineStateOutputShape(t *testing.T) {
	state := json.RawMessage(`{"timestamp":"2026-06-11T03:45:42Z","state":"idle","run_id":null}`)
	snapshot := machineStateSnapshot{
		Machines: map[string]machineStateResult{
			"first":    {OK: true, State: state},
			"biologic": {OK: true, State: json.RawMessage(`{"state":"running"}`)},
		},
		Count:     2,
		FetchedAt: time.Date(2026, 6, 11, 4, 20, 23, 0, time.UTC),
	}
	if got := machineStateOutput(snapshot, []string{"first"}); !reflect.DeepEqual(got, state) {
		t.Fatalf("single machine = %#v, want its state", got)
	}
	got := machineStateOutput(snapshot, []string{"biologic", "first"})
	if !reflect.DeepEqual(got, snapshot) {
		t.Fatalf("several machines = %#v, want snapshot", got)
	}
	encoded, err := json.Marshal(got)
	if err != nil || bytes.Contains(encoded, []byte(`"online"`)) {
		t.Fatalf("snapshot %s (%v)", encoded, err)
	}
}

func TestMachineStateHumanListsRunningCommandsFirst(t *testing.T) {
	snapshot := machineStateSnapshot{Machines: map[string]machineStateResult{
		"m": {OK: true, State: json.RawMessage(`{"timestamp":"T2","state":"busy","run_id":"R","last_error":null,"channels":{"1":{}},"running":[
			{"name":"OCV","params":{"channel":1},"step_number":1,"run_id":"R","command_id":"a","started_at":"T0"},
			{"name":"OCV","params":{"channel":2},"step_number":2,"run_id":"R","command_id":"b","started_at":"T1"}]}`)},
		"n": {OK: true, State: json.RawMessage(`{"timestamp":"T3","state":"error","run_id":null,"last_error":"broke"}`)},
	}}
	var out bytes.Buffer
	if err := writeMachineStateHuman(&out, snapshot, []string{"m", "n"}); err != nil {
		t.Fatal(err)
	}
	want := `m: busy, run R (updated T2)
  step 1 OCV {"channel":1} started T0
  step 2 OCV {"channel":2} started T1
  {
    "channels": {
      "1": {}
    }
  }
n: error (updated T3)
  last error: broke
`
	if out.String() != want {
		t.Fatalf("got:\n%s\nwant:\n%s", out.String(), want)
	}
}
