package nats

import (
	"encoding/json"
	"fmt"
	"net"
	"strings"
	"testing"
	"time"
)

var jsOK = JetStreamHealth{Status: "ok", OK: true}

// Local status rules: any unreachable endpoint or split cluster name degrades;
// a JetStream failure is unhealthy.
func TestSummarizeHealthStatus(t *testing.T) {
	for _, tc := range []struct {
		name       string
		servers    []ServerHealth
		js         JetStreamHealth
		status     string
		reachable  int
		cluster    string
		discovered string
	}{
		{"ok", []ServerHealth{
			{URL: "nats://a:4222", Status: "ok", Cluster: "puda", DiscoveredServers: []string{"nats://b:4222"}},
			{URL: "nats://b:4222", Status: "ok", Cluster: "puda"},
		}, jsOK, HealthOK, 2, "puda", "nats://a:4222,nats://b:4222"},
		{"endpoint down", []ServerHealth{
			{URL: "nats://a:4222", Status: "ok", Cluster: "puda", ID: "NSAME"},
			{URL: "nats://b:4222", Status: "error", Error: "connection refused"},
		}, jsOK, HealthDegraded, 1, "puda", ""},
		{"jetstream fails", []ServerHealth{{URL: "nats://a:4222", Status: "ok", Cluster: "puda"}},
			JetStreamHealth{Error: "JetStream not enabled"}, HealthUnhealthy, 1, "puda", ""},
		{"cluster names disagree", []ServerHealth{
			{URL: "nats://a:4222", Status: "ok", Cluster: "alpha"},
			{URL: "nats://b:4222", Status: "ok", Cluster: "beta"},
		}, jsOK, HealthDegraded, 2, "alpha,beta", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			report := summarizeHealth(tc.servers, tc.js)
			c := report.Cluster
			if report.Status != tc.status || c.Reachable != tc.reachable || c.Configured != len(tc.servers) || c.Name != tc.cluster {
				t.Fatalf("report=%+v", report)
			}
			if tc.discovered != "" && strings.Join(c.Discovered, ",") != tc.discovered {
				t.Fatalf("discovered=%v", c.Discovered)
			}
			// Failed endpoints stay in the report with their error.
			for i, server := range tc.servers {
				if report.Servers[i].Error != server.Error {
					t.Fatalf("servers=%+v", report.Servers)
				}
			}
		})
	}
}

func brokerSummary(brokers []BrokerHealth) string {
	parts := make([]string, 0, len(brokers))
	for _, b := range brokers {
		parts = append(parts, b.ID+"="+strings.Join(b.Endpoints, ","))
	}
	return strings.Join(parts, ";")
}

// Brokers are identified by server ID, never by name; reachable endpoints
// without an ID are counted, not grouped.
func TestBrokersAreGroupedByServerID(t *testing.T) {
	for _, tc := range []struct {
		name         string
		servers      []ServerHealth
		brokers      string
		unidentified int
	}{
		{"same ID over two addresses", []ServerHealth{
			{URL: "nats://192.168.1.10:4222", Status: "ok", Name: "nats", ID: "NSAME"},
			{URL: "nats://100.64.0.10:4222", Status: "ok", Name: "nats", ID: "NSAME"},
		}, "NSAME=nats://192.168.1.10:4222,nats://100.64.0.10:4222", 0},
		{"distinct IDs same name", []ServerHealth{
			{URL: "nats://a:4222", Status: "ok", Name: "nats", ID: "NONE"},
			{URL: "nats://b:4222", Status: "ok", Name: "nats", ID: "NTWO"},
		}, "NONE=nats://a:4222;NTWO=nats://b:4222", 0},
		{"missing IDs and failed endpoints", []ServerHealth{
			{URL: "nats://lan:4222", Status: "ok", ID: "NSAME", Name: "nats1"},
			{URL: "nats://other:4222", Status: "ok", ID: "NOTHER", Name: "nats1"},
			{URL: "nats://ts:4222", Status: "ok", ID: "NSAME", Name: "nats1"},
			{URL: "nats://down:4222", Status: "error", ID: "NSAME"},
			{URL: "nats://a:4222", Status: "ok", Name: "nats1"},
			{URL: "nats://b:4222", Status: "ok", Name: "nats1"},
		}, "NSAME=nats://lan:4222,nats://ts:4222;NOTHER=nats://other:4222", 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := summarizeHealth(tc.servers, jsOK).Cluster
			if got := brokerSummary(c.Brokers); got != tc.brokers || c.UnidentifiedEndpoints != tc.unidentified {
				t.Fatalf("brokers=%s unidentified=%d", got, c.UnidentifiedEndpoints)
			}
		})
	}
}

