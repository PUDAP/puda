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
