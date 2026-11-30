package nats

import (
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

func response(commandID, runID string, step int, machineID, name, status string) *puda.NATSMessage {
	return &puda.NATSMessage{
		Header:   puda.MessageHeader{MachineID: machineID, RunID: &runID, CommandID: commandID},
		Command:  &puda.CommandRequest{Name: name, StepNumber: step, MachineID: machineID},
		Response: &puda.CommandResponse{Status: puda.CommandResponseStatus(status)},
	}
}

func received(t *testing.T, ch <-chan *puda.NATSMessage) *puda.NATSMessage {
	t.Helper()
	select {
	case r := <-ch:
		return r
	default:
		return nil
	}
}

// The rc2 field bug: home and aspirate_from in one run, both step 1. home's
// reply must not satisfy aspirate_from's waiter.
func TestDispatcherRoutesByCommandID(t *testing.T) {
	d := NewResponseDispatcher(nil, "u")
	home := d.Register("id-home", "run", 1, "first", "home")
	aspirate := d.Register("id-asp", "run", 1, "first", "aspirate_from")

	if !d.route(response("id-home", "run", 1, "first", "home", "success")) {
		t.Fatal("home response not routed")
	}
	if got := received(t, aspirate); got != nil {
		t.Fatalf("aspirate waiter got home's response: %+v", got)
	}
	if got := received(t, home); got == nil || got.Command.Name != "home" {
		t.Fatalf("home waiter got %+v", got)
	}
	d.route(response("id-asp", "run", 1, "first", "aspirate_from", "error"))
	if got := received(t, aspirate); got == nil || got.Response.Status != "error" {
		t.Fatalf("aspirate waiter got %+v, want its own error", got)
	}
}

func TestDispatcherIgnoresUnknownCommandID(t *testing.T) {
	d := NewResponseDispatcher(nil, "u")
	mine := d.Register("id-mine", "run", 1, "first", "home")
	if d.route(response("id-other-client", "run", 1, "first", "home", "success")) {
		t.Fatal("a response with another command_id was routed")
	}
	if got := received(t, mine); got != nil {
		t.Fatalf("waiter got another client's response: %+v", got)
	}
}

// Edges older than SDK 0.1.0rc2 do not echo command_id: fall back to
// (run, step, machine) and require the command name to match.
func TestDispatcherFallbackForEdgesWithoutCommandID(t *testing.T) {
	d := NewResponseDispatcher(nil, "u")
	home := d.Register("id-home", "run", 1, "first", "home")
	aspirate := d.Register("id-asp", "run", 1, "first", "aspirate_from")

	d.route(response("", "run", 1, "first", "aspirate_from", "error"))
	if got := received(t, home); got != nil {
		t.Fatalf("home waiter got aspirate's response: %+v", got)
	}
	if got := received(t, aspirate); got == nil {
		t.Fatal("aspirate waiter got nothing")
	}
	if d.route(response("", "run", 1, "first", "move", "success")) {
		t.Fatal("a response for an unregistered command name was routed")
	}
}

func TestDispatcherUnregisterRemovesBothIndexes(t *testing.T) {
	d := NewResponseDispatcher(nil, "u")
	d.Register("id-1", "run", 1, "first", "home")
	d.Unregister("id-1")
	if len(d.byID) != 0 || len(d.byKey) != 0 {
		t.Fatalf("leftover waiters: byID=%d byKey=%d", len(d.byID), len(d.byKey))
	}
	if d.route(response("", "run", 1, "first", "home", "success")) {
		t.Fatal("routed to an unregistered waiter")
	}
}
