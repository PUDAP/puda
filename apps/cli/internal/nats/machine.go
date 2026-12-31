package nats

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	natsio "github.com/nats-io/nats.go"
)

const (
	kvBucketMachineState    = "MACHINE_STATE"
	kvBucketMachineCommands = "MACHINE_COMMANDS"
	fleetPingSubject        = "puda.cmd.ping"
)

// PingResult is the outcome of a direct Core NATS ping request.
type PingResult struct {
	MachineID  string `json:"machine_id"`
	Status     string `json:"status"`
	Timestamp  string `json:"timestamp,omitempty"`
	SDKVersion string `json:"sdk_version,omitempty"`
	// ProtocolVersion is the Edge Protocol "MAJOR.MINOR" the edge speaks;
	// empty for edges that predate Edge Protocol 1.0. SDKVersion is informational.
	ProtocolVersion string   `json:"protocol_version,omitempty"`
	UptimeSeconds   float64  `json:"uptime_seconds,omitempty"`
	RunStatus       string   `json:"run_status,omitempty"`
	Description     string   `json:"description,omitempty"`
	LocalIP         string   `json:"local_ip,omitempty"`
	TailscaleIP     string   `json:"tailscale_ip,omitempty"`
	MagicDNS        string   `json:"magicdns,omitempty"`
	LatencyMS       float64  `json:"latency_ms,omitempty"`
	Error           string   `json:"error,omitempty"`
	EncryptKID      string   `json:"e2e_encrypt_kid,omitempty"`
	DecryptKIDs     []string `json:"e2e_decrypt_kids,omitempty"`
	Persist         *bool    `json:"e2e_persist,omitempty"`
	// TlmStreams is nil for edges on SDK versions that predate telemetry streams.
	TlmStreams []TlmStream `json:"tlm_streams,omitempty"`
}

// TlmStream is a telemetry stream advertised by an edge in its pong reply.
type TlmStream struct {
	Name        string   `json:"name"`
	Subject     string   `json:"subject"`
	Interval    *float64 `json:"interval"`
	Description string   `json:"description,omitempty"`
}

// MachineCommands is the complete MACHINE_COMMANDS payload. Commands is kept
// for human display; Catalog is the machine-readable validation source.
type MachineCommands struct {
	Commands string           `json:"commands"`
	Catalog  []MachineCommand `json:"catalog"`
	// Hooks lists the lifecycle hooks the driver implements (pause, resume,
	// reset, estop, abort, shutdown). Nil when it has none.
	Hooks []string `json:"hooks"`
}

type MachineCommand struct {
	Name      string                `json:"name"`
	Signature string                `json:"signature"`
	Doc       *string               `json:"doc"`
	Safety    *MachineCommandSafety `json:"safety"`
	// Data describes what the command produces. Nil without @data.
	Data *MachineCommandData `json:"data,omitempty"`
	// Concurrent is true if the command may run at the same time as other
	// concurrent commands of the machine (§8.7).
	Concurrent    bool                        `json:"concurrent,omitempty"`
	Parameters    map[string]CatalogParameter `json:"parameters,omitempty"`
	DocPresent    bool                        `json:"-"`
	SafetyPresent bool                        `json:"-"`
}

type CatalogParameter struct {
	Required bool            `json:"required"`
	Schema   json.RawMessage `json:"schema"`
}

type MachineCommandSafety struct {
	Summary       string   `json:"summary"`
	Hazards       []string `json:"hazards"`
	Requires      *string  `json:"requires"`
	ForbiddenWhen *string  `json:"forbidden_when"`
	Confirm       *bool    `json:"confirm"`
}

// MachineCommandData describes the data a command produces (@data).
type MachineCommandData struct {
	Summary string   `json:"summary"`
	Format  *string  `json:"format"`
	Uses    []string `json:"uses"`
	// Stream names the telemetry stream with this data while the command runs;
	// {parameter} stands for a parameter's value. Nil when there is none.
	Stream *string `json:"stream,omitempty"`
}

// TlmStreamSubject returns the subject of a machine's telemetry stream.
func TlmStreamSubject(machineID, stream string) string {
	return fmt.Sprintf("puda.%s.tlm.stream.%s", strings.ReplaceAll(machineID, ".", "-"), stream)
}

