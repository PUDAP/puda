package nats

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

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

func TestHomeRunEndPublishFailureIsQueued(t *testing.T) {
	nc := runEventsBroker(t, true)
	shortPublishBudget(t)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	edge := startFakeEdge(t, nc, func(request puda.NATSMessage) *puda.CommandResponse {
		// The stream goes away while homing, so only run.end fails.
		if err := js.DeleteStream(RunEventsStream); err != nil {
			t.Errorf("delete stream: %v", err)
		}
		return successResponse(request)
	})
	endErr, queued, err := runHome(t)
	if err != nil || endErr == nil || !queued {
		t.Fatalf("home: %v, run.end error %v, queued %v", err, endErr, queued)
	}
	if got := edge.log(); len(got) == 0 || got[0] != RunStartSubject {
		t.Fatalf("order %v", got)
	}
	rows := readOutbox(t)
	if len(rows) != 1 || rows[0].subject != RunEndSubject || !strings.HasPrefix(rows[0].msgID, HomeRunID+":end:") {
		t.Fatalf("outbox %+v", rows)
	}
	if status, _ := manualRunRow(t); status != db.RunCompleted {
		t.Fatalf("local run %s", status)
	}
}