// Gateways are grouped by remote cluster and only ever degrade the local status.
func TestGatewayStatus(t *testing.T) {
	ok := func(url, cluster, id string, streams int) probe {
		return probe{server: ServerHealth{URL: url, Status: "ok", Cluster: cluster, ID: id}, js: JetStreamHealth{Status: "ok", OK: true, Streams: streams}}
	}
	down := func(url string) probe {
		return probe{server: ServerHealth{URL: url, Status: "error", Error: "timeout"}}
	}
	for _, tc := range []struct {
		name     string
		probes   []probe
		gateways string // cluster:status:reachable/configured:brokers:streams
		status   string
	}{
		{"grouped by remote cluster", []probe{ok("nats://b1:4222", "imre", "", 3), ok("nats://b2:4222", "imre", "", 3), ok("nats://c1:4222", "ntu", "", 1)},
			"imre:ok:2/2:0:3,ntu:ok:1/1:0:1", HealthOK},
		{"remote name is not a local split", []probe{ok("nats://b:4222", "imre", "", 0)}, "imre:ok:1/1:0:0", HealthOK},
		{"unknown failure joins the single remote", []probe{ok("nats://b1:4222", "imre", "", 0), down("nats://b2:4222")},
			"imre:degraded:1/2:0:0", HealthDegraded},
		{"remote down", []probe{down("nats://b:4222")}, ":unhealthy:0/1:0:0", HealthDegraded},
		{"brokers counted by ID", []probe{ok("nats://c:4222", "imre", "NREMOTE", 0), ok("nats://d:4222", "imre", "NREMOTE", 0)},
			"imre:ok:2/2:1:0", HealthOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			report := summarizeHealth([]ServerHealth{{URL: "nats://a:4222", Status: "ok", Cluster: "bears"}}, jsOK)
			report.Gateways = summarizeGateways(tc.probes)
			report = applyGatewayStatus(report)
			got := make([]string, 0, len(report.Gateways))
			for _, g := range report.Gateways {
				got = append(got, fmt.Sprintf("%s:%s:%d/%d:%d:%d", g.Cluster, g.Status, g.Reachable, g.Configured, len(g.Brokers), g.JetStream.Streams))
			}
			if strings.Join(got, ",") != tc.gateways || report.Status != tc.status {
				t.Fatalf("status=%s gateways=%s", report.Status, strings.Join(got, ","))
			}
		})
	}
}

func TestCheckHealthUnreachableGatewayIsDegraded(t *testing.T) {
	report, err := CheckHealth("nats://127.0.0.1:1", "nats://127.0.0.1:2", 200*time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	if report.Status != HealthUnhealthy {
		t.Fatalf("local down should stay unhealthy, got %s", report.Status)
	}
}

// The transport error belongs to the server; dependent checks only say not_checked.
func TestUnreachableDependentChecksAreNotChecked(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	url := "nats://" + listener.Addr().String()
	listener.Close()
	report, err := CheckHealth(url, url, 100*time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	data, _ := json.Marshal(report)
	var fields map[string]json.RawMessage
	json.Unmarshal(data, &fields)
	var js map[string]any
	json.Unmarshal(fields["jetstream"], &js)
	if js["status"] != "not_checked" || js["reason"] != "nats_unreachable" || js["error"] != nil {
		t.Fatalf("dependent JetStream check must not repeat transport error: %s", data)
	}
	if report.Gateways[0].JetStream != report.JetStream {
		t.Fatalf("gateway dependent check differs: %s", data)
	}
	server, dependent := ProbeServer(url, 100*time.Millisecond)
	dep, _ := json.Marshal(dependent)
	if server.Error == "" || strings.Contains(string(dep), server.Error) {
		t.Fatalf("root error must only be on server: %+v %s", server, dep)
	}
}
