package config

import "testing"

func TestParseCanKeepConsumersForOfflineTesting(t *testing.T) {
	cfg, err := Parse([]string{"--cleanup-consumers=false"})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.CleanupConsumers {
		t.Fatal("cleanup should be disabled")
	}
}

func TestValidateRejectsInvalidSettings(t *testing.T) {
	tests := [][]string{{"--edges", "0"}, {"--start-index", "0"}, {"--mode", "invalid"}, {"--scenario", "invalid"}, {"--mode", "multiplexed", "--connections", "0"}, {"--heartbeat-interval", "0s"}, {"--queue-fetch-wait", "0s"}, {"--command-interval", "-1s"}, {"--scenario", "telemetry", "--command-interval", "5s"}}
	for _, args := range tests {
		if _, err := Parse(args); err == nil {
			t.Fatalf("Parse(%v) succeeded, want error", args)
		}
	}
}

func TestRedactedServersHideCredentials(t *testing.T) {
	got := RedactedServers([]string{"nats://user:secret@nats.example:4222", "nats://plain:4222"})
	if got[0] != "nats://REDACTED@nats.example:4222" || got[1] != "nats://plain:4222" {
		t.Fatalf("redacted=%v", got)
	}
}