// WatchEvent represents a single message from a machine (telemetry, event, or command).
type WatchEvent struct {
	Timestamp time.Time       `json:"timestamp"`
	Subject   string          `json:"subject"`
	MachineID string          `json:"machine_id"`
	Category  string          `json:"category"` // "tlm", "evt", or "cmd"
	Topic     string          `json:"topic"`
	Data      json.RawMessage `json:"data"`
}

// WatchOpts configures SubscribeMachineSubjects.
type WatchOpts struct {
	// IncludeHeartbeat must be true to receive heartbeat messages unless a
	// subject names tlm.heartbeat explicitly. Heartbeats are excluded by
	// default because they are high-frequency.
	IncludeHeartbeat bool
}

func parsePong(data []byte) (PingResult, bool) {
	var pong PingResult
	if err := json.Unmarshal(data, &pong); err != nil {
		return PingResult{}, false
	}
	if pong.Status != "pong" || pong.MachineID == "" {
		return PingResult{}, false
	}
	return pong, true
}

func parsePongReply(msg *natsio.Msg) (PingResult, bool) {
	plain, err := Open(msg.Subject, msg.Data)
	if err != nil {
		return PingResult{}, false
	}
	return parsePong(plain)
}

func machineIDFromPong(data []byte) (string, bool) {
	pong, ok := parsePong(data)
	return pong.MachineID, ok
}

func uniqueMachineIDs(machineIDs []string) []string {
	unique := make([]string, 0, len(machineIDs))
	seen := make(map[string]struct{}, len(machineIDs))
	for _, machineID := range machineIDs {
		if _, exists := seen[machineID]; exists {
			continue
		}
		seen[machineID] = struct{}{}
		unique = append(unique, machineID)
	}
	return unique
}

func machinePingSubject(machineID string) string {
	return fmt.Sprintf("puda.%s.cmd.ping", strings.ReplaceAll(machineID, ".", "-"))
}

func watchEventFromMsg(msg *natsio.Msg) (WatchEvent, bool) {
	parts := strings.Split(msg.Subject, ".")
	if len(parts) < 4 {
		return WatchEvent{}, false
	}

	var data json.RawMessage
	payload, err := Open(msg.Subject, msg.Data)
	if err != nil {
		return WatchEvent{}, false
	}
	if json.Valid(payload) {
		data = payload
	} else {
		data, _ = json.Marshal(string(payload))
	}

	return WatchEvent{
		Timestamp: time.Now().UTC(),
		Subject:   msg.Subject,
		MachineID: parts[1],
		Category:  parts[2],
		Topic:     strings.Join(parts[3:], "."),
		Data:      data,
	}, true
}

func validateWatchSubject(subject string) error {
	tokens := strings.Split(subject, ".")
	if len(tokens) < 2 || tokens[0] != "puda" {
		return fmt.Errorf("invalid subject %q: must start with puda.", subject)
	}
	for i, token := range tokens {
		if token == "" || strings.ContainsAny(token, " \t\r\n") {
			return fmt.Errorf("invalid subject %q: empty token or whitespace", subject)
		}
		if strings.Contains(token, ">") && (token != ">" || i != len(tokens)-1) {
			return fmt.Errorf("invalid subject %q: > must be the last token", subject)
		}
		if strings.Contains(token, "*") && token != "*" {
			return fmt.Errorf("invalid subject %q: * must be a whole token", subject)
		}
	}
	return nil
}

// WatchSubjects returns the NATS subjects to subscribe to. Explicit subjects
// are validated and used as-is; otherwise each machine ID maps to
// puda.<machine_id>.>, or puda.*.> when there are none.
func WatchSubjects(machineIDs, subjects []string) ([]string, error) {
	if len(subjects) > 0 && len(machineIDs) > 0 {
		return nil, fmt.Errorf("pass either subject arguments or --machines, not both")
	}
	if len(subjects) > 0 {
		for _, subject := range subjects {
			if err := validateWatchSubject(subject); err != nil {
				return nil, err
			}
		}
		return uniqueMachineIDs(subjects), nil
	}
	if len(machineIDs) == 0 {
		return []string{"puda.*.>"}, nil
	}
	out := make([]string, 0, len(machineIDs))
	for _, id := range uniqueMachineIDs(machineIDs) {
		out = append(out, fmt.Sprintf("puda.%s.>", strings.ReplaceAll(id, ".", "-")))
	}
	return out, nil
}

