package nats

import (
	"encoding/json"
	"fmt"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	natsio "github.com/nats-io/nats.go"
	"github.com/santhosh-tekuri/jsonschema/v6"
)

// fakeEdge answers start/end and queued commands for machine m1 and records
// the order of everything it and the run event subscription saw.
type fakeEdge struct {
	mu     sync.Mutex
	seen   []string
	events map[string][]json.RawMessage
}

func (e *fakeEdge) add(entry string) {
	e.mu.Lock()
	e.seen = append(e.seen, entry)
	e.mu.Unlock()
}

func (e *fakeEdge) log() []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	return append([]string(nil), e.seen...)
}

func startFakeEdge(t *testing.T, nc *natsio.Conn, onQueue func(request puda.NATSMessage) *puda.CommandResponse) *fakeEdge {
	t.Helper()
	edge := &fakeEdge{events: map[string][]json.RawMessage{}}
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	subscribe := func(subject string, handler natsio.MsgHandler) {
		sub, err := nc.Subscribe(subject, handler)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = sub.Unsubscribe() })
	}
	decode := func(msg *natsio.Msg) (puda.NATSMessage, bool) {
		var request puda.NATSMessage
		plain, err := Open(msg.Subject, msg.Data)
		if err != nil || json.Unmarshal(plain, &request) != nil || request.Command == nil {
			return request, false
		}
		return request, true
	}
	subscribe("puda.m1.cmd.immediate", func(msg *natsio.Msg) {
		request, ok := decode(msg)
		if !ok {
			return
		}
		edge.add("immediate:" + request.Command.Name)
		reply, _ := json.Marshal(puda.NATSMessage{
			Header:   puda.MessageHeader{ProtocolVersion: ProtocolVersion, MessageType: puda.MessageTypeResponse, MachineID: "m1", RunID: request.Header.RunID},
			Command:  request.Command,
			Response: &puda.CommandResponse{Status: puda.StatusSuccess},
		})
		sealed, _ := Seal(msg.Reply, reply)
		_ = msg.Respond(sealed)
	})
	subscribe("puda.m1.cmd.queue", func(msg *natsio.Msg) {
		request, ok := decode(msg)
		if !ok {
			return
		}
		edge.add(fmt.Sprintf("queue:%s:%d", request.Command.Name, request.Command.StepNumber))
		response := onQueue(request)
		if response == nil {
			return
		}
		header := request.Header
		header.MessageType = puda.MessageTypeResponse
		data, _ := json.Marshal(puda.NATSMessage{Header: header, Command: request.Command, Response: response})
		sealed, _ := Seal("puda.m1.cmd.response.queue", data)
		go func() { _, _ = js.Publish("puda.m1.cmd.response.queue", sealed) }()
	})
	subscribe("puda.run.>", func(msg *natsio.Msg) {
		if len(msg.Data) < 2 || msg.Data[0] != 0xE2 || msg.Data[1] != 0x01 {
			t.Errorf("%s was published unsealed", msg.Subject)
		}
		if _, err := Open("puda.run.other", msg.Data); err == nil {
			t.Errorf("%s is not bound to its subject (AAD)", msg.Subject)
		}
		plain, err := Open(msg.Subject, msg.Data)
		if err != nil {
			t.Errorf("open %s: %v", msg.Subject, err)
			return
		}
		edge.mu.Lock()
		edge.events[msg.Subject] = append(edge.events[msg.Subject], plain)
		edge.seen = append(edge.seen, msg.Subject)
		edge.mu.Unlock()
	})
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return edge
}

func runEventsProtocol() puda.ProtocolFile {
	return puda.ProtocolFile{ProtocolID: "cv-screen", Description: "echo <twice> & wait", Commands: []puda.CommandRequest{
		{Name: "echo", Params: map[string]any{"text": "<a & b>"}, StepNumber: 1, MachineID: "m1"},
		{Name: puda.WaitCommandName, Params: map[string]any{puda.WaitParamSeconds: 0}, StepNumber: 2},
		{Name: "echo", Params: map[string]any{"value": 0.00001}, StepNumber: 3, MachineID: "m1"},
	}}
}

func successResponse(puda.NATSMessage) *puda.CommandResponse {
	return &puda.CommandResponse{Status: puda.StatusSuccess, CompletedAt: GetCurrentTimestamp()}
}

// waitForEvents waits until subject has n events.
func (e *fakeEdge) waitForEvents(t *testing.T, subject string, n int) []json.RawMessage {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		e.mu.Lock()
		got := append([]json.RawMessage(nil), e.events[subject]...)
		e.mu.Unlock()
		if len(got) >= n {
			return got
		}
	}
	t.Fatalf("%s: fewer than %d events; saw %v", subject, n, e.log())
	return nil
}

// specDirAbs is specDir resolved before tests change directory.
var specDirAbs, _ = filepath.Abs(specDir)

func validateRunEvent(t *testing.T, name string, data []byte) {
	t.Helper()
	schema, err := jsonschema.NewCompiler().Compile(filepath.Join(specDirAbs, "schemas", name+".schema.json"))
	if err != nil {
		t.Fatal(err)
	}
	validateSpec(t, schema, "CLI "+name, data)
}

func countRows(t *testing.T, query string) int {
	t.Helper()
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	var n int
	if err := store.QueryRow(query).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}
