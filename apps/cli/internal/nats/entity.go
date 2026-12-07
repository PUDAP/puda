package nats

import (
	"encoding/json"
	"fmt"
	"log"
	"math/rand/v2"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/nats-io/nats.go"
)

// Entity event subjects on the ENTITY_EVENTS stream (Edge Protocol §12.1).
const (
	EntityLinkSubject = "puda.entity.link"
	EntityAddSubject  = "puda.entity.add"
)

// PublishEntityEvent publishes one sealed entity event through JetStream with
// msgID as Nats-Msg-Id, so a retried publish the broker already stored is
// dropped as a duplicate. It retries with jittered backoff (publishSealedEvent).
func PublishEntityEvent(js nats.JetStreamContext, subject, msgID string, payload any) error {
	return publishSealedEvent(js, subject, msgID, payload)
}

// publishSealedEvent publishes payload as JSON through JetStream, sealed with
// the subject as AAD (§13), with msgID as Nats-Msg-Id. It retries until
// eventPublishBudget has passed, sleeping a random time between 0 and an
// exponentially growing cap (full jitter), so a short broker outage or
// reconnect does not lose the event and CLIs retrying at once do not retry in
// step. Retries are safe: the broker drops a repeated Nats-Msg-Id and loggers
// de-duplicate.
func publishSealedEvent(js nats.JetStreamContext, subject, msgID string, payload any) error {
	data, err := json.Marshal(payload)
	if err != nil {
		return fmt.Errorf("failed to marshal %s payload: %w", subject, err)
	}
	data, err = Seal(subject, data)
	if err != nil {
		return err
	}
	deadline := time.Now().Add(eventPublishBudget)
	for attempt := 1; ; attempt++ {
		_, err = js.Publish(subject, data, nats.MsgId(msgID), nats.AckWait(eventPublishAckWait))
		if err == nil {
			return nil
		}
		wait := jitteredBackoff(attempt)
		if time.Now().Add(wait).After(deadline) {
			return fmt.Errorf("failed to publish %s %s after %d attempts in %s: %w", subject, msgID, attempt, eventPublishBudget, err)
		}
		time.Sleep(wait)
	}
}

// queueableSubjects are the events QueueEvent may store in the outbox: only
// durable, idempotent JetStream records, which loggers de-duplicate (note_id,
// run_id + ended_at, entity_id@version, link_id) and the broker drops when
// repeated within its duplicate window. Never commands or immediate verbs,
// whose late delivery would act on a machine, and never run.start: a run
// whose start cannot be published is not run at all.
var queueableSubjects = map[string]bool{RunNoteSubject: true, RunEndSubject: true, EntityAddSubject: true, EntityLinkSubject: true}

// QueueEvent stores an event whose publish failed with publishErr in the
// project's outbox, so a later command sends it (FlushOutbox), and reports
// whether it did. It stores nothing without a store or for a subject outside
// queueableSubjects. The payload is stored unsealed and sealed when sent, with
// the lab key current then.
func QueueEvent(store *db.Store, subject, msgID string, payload any, publishErr error) bool {
	if store == nil || !queueableSubjects[subject] {
		return false
	}
	data, err := json.Marshal(payload)
	if err == nil {
		err = store.QueueEvent(subject, msgID, data, publishErr.Error())
	}
	if err != nil {
		log.Printf("Warning: failed to queue %s %s in the outbox: %v", subject, msgID, err)
		return false
	}
	return true
}

// FlushOutbox publishes the events earlier commands queued in store's outbox,
// oldest first, deleting each one the broker accepts. It makes one attempt per
// event and stops at the first failure, keeping that event and the rest for
// the next command, so a broker that is still down costs one attempt, not the
// retry budget. Failures are only logged: the command goes on.
func FlushOutbox(js nats.JetStreamContext, store *db.Store) {
	if store == nil {
		return
	}
	events, err := store.OutboxEvents()
	if err != nil || len(events) == 0 {
		return
	}
	for i, event := range events {
		data, err := Seal(event.Subject, event.Payload)
		if err == nil {
			_, err = js.Publish(event.Subject, data, nats.MsgId(event.MsgID), nats.AckWait(eventPublishAckWait))
		}
		if dbErr := store.RecordOutboxPublish(event.ID, err); dbErr != nil {
			log.Printf("Warning: outbox: %v", dbErr)
		}
		if err != nil {
			log.Printf("Warning: %d queued event(s) not sent yet, a later command retries: %s %s: %v", len(events)-i, event.Subject, event.MsgID, err)
			return
		}
	}
}

// jitteredBackoff is a random wait in [0, min(eventPublishBackoffCap,
// eventPublishBackoff*2^(attempt-1))].
func jitteredBackoff(attempt int) time.Duration {
	limit := eventPublishBackoffCap
	if attempt < 31 {
		if grown := eventPublishBackoff << (attempt - 1); grown > 0 && grown < limit {
			limit = grown
		}
	}
	return time.Duration(rand.Int64N(int64(limit) + 1))
}

// Publish timing of publishSealedEvent; tests shorten them.
var (
	eventPublishAckWait    = 5 * time.Second
	eventPublishBackoff    = 250 * time.Millisecond // first cap; doubles per attempt
	eventPublishBackoffCap = 5 * time.Second
	eventPublishBudget     = 30 * time.Second
)
