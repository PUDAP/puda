package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
)

// Edges that replied are still evaluated when discovery also reported an error.
func TestHealthCompatibilityKeepsRespondersOnDiscoveryError(t *testing.T) {
	pongs := []pudanats.PingResult{{MachineID: "edge", Status: "pong", SDKVersion: "0.0.22"}}
	result := evaluateHealthCompatibility(pongs, errors.New("nats: permissions violation"))
	if len(result.Machines) != 1 || result.Machines[0].MachineID != "edge" {
		t.Fatalf("responders dropped: %+v", result)
	}
	if result.Status == "not_checked" || result.Reason != "discovery_incomplete" || !strings.Contains(result.Error, "permissions violation") {
		t.Fatalf("partial discovery not identified: %+v", result)
	}
}

// Existing JSON fields stay; brokers lists each server ID with its endpoints.
func TestWriteHealthReportJSONKeepsEndpointFieldsAndAddsBrokers(t *testing.T) {
	report := pudanats.HealthReport{
		Status:  pudanats.HealthOK,
		Cluster: pudanats.ClusterHealth{Configured: 2, Reachable: 2, Brokers: []pudanats.BrokerHealth{{ID: "NSAME", Endpoints: []string{"nats://a:4222", "nats://b:4222"}}}, Discovered: []string{"nats://a:4222", "nats://b:4222"}},
	}
	var out bytes.Buffer
	if err := writeHealthReport(&out, report, false); err != nil {
		t.Fatal(err)
	}
	var decoded struct {
		Servers []any `json:"servers"`
		Cluster struct {
			Configured *int     `json:"configured"`
			Reachable  *int     `json:"reachable"`
			Discovered []string `json:"discovered"`
			Brokers    []struct {
				ID        string   `json:"id"`
				Endpoints []string `json:"endpoints"`
			} `json:"brokers"`
		} `json:"cluster"`
	}
	if err := json.Unmarshal(out.Bytes(), &decoded); err != nil {
		t.Fatal(err)
	}
	c := decoded.Cluster
	if decoded.Servers == nil || c.Configured == nil || *c.Configured != 2 || c.Reachable == nil || *c.Reachable != 2 || len(c.Discovered) != 2 || len(c.Brokers) != 1 || c.Brokers[0].ID != "NSAME" || len(c.Brokers[0].Endpoints) != 2 {
		t.Fatalf("json=%s", out.String())
	}
}
