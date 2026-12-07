package nats

import (
	"errors"
	"strings"
	"testing"

	natsio "github.com/nats-io/nats.go"
)

type fakeStreams map[string]*natsio.StreamInfo

func (f fakeStreams) StreamInfo(name string, _ ...natsio.JSOpt) (*natsio.StreamInfo, error) {
	if info, ok := f[name]; ok {
		if info == nil {
			return nil, errors.New("permissions violation")
		}
		return info, nil
	}
	return nil, natsio.ErrStreamNotFound
}

func allStreams(replicas int, cluster *natsio.ClusterInfo) fakeStreams {
	streams := fakeStreams{}
	for _, spec := range pudaResourceSpecs {
		if !spec.required {
			continue
		}
		name := spec.name
		if spec.kind == "kv" {
			name = "KV_" + name
		}
		streams[name] = &natsio.StreamInfo{Config: natsio.StreamConfig{Name: name, Replicas: replicas}, Cluster: cluster}
	}
	return streams
}

func resourceByName(t *testing.T, puda PUDAHealth, name string) PUDAResource {
	t.Helper()
	for _, resource := range puda.Resources {
		if resource.Name == name {
			return resource
		}
	}
	t.Fatalf("resource %s missing from %+v", name, puda.Resources)
	return PUDAResource{}
}

func issueCodes(issues []HealthIssue) string {
	codes := make([]string, 0, len(issues))
	for _, issue := range issues {
		codes = append(codes, issue.Severity+":"+issue.Code+":"+issue.Target)
	}
	return strings.Join(codes, ",")
}

func okReport(clusterName string) HealthReport {
	return summarizeHealth([]ServerHealth{
		{URL: "nats://n1:4222", Status: "ok", ID: "N1", Cluster: clusterName, Version: "2.15.3", JetStream: true},
	}, JetStreamHealth{Status: "ok", OK: true})
}

func pudaReport(cluster string, streams fakeStreams) HealthReport {
	return applyPUDAHealth(okReport(cluster), checkPUDAResources(streams))
}

