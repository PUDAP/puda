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

type responseKey struct {
	runID      string
	stepNumber int
	machineID  string
}

// waiter is one queued command waiting for its response.
type waiter struct {
	commandID string
	key       responseKey
	name      string
	ch        chan *puda.NATSMessage
}

// ResponseDispatcher manages a single long-lived JetStream subscription on the
// queue response stream and routes each response to the command that caused
// it. A response is matched by the header.command_id the CLI set on the
// command and the edge echoed (§8.4). Edges that do not echo it (SDK older
// than 0.1.0rc2) are matched by (runID, stepNumber, machineID) and the command
// name, oldest waiter first. Immediate commands do not use it: their replies
// arrive on a request inbox.
type ResponseDispatcher struct {
	js       nats.JetStreamContext
	userID   string
	mu       sync.Mutex
	byID     map[string]*waiter
	byKey    map[responseKey][]*waiter
	queueSub *nats.Subscription
}

func NewResponseDispatcher(js nats.JetStreamContext, userID string) *ResponseDispatcher {
	return &ResponseDispatcher{
		js:     js,
		userID: userID,
		byID:   make(map[string]*waiter),
		byKey:  make(map[responseKey][]*waiter),
	}
}

// route delivers a decoded response to its waiter, if any. It returns false
// when no waiting command matches (another client's, or a stale response).
func (d *ResponseDispatcher) route(response *puda.NATSMessage) bool {
	d.mu.Lock()
	var target *waiter
	if id := response.Header.CommandID; id != "" {
		target = d.byID[id]
	} else {
		var runID, name string
		var stepNumber int
		if response.Header.RunID != nil {
			runID = *response.Header.RunID
		}
		if response.Command != nil {
			stepNumber = response.Command.StepNumber
			name = response.Command.Name
		}
		key := responseKey{runID: runID, stepNumber: stepNumber, machineID: response.Header.MachineID}
		for _, w := range d.byKey[key] {
			if w.name == name {
				target = w
				break
			}
		}
	}
	if target != nil {
		d.removeLocked(target)
	}
	d.mu.Unlock()
	if target == nil {
		return false
	}
	select {
	case target.ch <- response:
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
// command with this commandID (see route for edges that do not echo it).
// Caller must defer Unregister.
func (d *ResponseDispatcher) Register(commandID, runID string, stepNumber int, machineID, name string) <-chan *puda.NATSMessage {
	w := &waiter{
		commandID: commandID,
		key:       responseKey{runID: runID, stepNumber: stepNumber, machineID: machineID},
		name:      name,
		ch:        make(chan *puda.NATSMessage, 1),
	}
	d.mu.Lock()
	d.byID[commandID] = w
	d.byKey[w.key] = append(d.byKey[w.key], w)
	d.mu.Unlock()
	return w.ch
}

func (d *ResponseDispatcher) Unregister(commandID string) {
	d.mu.Lock()
	if w, ok := d.byID[commandID]; ok {
		d.removeLocked(w)
	}
	d.mu.Unlock()
}

func (d *ResponseDispatcher) removeLocked(w *waiter) {
	delete(d.byID, w.commandID)
	list := d.byKey[w.key]
	for i, other := range list {
		if other == w {
			list = append(list[:i], list[i+1:]...)
			break
		}
	}
	if len(list) == 0 {
		delete(d.byKey, w.key)
	} else {
		d.byKey[w.key] = list
	}
}
