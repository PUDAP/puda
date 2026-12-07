package nats

import (
	"errors"
	"strings"
	"testing"
	"time"

	natsio "github.com/nats-io/nats.go"
)

// A pong is accepted only with status "pong" and a machine ID.
func TestParsePong(t *testing.T) {
	pong, ok := parsePong([]byte(`{"status":"pong","machine_id":"test-1","timestamp":"2026-08-27T07:23:56Z","sdk_version":"0.1.0","protocol_version":"1.0","uptime_seconds":12.5,"run_status":"busy","description":"Software-only test machine.","local_ip":"192.168.1.10","tailscale_ip":"100.99.243.61","magicdns":"host.tailnet.ts.net"}`))
	if !ok {
		t.Fatal("valid pong rejected")
	}
	if pong.MachineID != "test-1" || pong.SDKVersion != "0.1.0" || pong.ProtocolVersion != "1.0" || pong.UptimeSeconds != 12.5 || pong.RunStatus != "busy" || pong.Description != "Software-only test machine." || pong.LocalIP != "192.168.1.10" || pong.TailscaleIP != "100.99.243.61" || pong.MagicDNS != "host.tailnet.ts.net" {
		t.Fatalf("pong=%+v", pong)
	}
	if id, ok := machineIDFromPong([]byte(`{"status":"pong","machine_id":"test-1"}`)); !ok || id != "test-1" {
		t.Fatalf("id=%q ok=%v", id, ok)
	}
	for _, payload := range [][]byte{
		[]byte(`{"status":"error","machine_id":"test-1"}`),
		[]byte(`{"status":"pong","machine_id":""}`),
		[]byte(`not-json`),
	} {
		if id, ok := machineIDFromPong(payload); ok {
			t.Fatalf("accepted %q as %q", payload, id)
		}
	}
}

