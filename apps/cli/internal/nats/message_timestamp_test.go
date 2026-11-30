package nats

import (
	"regexp"
	"testing"
	"time"
)

func TestGetCurrentTimestampHasNanoseconds(t *testing.T) {
	got := GetCurrentTimestamp()
	if !regexp.MustCompile(`^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}Z$`).MatchString(got) {
		t.Fatalf("GetCurrentTimestamp() = %q, want YYYY-MM-DDTHH:MM:SS.nnnnnnnnnZ", got)
	}
	parsed, err := time.Parse(time.RFC3339Nano, got)
	if err != nil || time.Since(parsed) > time.Minute || time.Since(parsed) < -time.Minute {
		t.Fatalf("GetCurrentTimestamp() = %q does not parse as now: %v", got, err)
	}
	if a, b := GetCurrentTimestamp(), GetCurrentTimestamp(); a == b {
		t.Fatalf("two consecutive timestamps are equal: %q", a)
	}
}
