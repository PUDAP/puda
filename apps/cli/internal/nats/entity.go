package nats

import (
	"encoding/json"
	"fmt"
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
// dropped as a duplicate. It tries three times.
func PublishEntityEvent(js nats.JetStreamContext, subject, msgID string, payload any) error {
	return publishSealedEvent(js, subject, msgID, payload)
}

// publishSealedEvent publishes payload as JSON through JetStream, sealed with
// the subject as AAD (§13), with msgID as Nats-Msg-Id. It tries three times,
// waiting 1 s and 2 s between attempts.
func publishSealedEvent(js nats.JetStreamContext, subject, msgID string, payload any) error {
	data, err := json.Marshal(payload)
	if err != nil {
		return fmt.Errorf("failed to marshal %s payload: %w", subject, err)
	}
	data, err = Seal(subject, data)
	if err != nil {
		return err
	}
	const maxPublishRetries = 3
	for attempt := 1; ; attempt++ {
		_, err = js.Publish(subject, data, nats.MsgId(msgID), nats.AckWait(eventPublishAckWait))
		if err == nil {
			return nil
		}
		if attempt == maxPublishRetries {
			return fmt.Errorf("failed to publish %s %s after %d attempts: %w", subject, msgID, maxPublishRetries, err)
		}
		time.Sleep(eventPublishBackoff * time.Duration(attempt))
	}
}

// Publish timing of publishSealedEvent; tests shorten them.
var (
	eventPublishAckWait = 5 * time.Second
	eventPublishBackoff = time.Second
)
