package puda

import (
	"fmt"
	"math"
	"strings"
	"testing"
	"time"
)

func TestParseWaitDuration(t *testing.T) {
	tests := []struct {
		name    string
		params  map[string]interface{}
		want    time.Duration
		wantErr string
	}{
		{name: "integer seconds", params: map[string]interface{}{"seconds": float64(5)}, want: 5 * time.Second},
		{name: "fractional seconds", params: map[string]interface{}{"seconds": 0.5}, want: 500 * time.Millisecond},
		{name: "zero", params: map[string]interface{}{"seconds": float64(0)}, want: 0},
		{name: "native int", params: map[string]interface{}{"seconds": 2}, want: 2 * time.Second},
		{name: "missing", params: map[string]interface{}{}, wantErr: "required parameter seconds is missing"},
		{name: "nil params", params: nil, wantErr: "required parameter seconds is missing"},
		{name: "string", params: map[string]interface{}{"seconds": "5"}, wantErr: "must be a number"},
		{name: "negative", params: map[string]interface{}{"seconds": float64(-1)}, wantErr: "greater than or equal to 0"},
		{name: "nan", params: map[string]interface{}{"seconds": math.NaN()}, wantErr: "finite number"},
		{name: "inf", params: map[string]interface{}{"seconds": math.Inf(1)}, wantErr: "finite number"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got, err := ParseWaitDuration(test.params)
			if test.wantErr != "" {
				if err == nil || !strings.Contains(err.Error(), test.wantErr) {
					t.Fatalf("error = %v, want %q", err, test.wantErr)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if got != test.want {
				t.Fatalf("duration = %s, want %s", got, test.want)
			}
		})
	}
}

// Step numbers start at 1 and may repeat for parallel commands; wait needs
// only params.seconds and cannot share a step with a command on its machine.
func TestValidateCommandStructure(t *testing.T) {
	seconds := func(n float64) map[string]interface{} { return map[string]interface{}{"seconds": n} }
	for _, tc := range []struct {
		name     string
		commands []CommandRequest
		want     string // "index:field:message fragment", empty for valid
	}{
		{"steps must start at 1", []CommandRequest{
			{Name: "home", MachineID: "machine-1", StepNumber: 0},
			{Name: "move", MachineID: "machine-1", StepNumber: 1},
		}, "0:step_number:start at 1"},
		{"parallel commands", []CommandRequest{
			{Name: "home", MachineID: "machine-1", StepNumber: 1},
			{Name: "home", MachineID: "machine-2", StepNumber: 1},
			{Name: "move", MachineID: "machine-1", StepNumber: 2},
		}, ""},
		{"wait without machine", []CommandRequest{
			{Name: "wait", StepNumber: 1, Params: seconds(2)},
			{Name: "home", MachineID: "machine-1", StepNumber: 2},
		}, ""},
		{"wait without seconds", []CommandRequest{{Name: "wait", StepNumber: 1}}, "0:params.seconds:missing"},
		{"wait with unknown params", []CommandRequest{
			{Name: "wait", StepNumber: 1, Params: map[string]interface{}{"seconds": float64(1), "milliseconds": float64(500)}},
		}, "0:params.milliseconds:"},
		{"wait with kwargs", []CommandRequest{{Name: "wait", StepNumber: 1, Params: seconds(1), Kwargs: seconds(1)}}, "0:kwargs:"},
		{"wait and command for one machine in one step", []CommandRequest{
			{Name: "home", MachineID: "machine-1", StepNumber: 1},
			{Name: "wait", MachineID: "machine-1", StepNumber: 1, Params: seconds(1)},
		}, "1:step_number:duplicates"},
		{"wait for some machines in a parallel step", []CommandRequest{
			{Name: "wait", MachineID: "machine-1", StepNumber: 1, Params: seconds(5)},
			{Name: "home", MachineID: "machine-2", StepNumber: 1},
		}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			errors := ValidateCommandStructure(tc.commands)
			if tc.want == "" {
				if len(errors) != 0 {
					t.Fatalf("errors = %+v", errors)
				}
				return
			}
			want := strings.SplitN(tc.want, ":", 3)
			if len(errors) != 1 || fmt.Sprint(errors[0].CommandIndex) != want[0] || errors[0].Field != want[1] || !strings.Contains(errors[0].Message, want[2]) {
				t.Fatalf("errors = %+v, want %s", errors, tc.want)
			}
		})
	}
}
