package nats

import (
	"encoding/json"
	"fmt"
	"log"
	"sync"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/nats-io/nats.go"
)

const (
	// Bind to streams defined in infra/nats/jetstream/streams/*.json (lowercase puda.* subjects).
	streamResponseQueue = "RESPONSE_QUEUE"
	responseConsumerTTL = 5 * time.Minute
)

// ResponseDispatcher manages a single long-lived JetStream subscription on the
// queue response stream and routes each response to the command that caused
// it, by the header.command_id the CLI set on the command and the edge echoed
// (§8.4). Immediate commands do not use it: their replies arrive on a request
// inbox.
type ResponseDispatcher struct {
	js       nats.JetStreamContext
	userID   string
	mu       sync.Mutex
	waiting  map[string]chan *puda.NATSMessage // by command_id
	queueSub *nats.Subscription
}

func NewResponseDispatcher(js nats.JetStreamContext, userID string) *ResponseDispatcher {
	return &ResponseDispatcher{
		js:      js,
		userID:  userID,
		waiting: make(map[string]chan *puda.NATSMessage),
	}
}

// route delivers a decoded response to its waiter, if any. It returns false
// when no waiting command matches (another client's, or a stale response).
func (d *ResponseDispatcher) route(response *puda.NATSMessage) bool {
	d.mu.Lock()
	ch, ok := d.waiting[response.Header.CommandID]
	delete(d.waiting, response.Header.CommandID)
	d.mu.Unlock()
	if !ok {
		return false
	}
	select {
	case ch <- response:
	default:
	}
	return true
}

// Start creates an ephemeral push subscription on the queue response stream.
// The server will delete them automatically after a period of inactivity.
func (d *ResponseDispatcher) Start() error {
	handler := func(msg *nats.Msg) {
		plain, err := Open(msg.Subject, msg.Data)
		if err != nil {
			log.Printf("Failed to open response: %v", err)
			msg.Ack()
			return
		}
		var response puda.NATSMessage
		if err := json.Unmarshal(plain, &response); err != nil {
			log.Printf("Failed to unmarshal response: %v", err)
			msg.Ack()
			return
		}
		d.route(&response)
		msg.Ack()
	}

	var err error
	d.queueSub, err = d.js.Subscribe(
		"puda.*.cmd.response.queue",
		handler,
		nats.DeliverNew(),
		nats.BindStream(streamResponseQueue),
		nats.InactiveThreshold(responseConsumerTTL),
	)
	if err != nil {
		return fmt.Errorf("failed to subscribe to queue responses: %w", err)
	}

	return nil
}

func (d *ResponseDispatcher) Close() {
	if d.queueSub != nil {
		d.queueSub.Unsubscribe()
	}
}

// Register returns a buffered channel that receives the response to the queued
// command with this commandID. Caller must defer Unregister.
func (d *ResponseDispatcher) Register(commandID string) <-chan *puda.NATSMessage {
	ch := make(chan *puda.NATSMessage, 1)
	d.mu.Lock()
	d.waiting[commandID] = ch
	d.mu.Unlock()
	return ch
}

func (d *ResponseDispatcher) Unregister(commandID string) {
	d.mu.Lock()
	delete(d.waiting, commandID)
	d.mu.Unlock()
}
