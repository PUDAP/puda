package cli

import (
	"encoding/json"
	"fmt"
	"io"
	"regexp"
	"strings"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/spf13/cobra"
)

// entityCmd is the parent command for entity registry and run links.
var entityCmd = &cobra.Command{
	Use:   "entity",
	Short: "Entity registry and run links",
	Long: `Record which entities (samples, parts, lots, work orders) a run acted on.

An entity ID is prefix:value, e.g. puda:S-0412 or lims:S-0412. puda: is the
built-in registry ('entity add'); other prefixes name external systems and are
never resolved. A link never needs a registry entry.

Subcommands:
  add    - Add or update registry entities (puda: IDs)
  link   - Link entities to a run as input, output, subject or context
  unlink - Retract a link
  show   - Show an entity, its active links, runs and one-hop lineage

Every subcommand prints one JSON object and exits non-zero when "ok" is false.
New rows are written to the project database, then published to
puda.entity.add / puda.entity.link (Edge Protocol §12.1). A publish failure
keeps the local write and is reported as "published": false with
"publish_error"; it does not make "ok" false. "queued": true means the events
were stored in the project outbox and a later puda command that publishes
events (entity, run note, protocol run, machine start/end/home) sends them
first. "published": true means the
broker accepted every new row; ENTITY_EVENTS uses interest retention, so with
no logger consuming it the broker acks but keeps nothing.

Without an active NATS profile, add, link and unlink fail with
NATS_NOT_CONFIGURED before writing anything: add one with "puda profile add
<name> --servers nats://<host>:4222" and retry. --dry-run and show need none.`,
}

func init() {
	entityCmd.AddCommand(entityAddCmd, entityLinkCmd, entityUnlinkCmd, entityShowCmd)
}

// Error codes in entity results.
const (
	entityInvalidID    = "INVALID_ID"
	entityInvalidRole  = "INVALID_ROLE"
	entityInvalidInput = "INVALID_INPUT"
	entityTooLarge     = "BATCH_TOO_LARGE"
	entityDBError      = "DB_ERROR"
	entityNoNATS       = "NATS_NOT_CONFIGURED"
)

const entityBatchLimit = 10000