// Resource state maps to one overall status and one issue per cause.
func TestPUDAResourceHealth(t *testing.T) {
	healthy := &natsio.ClusterInfo{Leader: "nats1", Replicas: []*natsio.PeerInfo{{Name: "nats2", Current: true}, {Name: "nats3", Current: true}}}
	behind := func() *natsio.StreamInfo {
		return &natsio.StreamInfo{Config: natsio.StreamConfig{Replicas: 3}, Cluster: &natsio.ClusterInfo{Leader: "nats1", Replicas: []*natsio.PeerInfo{{Name: "nats2", Current: true}, {Name: "nats3", Offline: true}}}}
	}
	with := func(streams fakeStreams, change func(fakeStreams)) fakeStreams { change(streams); return streams }
	for _, tc := range []struct {
		name   string
		report HealthReport
		status string
		issues string
		check  func(t *testing.T, report HealthReport, issues []HealthIssue)
	}{
		{name: "all present standalone", report: pudaReport("", allStreams(1, nil)), status: HealthOK,
			check: func(t *testing.T, report HealthReport, _ []HealthIssue) {
				// Optional, on-demand resources may be missing without any issue.
				if report.PUDA.Status != "ok" || resourceByName(t, report.PUDA, "LIVESTREAMS").Status != ResourceMissing {
					t.Fatalf("puda=%+v", report.PUDA)
				}
			}},
		{name: "missing", report: pudaReport("", with(allStreams(1, nil), func(s fakeStreams) { delete(s, "COMMAND_QUEUE"); delete(s, "KV_MACHINE_STATE") })),
			status: HealthUnhealthy, issues: "unhealthy:puda_resources_missing:COMMAND_QUEUE,MACHINE_STATE",
			check: func(t *testing.T, report HealthReport, issues []HealthIssue) {
				if report.PUDA.Reason != "resources_unavailable" || !strings.Contains(issues[0].NextStep, "NATS_URL=nats://n1:4222 REPLICAS=1 ./setup_streams.sh") || issues[0].Source != "puda.resources[0],puda.resources[3]" {
					t.Fatalf("puda=%+v issue=%+v", report.PUDA, issues[0])
				}
			}},
		{name: "single replica in cluster", report: pudaReport("puda", allStreams(1, &natsio.ClusterInfo{Leader: "nats1", Replicas: []*natsio.PeerInfo{}})),
			status: HealthDegraded,
			check: func(t *testing.T, report HealthReport, issues []HealthIssue) {
				if report.PUDA.Reason != "resources_degraded" || len(issues) != 1 || issues[0].Code != "puda_resources_under_replicated" || strings.Count(issues[0].Target, ",") != 6 || !strings.Contains(issues[0].NextStep, "REPLICAS=3 ./setup_streams.sh") {
					t.Fatalf("puda=%+v issues=%+v", report.PUDA, issues)
				}
			}},
		{name: "no leader and lagging replicas", report: pudaReport("puda", with(allStreams(3, healthy), func(s fakeStreams) {
			s["COMMAND_QUEUE"] = &natsio.StreamInfo{Config: natsio.StreamConfig{Replicas: 3}, Cluster: &natsio.ClusterInfo{Leader: "", Replicas: []*natsio.PeerInfo{{Name: "nats2", Offline: true}}}}
			s["RESPONSE_QUEUE"], s["KV_MACHINE_STATE"] = behind(), behind()
		})), status: HealthUnhealthy,
			// One node behind on several resources is one issue listing them all.
			issues: "unhealthy:puda_resource_no_leader:COMMAND_QUEUE,degraded:puda_resource_replica_lagging:RESPONSE_QUEUE,MACHINE_STATE",
			check: func(t *testing.T, report HealthReport, issues []HealthIssue) {
				lagging := resourceByName(t, report.PUDA, "RESPONSE_QUEUE")
				if lagging.Status != ResourceReplicaLagging || strings.Join(lagging.LaggingReplicas, ",") != "nats3" || issues[1].Source != "puda.resources[1],puda.resources[3]" {
					t.Fatalf("lagging=%+v issues=%+v", lagging, issues)
				}
			}},
		{name: "minority of replicas is no quorum", // the old leader still claims leadership
			report: pudaReport("puda", allStreams(3, &natsio.ClusterInfo{Leader: "nats1", Replicas: []*natsio.PeerInfo{{Name: "nats2", Offline: true}, {Name: "nats3", Offline: true}}})),
			status: HealthUnhealthy,
			check: func(t *testing.T, _ HealthReport, issues []HealthIssue) {
				if len(issues) != 1 || issues[0].Code != "puda_resource_no_quorum" || strings.Count(issues[0].Target, ",") != 6 || !strings.Contains(issues[0].Detail, "nats2, nats3") {
					t.Fatalf("issues=%+v", issues)
				}
			}},
		{name: "unreadable keeps the error in its field", report: pudaReport("", with(allStreams(1, nil), func(s fakeStreams) { s["RESPONSE_QUEUE"] = nil })),
			status: HealthUnhealthy, issues: "unhealthy:puda_resource_unreadable:RESPONSE_QUEUE",
			check: func(t *testing.T, _ HealthReport, issues []HealthIssue) {
				if issues[0].Detail != "" || issues[0].Source != "puda.resources[1].error" {
					t.Fatalf("issue=%+v", issues[0])
				}
			}},
		{name: "not checked does not change status",
			report: applyPUDAHealth(summarizeHealth([]ServerHealth{{URL: "nats://n1:4222", Status: "ok", ID: "N1"}}, JetStreamHealth{Status: "failed", Reason: "jetstream_error", Error: "boom"}), PUDAHealth{Status: "not_checked", Reason: "jetstream_unavailable"}),
			status: HealthUnhealthy, issues: "unhealthy:jetstream_unavailable:local",
			check: func(t *testing.T, report HealthReport, _ []HealthIssue) {
				if report.PUDA.Status != "not_checked" || report.PUDA.Resources == nil {
					t.Fatalf("puda=%+v", report.PUDA)
				}
			}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			issues := BuildIssues(tc.report)
			if tc.report.Status != tc.status || (tc.issues != "" || tc.status == HealthOK) && issueCodes(issues) != tc.issues {
				t.Fatalf("status=%s issues=%s", tc.report.Status, issueCodes(issues))
			}
			tc.check(t, tc.report, issues)
		})
	}
}