// subjectsNameHeartbeat reports whether any subject explicitly targets
// tlm.heartbeat, in which case heartbeats are not filtered out.
func subjectsNameHeartbeat(subjects []string) bool {
	for _, subject := range subjects {
		tokens := strings.Split(subject, ".")
		if len(tokens) >= 4 && tokens[2] == "tlm" && tokens[3] == "heartbeat" {
			return true
		}
	}
	return false
}

// PingMachines sends direct Core NATS ping requests concurrently.
//
// Each request collects every reply on its own inbox until a valid pong from
// the target machine arrives or the timeout expires. Other subscribers on
// puda.<id>.cmd.* (for example a JetStream consumer answering -NAK) may reply
// first; their replies are ignored instead of marking the machine offline.
func PingMachines(nc *natsio.Conn, machineIDs []string, timeout time.Duration) []PingResult {
	unique := uniqueMachineIDs(machineIDs)
	results := make([]PingResult, len(unique))
	var wg sync.WaitGroup
	for i, machineID := range unique {
		wg.Add(1)
		go func() {
			defer wg.Done()
			results[i] = pingMachine(nc, machineID, timeout)
		}()
	}
	wg.Wait()
	return results
}

func pingMachine(nc *natsio.Conn, machineID string, timeout time.Duration) PingResult {
	started := time.Now()
	subject := machinePingSubject(machineID)
	fail := func(err string) PingResult {
		latencyMS := float64(time.Since(started)) / float64(time.Millisecond)
		return PingResult{MachineID: machineID, Status: "error", LatencyMS: latencyMS, Error: err}
	}
	body, err := Seal(subject, []byte("ping"))
	if err != nil {
		return PingResult{MachineID: machineID, Status: "error", Error: err.Error()}
	}
	inbox := natsio.NewInbox()
	sub, err := nc.SubscribeSync(inbox)
	if err != nil {
		return fail(fmt.Sprintf("failed to subscribe to ping reply: %v", err))
	}
	defer sub.Unsubscribe()
	if err := nc.PublishRequest(subject, inbox, body); err != nil {
		return fail(fmt.Sprintf("failed to publish ping: %v", err))
	}
	pong, err := awaitPong(sub.NextMsg, time.Now().Add(timeout))
	if err != nil {
		return fail(err.Error())
	}
	pong.LatencyMS = float64(time.Since(started)) / float64(time.Millisecond)
	return pong
}

// awaitPong reads replies until a valid pong arrives. Replies
// that are not pongs are skipped; if only such replies arrive before the
// deadline, the error says so.
func awaitPong(next func(time.Duration) (*natsio.Msg, error), deadline time.Time) (PingResult, error) {
	ignored := 0
	for {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			break
		}
		msg, err := next(remaining)
		if errors.Is(err, natsio.ErrTimeout) {
			break
		}
		if err != nil {
			return PingResult{}, err
		}
		if len(msg.Data) == 0 && msg.Header.Get("Status") == "503" {
			return PingResult{}, natsio.ErrNoResponders
		}
		pong, ok := parsePongReply(msg)
		if !ok {
			ignored++
			continue
		}
		return pong, nil
	}
	if ignored > 0 {
		return PingResult{}, fmt.Errorf("invalid pong response: no valid pong before timeout (ignored %d non-pong replies)", ignored)
	}
	return PingResult{}, natsio.ErrTimeout
}

