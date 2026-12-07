package nats

import (
	"encoding/json"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	natsio "github.com/nats-io/nats.go"
)

// shortPublishBudget makes a failing event publish give up within a second.
func shortPublishBudget(t *testing.T) {
	ackWait, backoff, backoffCap, budget := eventPublishAckWait, eventPublishBackoff, eventPublishBackoffCap, eventPublishBudget
	eventPublishAckWait, eventPublishBackoff, eventPublishBackoffCap, eventPublishBudget = 300*time.Millisecond, 10*time.Millisecond, 20*time.Millisecond, time.Second
	t.Cleanup(func() {
		eventPublishAckWait, eventPublishBackoff, eventPublishBackoffCap, eventPublishBudget = ackWait, backoff, backoffCap, budget
	})
}

type outboxRow struct {
	subject, msgID, payload, lastError string
	attempts                           int
}

func readOutbox(t *testing.T) []outboxRow {
	t.Helper()
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	rows, err := store.Query("SELECT subject, msg_id, payload, attempts, COALESCE(last_error, '') FROM outbox ORDER BY id")
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var out []outboxRow
	for rows.Next() {
		var row outboxRow
		if err := rows.Scan(&row.subject, &row.msgID, &row.payload, &row.attempts, &row.lastError); err != nil {
			t.Fatal(err)
		}
		out = append(out, row)
	}
	return out
}

// A run.end that cannot be published is queued; the next run publishes it
// first (sealed for its subject) and deletes the row.
func TestUnpublishedRunEndIsQueuedAndSentByTheNextRun(t *testing.T) {
	nc := runEventsBroker(t, true)
	shortPublishBudget(t)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	var once sync.Once
	edge := startFakeEdge(t, nc, func(puda.NATSMessage) *puda.CommandResponse {
		// RUN_EVENTS disappears while the run is going.
		once.Do(func() {
			if err := js.DeleteStream(RunEventsStream); err != nil {
				t.Error(err)
			}
		})
		return successResponse(puda.NATSMessage{})
	})
	protocol := runEventsProtocol()
	if err := RunProtocol(&protocol, nil, nil); err != nil {
		t.Fatalf("a failed run.end publish must not fail the run: %v", err)
	}
	var start RunStart
	_ = json.Unmarshal(edge.waitForEvents(t, RunStartSubject, 1)[0], &start)
	queued := readOutbox(t)
	if len(queued) != 1 || queued[0].subject != RunEndSubject || queued[0].attempts != 1 || queued[0].lastError == "" {
		t.Fatalf("outbox %+v", queued)
	}
	var end RunEnd
	if err := json.Unmarshal([]byte(queued[0].payload), &end); err != nil {
		t.Fatalf("payload must be the unsealed JSON: %v", err)
	}
	if end.RunID != start.RunID || end.Status != db.RunCompleted || queued[0].msgID != RunEndMsgID(end) {
		t.Fatalf("queued %+v end %+v", queued[0], end)
	}

	// The stream is back, with a logger consuming it (interest retention
	// keeps nothing otherwise); the next run sends the queued end first.
	addStream(t, js, RunEventsStream)
	logger, err := js.PullSubscribe("", "logger", natsio.BindStream(RunEventsStream))
	if err != nil {
		t.Fatal(err)
	}
	if err := RunProtocol(&protocol, nil, nil); err != nil {
		t.Fatal(err)
	}
	msgs, err := logger.Fetch(3, natsio.MaxWait(5*time.Second))
	if err != nil || len(msgs) != 3 {
		t.Fatalf("fetched %d: %v", len(msgs), err)
	}
	var subjects []string
	for _, msg := range msgs {
		subjects = append(subjects, msg.Subject)
	}
	if want := []string{RunEndSubject, RunStartSubject, RunEndSubject}; strings.Join(subjects, " ") != strings.Join(want, " ") {
		t.Fatalf("stored %v, want the queued end, then the new run", subjects)
	}
	plain, err := Open(RunEndSubject, msgs[0].Data)
	if err != nil {
		t.Fatalf("the queued end must be sealed for its subject: %v", err)
	}
	validateRunEvent(t, "run-end", plain)
	var sent RunEnd
	_ = json.Unmarshal(plain, &sent)
	if sent.RunID != end.RunID || sent.EndedAt != end.EndedAt || msgs[0].Header.Get(natsio.MsgIdHdr) != queued[0].msgID {
		t.Fatalf("sent %+v (%s), want the queued %+v", sent, msgs[0].Header.Get(natsio.MsgIdHdr), end)
	}
	if rows := readOutbox(t); len(rows) != 0 {
		t.Fatalf("sent rows must be deleted: %+v", rows)
	}
}

// Flushing stops at the first event the broker refuses, keeps it and the
// rest, and the command still runs.
func TestOutboxFlushStopsAtFirstFailureWithoutFailingTheCommand(t *testing.T) {
	nc := runEventsBroker(t, true) // no ENTITY_EVENTS stream
	edge := startFakeEdge(t, nc, successResponse)
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	if err := store.QueueEvent(EntityAddSubject, "puda:S-1@1", []byte(`{"entity_id":"puda:S-1"}`), "earlier"); err != nil {
		t.Fatal(err)
	}
	if err := store.QueueEvent(RunNoteSubject, "note-1", []byte(`{"note_id":"note-1"}`), "earlier"); err != nil {
		t.Fatal(err)
	}
	store.Disconnect()

	protocol := runEventsProtocol()
	if err := RunProtocol(&protocol, nil, nil); err != nil {
		t.Fatalf("a failed flush must not fail the command: %v", err)
	}
	edge.waitForEvents(t, RunEndSubject, 1)
	edge.mu.Lock()
	notes := edge.events[RunNoteSubject]
	edge.mu.Unlock()
	if len(notes) != 0 {
		t.Fatalf("the note behind the failed event was sent: %s", notes)
	}
	rows := readOutbox(t)
	if len(rows) != 2 || rows[0].msgID != "puda:S-1@1" || rows[0].attempts != 2 || rows[0].lastError == "earlier" ||
		rows[1].msgID != "note-1" || rows[1].attempts != 1 {
		t.Fatalf("outbox %+v", rows)
	}
}
