package fleet

import (
	"strings"
	"testing"
)

// IDs are deterministic, consecutive from the start index, and use a
// sanitized lowercase prefix.
func TestIDs(t *testing.T) {
	if got := strings.Join(IDs("load", 10001, 3), ","); got != "load-10001,load-10002,load-10003" {
		t.Fatalf("got %s", got)
	}
	if got := IDs("Lab.Edge", 1, 1); got[0] != "lab-edge-1" {
		t.Fatalf("got %q", got[0])
	}
}
