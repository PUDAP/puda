package nats

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
	natsio "github.com/nats-io/nats.go"
)

func edgeReply(t *testing.T) *natsio.Msg {
	t.Helper()
	data, err := json.Marshal(puda.NATSMessage{
		Header:   puda.MessageHeader{MessageType: puda.MessageTypeResponse, MachineID: "m1"},
		Response: &puda.CommandResponse{Status: puda.StatusSuccess},
	})
	if err != nil {
		t.Fatal(err)
	}
	return &natsio.Msg{Subject: "_INBOX.x", Data: data}
}

func TestClassifyImmediateReply(t *testing.T) {
	if response, offline := classifyImmediateReply(edgeReply(t)); offline || response == nil || response.Response.Status != puda.StatusSuccess {
		t.Fatalf("success reply: response=%+v offline=%v", response, offline)
	}
	noResponders := &natsio.Msg{Header: natsio.Header{"Status": []string{"503"}}}
	if response, offline := classifyImmediateReply(noResponders); !offline || response != nil {
		t.Fatalf("no responders: response=%+v offline=%v", response, offline)
	}
	for _, junk := range []string{"+ACK", "-NAK", `{"stream":"X","seq":1}`, `{"header":{"machine_id":"m1"}}`, ""} {
		if response, offline := classifyImmediateReply(&natsio.Msg{Data: []byte(junk)}); response != nil || offline {
			t.Fatalf("junk %q: response=%+v offline=%v", junk, response, offline)
		}
	}
}

// inboxReplies feeds msgs to waitForImmediateReply, then blocks until ctx ends.
func inboxReplies(msgs ...*natsio.Msg) func(context.Context) (*natsio.Msg, error) {
	return func(ctx context.Context) (*natsio.Msg, error) {
		if len(msgs) > 0 {
			msg := msgs[0]
			msgs = msgs[1:]
			return msg, nil
		}
		<-ctx.Done()
		return nil, ctx.Err()
	}
}

// An immediate command reports offline only on no responders; junk replies
// are skipped, and a timeout reads as "outcome unknown", never as offline.
func TestWaitForImmediateReply(t *testing.T) {
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	noResponders := &natsio.Msg{Header: natsio.Header{"Status": []string{"503"}}}
	ack := &natsio.Msg{Data: []byte("+ACK")}
	for _, tc := range []struct {
		name    string
		ctx     context.Context
		replies []*natsio.Msg
		timeout time.Duration
		check   func(*puda.NATSMessage, error) bool
	}{
		{"offline", context.Background(), []*natsio.Msg{noResponders}, time.Second, func(_ *puda.NATSMessage, err error) bool {
			return errors.Is(err, ErrMachineOffline) && strings.Contains(err.Error(), "no responders: machine offline")
		}},
		{"junk before the response", context.Background(), []*natsio.Msg{ack, edgeReply(t)}, time.Second, func(r *puda.NATSMessage, err error) bool {
			return err == nil && r != nil
		}},
		{"timeout", context.Background(), []*natsio.Msg{ack}, 20 * time.Millisecond, func(_ *puda.NATSMessage, err error) bool {
			return err != nil && !errors.Is(err, ErrMachineOffline) &&
				err.Error() == "no reply within 0.02s; outcome unknown (the command may have run); immediate commands are safe to retry"
		}},
		{"cancelled", cancelled, nil, time.Hour, func(_ *puda.NATSMessage, err error) bool { return errors.Is(err, context.Canceled) }},
	} {
		if response, err := waitForImmediateReply(tc.ctx, inboxReplies(tc.replies...), tc.timeout); !tc.check(response, err) {
			t.Errorf("%s: response=%+v err=%v", tc.name, response, err)
		}
	}
}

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
	// Another client's command_id is never routed to this client's waiters.
	mine := d.Register("id-mine", "run", 1, "first", "home")
	if d.route(response("id-other-client", "run", 1, "first", "home", "success")) || received(t, mine) != nil {
		t.Fatal("a response with another command_id was routed")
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

func TestJitteredBackoffStaysWithinItsCap(t *testing.T) {
	for attempt := 1; attempt <= 40; attempt++ {
		limit := eventPublishBackoffCap
		if attempt < 6 && eventPublishBackoff<<(attempt-1) < limit {
			limit = eventPublishBackoff << (attempt - 1)
		}
		for i := 0; i < 50; i++ {
			if wait := jitteredBackoff(attempt); wait < 0 || wait > limit {
				t.Fatalf("attempt %d: wait %s outside [0, %s]", attempt, wait, limit)
			}
		}
	}
}

// TestRunRequiresAProject covers a protocol run outside a PUDA project and in
// a project database without a project row: it fails before publishing or
// sending anything, so run.start never has an empty project.
