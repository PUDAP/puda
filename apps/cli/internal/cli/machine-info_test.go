package cli

import (
	"bytes"
	"encoding/json"
	"io"
	"strings"
	"testing"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/spf13/cobra"
)

func TestParseMachineIDsAcceptsCommaSeparatedAndMultipleArgs(t *testing.T) {
	got := parseMachineIDs([]string{"first, biologic", "third"})
	want := []string{"first", "biologic", "third"}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("got=%v want=%v", got, want)
	}
}

// The agent-facing JSON of machine list and machine info: counts, host
// addresses, telemetry streams and livestreams as [] (never null), per-machine
// *_count fields in list, and livestream objects joined only by info.
func TestDiscoveryJSONShape(t *testing.T) {
	interval := 0.25
	results := []pudanats.PingResult{
		{MachineID: "first", Status: "pong", RunStatus: "busy", LatencyMS: 2.5, SDKVersion: "0.0.17", UptimeSeconds: 12.5, Description: "Gantry.",
			LocalIP: "192.168.1.10", TailscaleIP: "100.99.243.61", MagicDNS: "host.tailnet.ts.net",
			TlmStreams: []pudanats.TlmStream{
				{Name: "weight", Subject: "puda.first.tlm.stream.weight", Interval: &interval, Description: "Mass in grams"},
				{Name: "ctrl", Subject: "puda.first.tlm.stream.ctrl"},
			}},
		{MachineID: "biologic", Status: "pong"},
		{MachineID: "offline", Status: "error", Error: "timeout"},
	}
	byMachine := map[string][]pudanats.LivestreamRef{
		"first": {
			{Name: "deck", Host: "first", Description: "Deck view", URLs: pudanats.DeriveLivestreamURLs("first", "deck")},
			{Name: "room", Host: "lab", Description: "Lab overview", URLs: pudanats.DeriveLivestreamURLs("lab", "room")},
		},
	}

	var buf bytes.Buffer
	if err := writeInfoResults(&buf, results, byMachine, false); err != nil {
		t.Fatal(err)
	}
	var info struct {
		Results   []infoResultJSON `json:"results"`
		Count     int              `json:"count"`
		Responded int              `json:"responded"`
		Failed    int              `json:"failed"`
	}
	if err := json.Unmarshal(buf.Bytes(), &info); err != nil {
		t.Fatalf("info is not JSON: %v\n%s", err, buf.String())
	}
	first := info.Results[0]
	if info.Count != 3 || info.Responded != 2 || info.Failed != 1 || first.Description != "Gantry." || info.Results[2].Error != "timeout" {
		t.Fatalf("info=%s", buf.String())
	}
	if first.LocalIP != "192.168.1.10" || first.TailscaleIP != "100.99.243.61" || first.MagicDNS != "host.tailnet.ts.net" {
		t.Fatalf("host addresses=%+v", first)
	}
	if s := first.TlmStreams; len(s) != 2 || s[0].Name != "weight" || s[0].Interval == nil || *s[0].Interval != 0.25 || s[1].Interval != nil {
		t.Fatalf("tlm_streams=%+v", s)
	}
	if len(first.Livestreams) != 2 || first.Livestreams[0].URLs.HLS != "http://first:8888/deck/" {
		t.Fatalf("livestreams=%+v", first.Livestreams)
	}
	for _, other := range info.Results[1:] {
		if other.TlmStreams == nil || len(other.TlmStreams) != 0 || other.Livestreams == nil || len(other.Livestreams) != 0 {
			t.Fatalf("%s: want empty lists, got %s", other.MachineID, buf.String())
		}
	}

	buf.Reset()
	if err := writeListResults(&buf, results[:2], byMachine, false); err != nil {
		t.Fatal(err)
	}
	var list struct {
		Machines []listedMachine `json:"machines"`
		Count    int             `json:"count"`
	}
	if err := json.Unmarshal(buf.Bytes(), &list); err != nil {
		t.Fatalf("list is not JSON: %v\n%s", err, buf.String())
	}
	want := listedMachine{MachineID: "first", Description: "Gantry.", LocalIP: "192.168.1.10", TailscaleIP: "100.99.243.61", MagicDNS: "host.tailnet.ts.net", TlmStreamCount: 2, LivestreamCount: 2}
	if list.Count != 2 || list.Machines[0] != want || list.Machines[1] != (listedMachine{MachineID: "biologic"}) {
		t.Fatalf("list=%s", buf.String())
	}
	for _, field := range []string{`"tlm_stream_count": 0`, `"livestream_count": 0`} {
		if !strings.Contains(buf.String(), field) {
			t.Fatalf("list JSON must include %s for every machine:\n%s", field, buf.String())
		}
	}
	if strings.Contains(buf.String(), `"livestreams"`) || strings.Contains(buf.String(), `"urls"`) {
		t.Fatalf("list JSON must not join livestream objects:\n%s", buf.String())
	}
}

func TestDiscoveryCompatibilityPreservesOutput(t *testing.T) {
	for _, list := range []bool{true, false} {
		for _, human := range []bool{true, false} {
			results := []pudanats.PingResult{
				{MachineID: "current", Status: "pong", SDKVersion: "0.1.0", ProtocolVersion: "1.0"},
				{MachineID: "legacy", Status: "pong", SDKVersion: "0.0.23"},
				{MachineID: "future", Status: "pong", ProtocolVersion: "2.0"},
			}
			var out, stderr, expected bytes.Buffer
			cmd := &cobra.Command{}
			cmd.SetOut(&out)
			cmd.SetErr(&stderr)
			if list {
				_ = writeListResults(&expected, results, nil, human)
			} else {
				_ = writeInfoResults(&expected, results, nil, human)
			}
			if err := writeMachineDiscovery(cmd, results, nil, human, list); err != nil {
				t.Fatal(err)
			}
			if out.String() != expected.String() {
				t.Fatalf("output changed: %s", out.String())
			}
			want := "warning: machine legacy speaks edge protocol none; this CLI supports 1.x (update the edge's PUDA SDK)\n" +
				"warning: machine future speaks edge protocol 2.0; this CLI supports 1.x (update the edge's PUDA SDK)\n"
			if stderr.String() != want {
				t.Fatalf("stderr warnings: %q", stderr.String())
			}
		}
	}
}

func TestDiscoveryNoPongNoCompatibilityWarning(t *testing.T) {
	for _, results := range [][]pudanats.PingResult{nil, {{MachineID: "offline", Status: "timeout"}}} {
		var stderr bytes.Buffer
		cmd := &cobra.Command{}
		cmd.SetOut(io.Discard)
		cmd.SetErr(&stderr)
		if err := writeMachineDiscovery(cmd, results, nil, false, false); err != nil {
			t.Fatal(err)
		}
		if stderr.Len() != 0 {
			t.Fatalf("false warning: %s", stderr.String())
		}
	}
}
