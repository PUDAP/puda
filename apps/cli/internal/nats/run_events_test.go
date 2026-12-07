package nats

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	natsio "github.com/nats-io/nats.go"
	"github.com/santhosh-tekuri/jsonschema/v6"
)

// fakeEdge answers start/end and queued commands for machine m1 and records
// the order of everything it and the run event subscription saw. startRows
// records, for each start, whether its run row existed before the reply.
type fakeEdge struct {
	mu        sync.Mutex
	seen      []string
	events    map[string][]json.RawMessage
	startRows []bool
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
		if request.Command.Name == "start" {
			store, err := db.Connect()
			if err != nil {
				t.Errorf("connect: %v", err)
				return
			}
			var n int
			_ = store.QueryRow("SELECT COUNT(*) FROM run WHERE run_id = ?", request.Header.RunID).Scan(&n)
			store.Disconnect()
			edge.mu.Lock()
			edge.startRows = append(edge.startRows, n == 1)
			edge.mu.Unlock()
		}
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

type runRow struct {
	status, endedAt, errText, sha, commands, steps string
}

func readRunRow(t *testing.T, runID string) runRow {
	t.Helper()
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	var row runRow
	if err := store.QueryRow(`SELECT r.status, COALESCE(r.ended_at,''), COALESCE(r.error,''), r.protocol_sha256, p.commands, COALESCE(r.steps,'')
		FROM run r JOIN protocol p ON p.sha256 = r.protocol_sha256 WHERE r.run_id = ?`, runID).Scan(&row.status, &row.endedAt, &row.errText, &row.sha, &row.commands, &row.steps); err != nil {
		t.Fatal(err)
	}
	return row
}

func TestProtocolRunPublishesRunStartThenRunEnd(t *testing.T) {
	nc := runEventsBroker(t, true)
	edge := startFakeEdge(t, nc, successResponse)
	protocol := runEventsProtocol()
	steps := "1-3"
	if err := RunProtocol(&protocol, &steps, nil); err != nil {
		t.Fatal(err)
	}
	starts := edge.waitForEvents(t, RunStartSubject, 1)
	ends := edge.waitForEvents(t, RunEndSubject, 1)
	validateRunEvent(t, "run-start", starts[0])
	validateRunEvent(t, "run-end", ends[0])
	var start RunStart
	var end RunEnd
	if err := json.Unmarshal(starts[0], &start); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(ends[0], &end); err != nil {
		t.Fatal(err)
	}
	commandsJSON, sha, _ := puda.CommandsJSON(protocol.Commands)
	if start.Protocol == nil || start.Protocol.CommandsJSON != commandsJSON || start.Protocol.SHA256 != sha || puda.CommandsSHA256(start.Protocol.CommandsJSON) != sha ||
		start.Protocol.ProtocolID != "cv-screen" || *start.Protocol.Description != "echo <twice> & wait" || !strings.Contains(commandsJSON, `"<a & b>"`) {
		t.Fatalf("protocol %+v", start.Protocol)
	}
	description := "CV screening"
	if start.Username != "zhao" || start.UserID != "u1" || *start.Steps != "1-3" ||
		start.Project.ProjectID != "proj-1" || start.Project.Name != "Screening" || *start.Project.Description != description {
		t.Fatalf("start %+v", start)
	}
	if end.RunID != start.RunID || end.Status != db.RunCompleted || end.Error != nil || end.LastStep == nil || *end.LastStep != 3 ||
		end.Username != "zhao" || end.UserID != "u1" || end.EndedAt <= start.StartedAt {
		t.Fatalf("end %+v (start %+v)", end, start)
	}
	want := []string{RunStartSubject, "immediate:start", "queue:echo:1", "queue:echo:3", "immediate:end", RunEndSubject}
	if got := edge.log(); strings.Join(got, " ") != strings.Join(want, " ") {
		t.Fatalf("order %v, want %v", got, want)
	}
	if fmt.Sprint(edge.startRows) != "[true]" {
		t.Fatalf("run row recorded before start: %v", edge.startRows)
	}
	row := readRunRow(t, start.RunID)
	if row.status != db.RunCompleted || row.endedAt != end.EndedAt || row.errText != "" || row.sha != sha || row.commands != commandsJSON || row.steps != "1-3" {
		t.Fatalf("local run %+v", row)
	}
}

func TestProtocolRunStepFailurePublishesFailedEnd(t *testing.T) {
	nc := runEventsBroker(t, true)
	edge := startFakeEdge(t, nc, func(puda.NATSMessage) *puda.CommandResponse {
		message := "potentiostat not connected"
		return &puda.CommandResponse{Status: puda.StatusError, CompletedAt: GetCurrentTimestamp(), Message: &message}
	})
	protocol := runEventsProtocol()
	if err := RunProtocol(&protocol, nil, nil); err == nil {
		t.Fatal("a failed step must fail the run")
	}
	var start RunStart
	var end RunEnd
	_ = json.Unmarshal(edge.waitForEvents(t, RunStartSubject, 1)[0], &start)
	endData := edge.waitForEvents(t, RunEndSubject, 1)[0]
	validateRunEvent(t, "run-end", endData)
	_ = json.Unmarshal(endData, &end)
	if start.Steps != nil || end.Status != db.RunFailed || end.Error == nil || !strings.Contains(*end.Error, "potentiostat not connected") ||
		end.LastStep == nil || *end.LastStep != 1 {
		t.Fatalf("start %+v end %+v", start, end)
	}
	if row := readRunRow(t, start.RunID); row.status != db.RunFailed || row.errText != *end.Error {
		t.Fatalf("local run %+v", row)
	}
}

func TestProtocolRunSignalPublishesAbortedEnd(t *testing.T) {
	for _, signal := range []syscall.Signal{syscall.SIGINT, syscall.SIGTERM} {
		t.Run(signal.String(), func(t *testing.T) { testProtocolRunSignal(t, signal) })
	}
}

func testProtocolRunSignal(t *testing.T, signal syscall.Signal) {
	nc := runEventsBroker(t, true)
	var once sync.Once
	edge := startFakeEdge(t, nc, func(puda.NATSMessage) *puda.CommandResponse {
		// The command never finishes: the operator stops the run.
		once.Do(func() { _ = syscall.Kill(os.Getpid(), signal) })
		return nil
	})
	protocol := runEventsProtocol()
	if err := RunProtocol(&protocol, nil, nil); err == nil {
		t.Fatal("an interrupted run must fail")
	}
	var end RunEnd
	endData := edge.waitForEvents(t, RunEndSubject, 1)[0]
	validateRunEvent(t, "run-end", endData)
	_ = json.Unmarshal(endData, &end)
	if end.Status != db.RunAborted || end.Error == nil || end.LastStep == nil || *end.LastStep != 1 {
		t.Fatalf("end %+v", end)
	}
	log := edge.log()
	if log[len(log)-2] != "immediate:end" || log[len(log)-1] != RunEndSubject {
		t.Fatalf("run.end must follow the abort + end cleanup: %v", log)
	}
	if row := readRunRow(t, end.RunID); row.status != db.RunAborted {
		t.Fatalf("local run %+v", row)
	}
}

func TestProtocolRunStartPublishFailureSendsNoMachineCommand(t *testing.T) {
	nc := runEventsBroker(t, false) // no RUN_EVENTS stream
	shortPublishBudget(t)
	edge := startFakeEdge(t, nc, successResponse)
	protocol := runEventsProtocol()
	err := RunProtocol(&protocol, nil, nil)
	if err == nil || !strings.Contains(err.Error(), RunEventsStream) || !strings.Contains(err.Error(), "no machine command was sent") {
		t.Fatalf("err = %v", err)
	}
	time.Sleep(200 * time.Millisecond)
	for _, entry := range edge.log() {
		if strings.HasPrefix(entry, "immediate:") || strings.HasPrefix(entry, "queue:") || entry == RunEndSubject {
			t.Fatalf("sent %s after run.start failed: %v", entry, edge.log())
		}
	}
	if n := countRows(t, "SELECT (SELECT COUNT(*) FROM run) + (SELECT COUNT(*) FROM protocol)"); n != 0 {
		t.Fatalf("a run whose start failed wrote %d run/protocol rows", n)
	}
	if rows := readOutbox(t); len(rows) != 0 {
		t.Fatalf("run.start must never be queued: %+v", rows)
	}
}

// runHome runs HomeMachines for m1 like "puda machine home m1" does, on its
// own connection with the profile runEventsBroker wrote.
func runHome(t *testing.T) (endErr error, queued bool, err error) {
	t.Helper()
	cfg, err := puda.LoadGlobalConfig()
	if err != nil {
		t.Fatal(err)
	}
	conn, err := puda.ResolveConnection(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if err := ApplyConnection(conn); err != nil {
		t.Fatal(err)
	}
	nc, err := Connect(conn.Servers)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	dispatcher := NewResponseDispatcher(js, "u1")
	if err := dispatcher.Start(); err != nil {
		t.Fatal(err)
	}
	defer dispatcher.Close()
	store, project, err := OpenRunProject()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	return HomeMachines(nc, js, dispatcher, store, project, []string{"m1"}, "u1", "zhao")
}

func manualRunRow(t *testing.T) (status, errText string) {
	t.Helper()
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	if err := store.QueryRow("SELECT status, COALESCE(error, '') FROM run WHERE run_id = ?", HomeRunID).Scan(&status, &errText); err != nil {
		t.Fatal(err)
	}
	return status, errText
}

func TestHomePublishesRunStartBeforeHomingAndRunEndAfter(t *testing.T) {
	nc := runEventsBroker(t, true)
	edge := startFakeEdge(t, nc, successResponse)
	if endErr, queued, err := runHome(t); err != nil || endErr != nil || queued {
		t.Fatalf("home: %v %v %v", err, endErr, queued)
	}
	edge.waitForEvents(t, RunEndSubject, 1)
	want := []string{RunStartSubject, "immediate:start", "queue:home:1", "immediate:end", RunEndSubject}
	if got := edge.log(); strings.Join(got, " ") != strings.Join(want, " ") {
		t.Fatalf("order %v, want %v", got, want)
	}
	var start RunStart
	if err := json.Unmarshal(edge.waitForEvents(t, RunStartSubject, 1)[0], &start); err != nil || start.RunID != HomeRunID || start.Protocol != nil || start.Project.ProjectID != "proj-1" || start.Project.Name != "Screening" {
		t.Fatalf("start %+v %v", start, err)
	}

	// A second home reuses the existing "manual" row: run.start again (the
	// broker and loggers drop the repeat), a run.end, and steps after the ones
	// already logged.
	if endErr, queued, err := runHome(t); err != nil || endErr != nil || queued {
		t.Fatalf("second home: %v %v %v", err, endErr, queued)
	}
	ends := edge.waitForEvents(t, RunEndSubject, 2)
	want = append(want, RunStartSubject, "immediate:start", "queue:home:3", "immediate:end", RunEndSubject)
	if got := edge.log(); strings.Join(got, " ") != strings.Join(want, " ") {
		t.Fatalf("order %v, want %v", got, want)
	}
	var end RunEnd
	if err := json.Unmarshal(ends[1], &end); err != nil || end.RunID != HomeRunID || end.Status != db.RunCompleted || end.LastStep == nil || *end.LastStep != 3 {
		t.Fatalf("end %+v %v", end, err)
	}
	validateRunEvent(t, "run-end", ends[1])
	if status, _ := manualRunRow(t); status != db.RunCompleted {
		t.Fatalf("local run %s", status)
	}
	if fmt.Sprint(edge.startRows) != "[true true]" {
		t.Fatalf("run row recorded before start: %v", edge.startRows)
	}
}

func TestHomeRunStartPublishFailureSendsNoMachineCommand(t *testing.T) {
	nc := runEventsBroker(t, false) // no RUN_EVENTS stream
	shortPublishBudget(t)
	edge := startFakeEdge(t, nc, successResponse)
	_, _, err := runHome(t)
	if err == nil || !strings.Contains(err.Error(), RunEventsStream) || !strings.Contains(err.Error(), "no home command was sent") {
		t.Fatalf("err = %v", err)
	}
	time.Sleep(200 * time.Millisecond)
	for _, entry := range edge.log() {
		if strings.HasPrefix(entry, "immediate:") || strings.HasPrefix(entry, "queue:") || entry == RunEndSubject {
			t.Fatalf("sent %s after run.start failed: %v", entry, edge.log())
		}
	}
	if n := countRows(t, "SELECT COUNT(*) FROM run"); n != 0 {
		t.Fatalf("a home whose start failed wrote %d run rows", n)
	}
	if rows := readOutbox(t); len(rows) != 0 {
		t.Fatalf("run.start must never be queued: %+v", rows)
	}
}