// SubscribeMachineSubjects subscribes to each subject (see WatchSubjects) and
// multiplexes all messages into a single channel.
func SubscribeMachineSubjects(ctx context.Context, nc *natsio.Conn, subjects []string, opts WatchOpts) (<-chan WatchEvent, error) {
	ch := make(chan WatchEvent, 64)
	dropHeartbeat := !opts.IncludeHeartbeat && !subjectsNameHeartbeat(subjects)

	handler := func(msg *natsio.Msg) {
		evt, ok := watchEventFromMsg(msg)
		if !ok || (dropHeartbeat && evt.Category == "tlm" && evt.Topic == "heartbeat") {
			return
		}
		select {
		case ch <- evt:
		case <-ctx.Done():
		}
	}

	subs := make([]*natsio.Subscription, 0, len(subjects))
	for _, subject := range subjects {
		sub, err := nc.Subscribe(subject, handler)
		if err != nil {
			for _, s := range subs {
				s.Unsubscribe()
			}
			close(ch)
			return nil, fmt.Errorf("failed to subscribe to %s: %w", subject, err)
		}
		subs = append(subs, sub)
	}

	go func() {
		<-ctx.Done()
		for _, s := range subs {
			s.Unsubscribe()
		}
		nc.Flush()
		close(ch)
	}()

	return ch, nil
}

// ListMachinePongs broadcasts a Core NATS ping and gathers unique pong replies.
func ListMachinePongs(nc *natsio.Conn, timeout time.Duration) ([]PingResult, error) {
	seen := make(map[string]PingResult)
	inbox := natsio.NewInbox()
	sub, err := nc.SubscribeSync(inbox)
	if err != nil {
		return nil, fmt.Errorf("failed to subscribe to ping replies: %w", err)
	}
	defer sub.Unsubscribe()
	if err := sub.SetPendingLimits(1_000_000, 256*1024*1024); err != nil {
		return nil, fmt.Errorf("failed to set ping reply buffer limits: %w", err)
	}
	if err := nc.Flush(); err != nil {
		return nil, fmt.Errorf("failed to activate ping reply inbox: %w", err)
	}
	body, err := Seal(fleetPingSubject, []byte("ping"))
	if err != nil {
		return nil, err
	}
	if err := nc.PublishRequest(fleetPingSubject, inbox, body); err != nil {
		return nil, fmt.Errorf("failed to publish fleet ping: %w", err)
	}
	if err := nc.Flush(); err != nil {
		return nil, fmt.Errorf("failed to flush fleet ping: %w", err)
	}

	deadline := time.Now().Add(timeout)
	for {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			break
		}
		msg, err := sub.NextMsg(remaining)
		if errors.Is(err, natsio.ErrTimeout) || errors.Is(err, natsio.ErrNoResponders) {
			break
		}
		if err != nil {
			return nil, fmt.Errorf("failed while collecting ping replies: %w", err)
		}
		pong, ok := parsePongReply(msg)
		if !ok {
			continue
		}
		if _, exists := seen[pong.MachineID]; exists {
			continue
		}
		seen[pong.MachineID] = pong
	}

	results := make([]PingResult, 0, len(seen))
	for _, pong := range seen {
		results = append(results, pong)
	}
	return results, nil
}

// ListMachines broadcasts a Core NATS ping and gathers unique pong replies.
func ListMachines(nc *natsio.Conn, timeout time.Duration) ([]string, error) {
	pongs, err := ListMachinePongs(nc, timeout)
	if err != nil {
		return nil, err
	}
	machines := make([]string, 0, len(pongs))
	for _, pong := range pongs {
		machines = append(machines, pong.MachineID)
	}
	return machines, nil
}

// ListMachineStateMachines returns machine IDs that have a key in MACHINE_STATE.
func ListMachineStateMachines(nc *natsio.Conn) ([]string, error) {
	js, err := nc.JetStream()
	if err != nil {
		return nil, fmt.Errorf("failed to get JetStream context: %w", err)
	}

	kv, err := js.KeyValue(kvBucketMachineState)
	if err != nil {
		// Bucket not created yet — no persisted state.
		return []string{}, nil
	}

	keys, err := kv.Keys()
	if err != nil {
		if errors.Is(err, natsio.ErrNoKeysFound) {
			return []string{}, nil
		}
		return nil, fmt.Errorf("failed to list MACHINE_STATE keys: %w", err)
	}
	return keys, nil
}