var (
	entityIDPattern        = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,31}:[!-~]{1,128}$`)
	entityMachineIDPattern = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)
	entityCommandIDPattern = regexp.MustCompile(`^[!-~]{1,128}$`)
	entityRoles            = map[string]bool{"input": true, "output": true, "subject": true, "context": true}
)

type entityError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func entityErr(code, format string, args ...any) *entityError {
	return &entityError{Code: code, Message: fmt.Sprintf(format, args...)}
}

func validateEntityID(id string) *entityError {
	if !entityIDPattern.MatchString(id) {
		return entityErr(entityInvalidID, "entity ID %q must match prefix:value (^[a-z][a-z0-9_-]{0,31}:[!-~]{1,128}$)", id)
	}
	return nil
}

type entitySummary struct {
	Created   int  `json:"created"`
	Updated   *int `json:"updated,omitempty"`
	Unchanged int  `json:"unchanged"`
	Skipped   int  `json:"skipped"`
	Failed    int  `json:"failed"`
}

type entityItemResult struct {
	Index    int          `json:"index"`
	EntityID string       `json:"entity_id,omitempty"`
	LinkID   string       `json:"link_id,omitempty"`
	Retracts string       `json:"retracts,omitempty"`
	Version  int          `json:"version,omitempty"`
	Status   string       `json:"status"`
	Error    *entityError `json:"error,omitempty"`
}

// entityResult is the output of add, link and unlink. When any item fails
// nothing is written: the other items are "skipped".
type entityResult struct {
	OK           bool               `json:"ok"`
	DryRun       bool               `json:"dry_run,omitempty"`
	Summary      entitySummary      `json:"summary"`
	Results      []entityItemResult `json:"results"`
	Published    bool               `json:"published"`
	PublishError string             `json:"publish_error,omitempty"`
	Queued       bool               `json:"queued,omitempty"`
	Error        *entityError       `json:"error,omitempty"`
}

func newEntityResult(withUpdated bool) *entityResult {
	result := &entityResult{Results: []entityItemResult{}}
	if withUpdated {
		result.Summary.Updated = new(int)
	}
	return result
}

// finish sets ok, marks the rest of a failed batch skipped and counts statuses.
func (r *entityResult) finish() {
	r.OK = r.Error == nil
	for _, item := range r.Results {
		if item.Error != nil {
			r.OK = false
		}
	}
	for i := range r.Results {
		item := &r.Results[i]
		if item.Error != nil {
			*item = entityItemResult{Index: item.Index, EntityID: item.EntityID, Status: "failed", Error: item.Error}
		} else if !r.OK {
			*item = entityItemResult{Index: item.Index, EntityID: item.EntityID, Status: "skipped"}
		}
		switch item.Status {
		case db.EntityCreated:
			r.Summary.Created++
		case db.EntityUpdated:
			*r.Summary.Updated++
		case db.EntityUnchanged:
			r.Summary.Unchanged++
		case "skipped":
			r.Summary.Skipped++
		case "failed":
			r.Summary.Failed++
		}
	}
}

// entityEvent is one new row to publish after the local commit.
type entityEvent struct {
	Subject string
	MsgID   string
	Payload any
}

// publishEntityEvents publishes events in order, after the events earlier
// commands queued in store's outbox (pudanats.FlushOutbox), and stops at the
// first failure. Tests replace it.
var publishEntityEvents = func(store *db.Store, events []entityEvent) error {
	nc, err := connectNATS()
	if err != nil {
		return err
	}
	defer nc.Close()
	js, err := nc.JetStream()
	if err != nil {
		return fmt.Errorf("failed to create JetStream context: %w", err)
	}
	pudanats.FlushOutbox(js, store)
	for _, event := range events {
		if err := pudanats.PublishEntityEvent(js, event.Subject, event.MsgID, event.Payload); err != nil {
			return err
		}
	}
	return nil
}

// publish publishes the new rows' events. When that fails they are all
// stored in store's outbox for a later command to send ("queued": true);
// events the broker already accepted are sent again, which the broker and
// loggers de-duplicate.
func (r *entityResult) publish(store *db.Store, events []entityEvent) {
	if len(events) == 0 {
		return
	}
	err := publishEntityEvents(store, events)
	if err == nil {
		r.Published = true
		return
	}
	r.PublishError = err.Error()
	r.Queued = true
	for _, event := range events {
		r.Queued = pudanats.QueueEvent(store, event.Subject, event.MsgID, event.Payload, err) && r.Queued
	}
}

// writeEntityJSON prints v as the command's one JSON result. A false ok
// exits non-zero without further stderr output.
func writeEntityJSON(w io.Writer, v any, ok bool) error {
	data, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	if _, err := fmt.Fprintln(w, string(data)); err != nil {
		return err
	}
	if !ok {
		return &reportedError{msg: "entity command failed"}
	}
	return nil
}

func (r *entityResult) write(w io.Writer) error {
	r.finish()
	return writeEntityJSON(w, r, r.OK)
}

// readEntityItems parses --json: one object, an array of objects, or "-" to
// read either from stdin.
func readEntityItems(cmd *cobra.Command, raw string) ([]json.RawMessage, *entityError) {
	if raw == "-" {
		data, err := io.ReadAll(cmd.InOrStdin())
		if err != nil {
			return nil, entityErr(entityInvalidInput, "failed to read stdin: %v", err)
		}
		raw = string(data)
	}
	raw = strings.TrimSpace(raw)
	var items []json.RawMessage
	if strings.HasPrefix(raw, "[") {
		if err := json.Unmarshal([]byte(raw), &items); err != nil {
			return nil, entityErr(entityInvalidInput, "--json is not a JSON array: %v", err)
		}
	} else {
		if !json.Valid([]byte(raw)) {
			return nil, entityErr(entityInvalidInput, "--json must be a JSON object or array of objects")
		}
		items = []json.RawMessage{json.RawMessage(raw)}
	}
	if len(items) == 0 {
		return nil, entityErr(entityInvalidInput, "--json has no items")
	}
	if len(items) > entityBatchLimit {
		return nil, entityErr(entityTooLarge, "%d items exceed the limit of %d per batch", len(items), entityBatchLimit)
	}
	return items, nil
}

// decodeEntityItem decodes one JSON object strictly: unknown keys such as
// username are rejected.
func decodeEntityItem(raw json.RawMessage, v any) *entityError {
	if !strings.HasPrefix(strings.TrimSpace(string(raw)), "{") {
		return entityErr(entityInvalidInput, "item must be a JSON object")
	}
	decoder := json.NewDecoder(strings.NewReader(string(raw)))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(v); err != nil {
		return entityErr(entityInvalidInput, "invalid item: %v", err)
	}
	return nil
}

// entityUsername is the PUDA login recorded on CLI rows, nil if unknown.
func entityUsername() *string {
	cfg, err := puda.LoadGlobalConfig()
	if err != nil || cfg.User.Username == "" {
		return nil
	}
	username := cfg.User.Username
	return &username
}

// optionalString returns nil for an empty string.
func optionalString(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}
