package nats

import (
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"time"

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