func TestConsumerLimitAdvisoryOnlyOn215(t *testing.T) {
	streams := allStreams(1, nil)
	streams["COMMAND_QUEUE"].State.Consumers = 950
	report := applyPUDAHealth(okReport(""), checkPUDAResources(streams))
	issues := BuildIssues(report)
	if report.Status != HealthOK || issueCodes(issues) != "advisory:puda_consumer_limit_near:COMMAND_QUEUE" {
		t.Fatalf("status=%s issues=%s", report.Status, issueCodes(issues))
	}
	report.Servers[0].Version = "2.12.2"
	if issues := BuildIssues(report); len(issues) != 0 {
		t.Fatalf("pre-2.15 servers have no default limit, issues=%s", issueCodes(issues))
	}
	streams["COMMAND_QUEUE"].Config.MaxConsumers = 5000
	report = applyPUDAHealth(okReport(""), checkPUDAResources(streams))
	if issues := BuildIssues(report); len(issues) != 0 {
		t.Fatalf("explicit stream limit, issues=%s", issueCodes(issues))
	}
}

func TestEndpointIssuesSeverityAndSource(t *testing.T) {
	report := summarizeHealth([]ServerHealth{
		{URL: "nats://n1:4222", Status: "ok", ID: "N1", Cluster: "puda"},
		{URL: "nats://10.0.0.3:4222", Status: "error", Error: "nats: no servers available for connection"},
		{URL: "tls://n4:4443", Status: "error", Error: "tls: failed to verify certificate: x509: unknown authority"},
	}, JetStreamHealth{Status: "ok", OK: true})
	issues := BuildIssues(report)
	if got := issueCodes(issues); got != "degraded:endpoint_unreachable:nats://10.0.0.3:4222,degraded:endpoint_tls_error:tls://n4:4443" {
		t.Fatalf("issues=%s", got)
	}
	if issues[0].Source != "servers[1].error" || !strings.Contains(issues[0].NextStep, "ip route get 10.0.0.3") || !strings.Contains(issues[0].NextStep, "grep 4222") {
		t.Fatalf("issue=%+v", issues[0])
	}

	down := summarizeHealth([]ServerHealth{{URL: "nats://n1:4222", Status: "error", Error: "refused"}}, JetStreamHealth{Status: "not_checked", Reason: "nats_unreachable"})
	if got := issueCodes(BuildIssues(down)); got != "unhealthy:endpoint_unreachable:nats://n1:4222" {
		t.Fatalf("all endpoints down issues=%s", got)
	}
}

func TestEveryNonOKStatusHasMatchingIssue(t *testing.T) {
	reports := []HealthReport{
		summarizeHealth([]ServerHealth{{URL: "nats://a:4222", Status: "ok", ID: "A", Cluster: "east"}, {URL: "nats://b:4222", Status: "ok", ID: "B", Cluster: "west"}}, JetStreamHealth{Status: "ok", OK: true}),
		summarizeHealth([]ServerHealth{{URL: "nats://a:4222", Status: "ok", ID: "A"}}, JetStreamHealth{Status: "failed", Reason: "jetstream_no_quorum", Error: "JetStream system temporarily unavailable"}),
	}
	for _, report := range reports {
		issues := BuildIssues(report)
		found := false
		for _, issue := range issues {
			found = found || issue.Severity == report.Status
		}
		if report.Status == HealthOK || !found {
			t.Fatalf("status=%s issues=%s", report.Status, issueCodes(issues))
		}
	}
	if issues := BuildIssues(reports[1]); issues[0].Code != "jetstream_no_quorum" || !strings.Contains(issues[0].NextStep, "Start the stopped NATS nodes") {
		t.Fatalf("issues=%+v", issues)
	}
}

func TestGatewayIssuesNeverUnhealthy(t *testing.T) {
	report := okReport("puda")
	report.Gateways = summarizeGateways([]probe{
		{server: ServerHealth{URL: "nats://remote:4222", Status: "error", Error: "timeout"}, js: JetStreamHealth{Status: "not_checked"}},
	})
	issues := BuildIssues(report)
	if got := issueCodes(issues); got != "degraded:gateway_endpoint_unreachable:nats://remote:4222" || issues[0].Source != "gateways[0].servers[0].error" {
		t.Fatalf("issues=%s %+v", got, issues)
	}
}