// The catalog keeps doc, safety, parameter schemas, data and hooks as the
// edge sent them, and rejects entries missing a required field.
func TestParseMachineCommands(t *testing.T) {
	for _, tc := range []struct {
		name, payload string
		check         func(t *testing.T, commands MachineCommands)
	}{
		{"doc and safety", `{"commands":"run(self, value: int)","catalog":[{"name":"run","signature":"(value: int) -> None","doc":"Run once.",
			"safety":{"summary":"Take care.","hazards":["motion"],"requires":null,"forbidden_when":"door open","confirm":false}}]}`,
			func(t *testing.T, commands MachineCommands) {
				entry := commands.Catalog[0]
				if commands.Commands == "" || entry.Doc == nil || *entry.Doc != "Run once." || !entry.SafetyPresent || entry.Safety == nil || entry.Safety.Confirm == nil || *entry.Safety.Confirm {
					t.Fatalf("commands = %+v", commands)
				}
			}},
		{"parameter schemas", `{"commands":"","catalog":[{"name":"load_deck","signature":"(self, layout: Dict[str, str]) -> dict","doc":"Load the deck.","safety":null,
			"parameters":{"layout":{"required":true,"schema":{"kind":"dict","values":{"kind":"str"}}}}}]}`,
			func(t *testing.T, commands MachineCommands) {
				if got := string(commands.Catalog[0].Parameters["layout"].Schema); got != `{"kind":"dict","values":{"kind":"str"}}` {
					t.Fatalf("schema = %s", got)
				}
			}},
		{"data", `{"commands":"","hooks":[],"catalog":[
			{"name":"scan","signature":"(self) -> dict","doc":null,"safety":null,"data":{"summary":"Powder XRD pattern.","format":"xy","uses":["Phase identification"]}},
			{"name":"home","signature":"(self) -> dict","doc":null,"safety":null}]}`,
			func(t *testing.T, commands MachineCommands) {
				if data := commands.Catalog[0].Data; data == nil || *data.Format != "xy" || commands.Catalog[1].Data != nil {
					t.Fatalf("catalog = %+v", commands.Catalog)
				}
			}},
		{"hooks", `{"commands":"","catalog":[],"hooks":["abort","estop"]}`, func(t *testing.T, commands MachineCommands) {
			if len(commands.Hooks) != 2 || commands.Hooks[1] != "estop" {
				t.Fatalf("hooks = %v", commands.Hooks)
			}
		}},
		{"no hooks before SDK 0.1.0", `{"commands":"","catalog":[]}`, func(t *testing.T, commands MachineCommands) {
			if commands.Hooks != nil {
				t.Fatalf("hooks = %v", commands.Hooks)
			}
		}},
		{"missing catalog", `{"commands":"run()"}`, nil},
		{"missing name", `{"commands":"run()","catalog":[{"signature":"()","doc":null,"safety":null}]}`, nil},
		{"missing signature", `{"commands":"run()","catalog":[{"name":"run","doc":null,"safety":null}]}`, nil},
		{"missing doc", `{"commands":"run()","catalog":[{"name":"run","signature":"()","safety":null}]}`, nil},
		{"missing safety", `{"commands":"run()","catalog":[{"name":"run","signature":"()","doc":null}]}`, nil},
		{"safety without confirm", `{"commands":"run()","catalog":[{"name":"run","signature":"()","doc":null,"safety":{"summary":"safe","hazards":[],"requires":null,"forbidden_when":null}}]}`, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			commands, err := parseMachineCommands([]byte(tc.payload))
			if tc.check == nil {
				if err == nil || !strings.Contains(err.Error(), "catalog") {
					t.Fatalf("error = %v", err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			tc.check(t, commands)
		})
	}
}

// Watch takes machine IDs or full subjects, never both.
func TestWatchSubjects(t *testing.T) {
	full := []string{"puda.balance.tlm.stream.weight", "puda.*.tlm.stream.>", "puda.>"}
	for _, tc := range []struct {
		machines, subjects []string
		want               string // "" means rejected
	}{
		{nil, nil, "puda.*.>"},
		{[]string{"first", "lab.second", "first"}, nil, "puda.first.>,puda.lab-second.>"},
		{nil, full, strings.Join(full, ",")},
		{nil, []string{"tlm.stream.pos"}, ""},
		{nil, []string{"puda"}, ""},
		{nil, []string{"puda..tlm"}, ""},
		{nil, []string{"puda.first.>.pos"}, ""},
		{nil, []string{"puda.fir*.tlm"}, ""},
		{nil, []string{"puda.first tlm"}, ""},
		{[]string{"first"}, []string{"puda.first.>"}, ""},
	} {
		got, err := WatchSubjects(tc.machines, tc.subjects)
		if (tc.want == "") != (err != nil) || strings.Join(got, ",") != tc.want && tc.want != "" {
			t.Errorf("machines=%v subjects=%v: got %v err=%v, want %q", tc.machines, tc.subjects, got, err, tc.want)
		}
	}
}

func replies(msgs ...*natsio.Msg) func(time.Duration) (*natsio.Msg, error) {
	return func(time.Duration) (*natsio.Msg, error) {
		if len(msgs) == 0 {
			return nil, natsio.ErrTimeout
		}
		msg := msgs[0]
		msgs = msgs[1:]
		return msg, nil
	}
}

// awaitPong skips NAKs before the pong and reports NAK-only, timeout and no
// responders distinctly.
func TestAwaitPong(t *testing.T) {
	next := replies(
		&natsio.Msg{Subject: "_INBOX.x", Data: []byte("-NAK")},
		&natsio.Msg{Subject: "_INBOX.x", Data: []byte(`{"status":"pong","machine_id":"m1"}`)},
	)
	pong, err := awaitPong(next, time.Now().Add(time.Second))
	if err != nil || pong.MachineID != "m1" {
		t.Fatalf("pong=%+v err=%v", pong, err)
	}
	deadline := time.Now().Add(time.Second)
	if _, err := awaitPong(replies(&natsio.Msg{Data: []byte("-NAK")}), deadline); err == nil || !strings.Contains(err.Error(), "invalid pong response") {
		t.Fatalf("only NAK: err=%v", err)
	}
	if _, err := awaitPong(replies(), deadline); !errors.Is(err, natsio.ErrTimeout) {
		t.Fatalf("no reply: err=%v", err)
	}
	noResponders := &natsio.Msg{Header: natsio.Header{"Status": []string{"503"}}}
	if _, err := awaitPong(replies(noResponders), deadline); !errors.Is(err, natsio.ErrNoResponders) {
		t.Fatalf("503: err=%v", err)
	}
}