// GetMachineCommands retrieves the human and structured command catalogs.
func GetMachineCommands(nc *natsio.Conn, machineID string) (MachineCommands, error) {
	js, err := nc.JetStream()
	if err != nil {
		return MachineCommands{}, fmt.Errorf("failed to get JetStream context: %w", err)
	}
	kv, err := js.KeyValue(kvBucketMachineCommands)
	if err != nil {
		return MachineCommands{}, fmt.Errorf("failed to get KV bucket: %w", err)
	}

	entry, err := kv.Get(machineID)
	if err != nil {
		return MachineCommands{}, fmt.Errorf("failed to get %s commands: %w", machineID, err)
	}
	plain, err := OpenKV(kvBucketMachineCommands, machineID, entry.Value())
	if err != nil {
		return MachineCommands{}, err
	}
	return parseMachineCommands(plain)
}

func parseMachineCommands(data []byte) (MachineCommands, error) {
	var raw struct {
		Commands *string           `json:"commands"`
		Catalog  []json.RawMessage `json:"catalog"`
		Hooks    []string          `json:"hooks"`
	}
	if err := json.Unmarshal(data, &raw); err != nil {
		return MachineCommands{}, fmt.Errorf("failed to parse commands JSON: %w", err)
	}
	if raw.Commands == nil {
		return MachineCommands{}, fmt.Errorf("failed to parse commands JSON: missing commands field")
	}
	if raw.Catalog == nil {
		return MachineCommands{}, fmt.Errorf("failed to parse commands JSON: missing catalog field")
	}

	result := MachineCommands{Commands: *raw.Commands, Catalog: make([]MachineCommand, 0, len(raw.Catalog)), Hooks: raw.Hooks}
	for index, rawEntry := range raw.Catalog {
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(rawEntry, &fields); err != nil {
			return MachineCommands{}, fmt.Errorf("failed to parse catalog[%d]: %w", index, err)
		}
		for _, field := range []string{"name", "signature", "doc", "safety"} {
			if _, ok := fields[field]; !ok {
				return MachineCommands{}, fmt.Errorf("failed to parse catalog[%d]: missing %s field", index, field)
			}
		}
		var entry MachineCommand
		if err := json.Unmarshal(rawEntry, &entry); err != nil {
			return MachineCommands{}, fmt.Errorf("failed to parse catalog[%d]: %w", index, err)
		}
		entry.DocPresent = true
		entry.SafetyPresent = true
		if entry.Name == "" || entry.Signature == "" {
			return MachineCommands{}, fmt.Errorf("failed to parse catalog[%d]: name and signature must be non-empty", index)
		}
		if entry.Safety != nil {
			var safetyFields map[string]json.RawMessage
			if err := json.Unmarshal(fields["safety"], &safetyFields); err != nil {
				return MachineCommands{}, fmt.Errorf("failed to parse catalog[%d] safety: %w", index, err)
			}
			for _, field := range []string{"summary", "hazards", "requires", "forbidden_when", "confirm"} {
				if _, ok := safetyFields[field]; !ok {
					return MachineCommands{}, fmt.Errorf("failed to parse catalog[%d] safety: missing %s field", index, field)
				}
			}
			if entry.Safety.Summary == "" || entry.Safety.Hazards == nil || entry.Safety.Confirm == nil {
				return MachineCommands{}, fmt.Errorf("failed to parse catalog[%d] safety: malformed required fields", index)
			}
		}
		result.Catalog = append(result.Catalog, entry)
	}
	return result, nil
}

// GetMachineState retrieves the state of a specific machine from KV store.
func GetMachineState(nc *natsio.Conn, machineID string) (json.RawMessage, error) {
	js, err := nc.JetStream()
	if err != nil {
		return nil, fmt.Errorf("failed to get JetStream context: %w", err)
	}

	kv, err := js.KeyValue(kvBucketMachineState)
	if err != nil {
		return nil, fmt.Errorf("KV bucket not found: %w", err)
	}

	entry, err := kv.Get(machineID)
	if err != nil {
		return nil, fmt.Errorf("failed to get machine state: %w", err)
	}

	plain, err := OpenKV(kvBucketMachineState, machineID, entry.Value())
	if err != nil {
		return nil, err
	}
	state := append(json.RawMessage(nil), plain...)
	if !json.Valid(state) {
		return nil, fmt.Errorf("failed to parse state JSON")
	}

	return state, nil
}
