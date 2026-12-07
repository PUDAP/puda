package cli

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/google/uuid"
	"github.com/spf13/cobra"
)

var entityAddCmd = &cobra.Command{
	Use:   "add",
	Short: "Add or update registry entities",
	Long: `Add entities to the puda: registry in the project database.

Each item is {"id"?, "kind", "label"?, "attributes"?}. Without "id" the CLI
generates puda:<UUIDv7>. IDs must be in the puda: namespace. "kind" is 1-64
characters, "label" at most 256, "attributes" a JSON object (default {}).

An item equal to the current version (kind, label and attributes compared as
JSON) is "unchanged". A different one fails with CONFLICT unless --update is
given, which writes the next version ("updated"). A new ID is version 1
("created").

The whole batch (at most 10000 items) is validated first and written in one
transaction: if any item fails nothing is written and the others are
"skipped". --dry-run reports what would happen without writing or publishing.

Examples:
  puda entity add --kind sample --label "S-0412" --id puda:S-0412 --attr '{"mass_g":1.2}'
  puda entity add --json '[{"id":"puda:S-1","kind":"sample"},{"kind":"lot"}]'
  cat items.json | puda entity add --json - --update`,
	Args: cobra.NoArgs,
	RunE: runEntityAdd,
}

func init() {
	entityAddCmd.Flags().String("json", "", `Item object or array of items, or "-" to read stdin`)
	entityAddCmd.Flags().String("kind", "", "Kind of a single entity, e.g. sample (instead of --json)")
	entityAddCmd.Flags().String("label", "", "Label of the single entity")
	entityAddCmd.Flags().String("id", "", "ID of the single entity (puda:...; default puda:<UUIDv7>)")
	entityAddCmd.Flags().String("attr", "", "Attributes of the single entity as a JSON object")
	entityAddCmd.Flags().Bool("update", false, "Write a new version when an entity differs from its current version")
	entityAddCmd.Flags().Bool("dry-run", false, "Validate and report without writing or publishing")
}

type entityAddItem struct {
	ID         string          `json:"id"`
	Kind       string          `json:"kind"`
	Label      *string         `json:"label"`
	Attributes json.RawMessage `json:"attributes"`
}

// validateEntityAddItem checks one item and compacts its attributes,
// defaulting them to {}. It generates a puda: ID when none is given.
func validateEntityAddItem(item *entityAddItem) *entityError {
	if item.ID == "" {
		id, err := uuid.NewV7()
		if err != nil {
			return entityErr(entityInvalidInput, "failed to generate ID: %v", err)
		}
		item.ID = "puda:" + id.String()
	}
	if err := validateEntityID(item.ID); err != nil {
		return err
	}
	if !strings.HasPrefix(item.ID, "puda:") {
		return entityErr(entityInvalidID, "registry entity ID %q must be in the puda: namespace", item.ID)
	}
	if n := len([]rune(item.Kind)); n < 1 || n > 64 {
		return entityErr(entityInvalidInput, "kind must be 1-64 characters")
	}
	if item.Label != nil && len([]rune(*item.Label)) > 256 {
		return entityErr(entityInvalidInput, "label must be at most 256 characters")
	}
	attributes := bytes.TrimSpace(item.Attributes)
	if len(attributes) == 0 || string(attributes) == "null" {
		attributes = []byte("{}")
	}
	var object map[string]any
	if attributes[0] != '{' || json.Unmarshal(attributes, &object) != nil {
		return entityErr(entityInvalidInput, "attributes must be a JSON object")
	}
	var compact bytes.Buffer
	if err := json.Compact(&compact, attributes); err != nil {
		return entityErr(entityInvalidInput, "attributes must be a JSON object")
	}
	item.Attributes = compact.Bytes()
	return nil
}

func runEntityAdd(cmd *cobra.Command, args []string) error {
	flags := cmd.Flags()
	update, _ := flags.GetBool("update")
	dryRun, _ := flags.GetBool("dry-run")
	result := newEntityResult(true)
	result.DryRun = dryRun
	if !dryRun {
		if err := requireNATSProfile(); err != nil {
			result.Error = entityErr(entityNoNATS, "%v", err)
			return result.write(cmd.OutOrStdout())
		}
	}

	var items []entityAddItem
	var itemErrors []*entityError
	switch {
	case flags.Changed("json"):
		if flags.Changed("kind") || flags.Changed("label") || flags.Changed("id") || flags.Changed("attr") {
			result.Error = entityErr(entityInvalidInput, "use either --json or --kind/--label/--id/--attr, not both")
			return result.write(cmd.OutOrStdout())
		}
		raw, _ := flags.GetString("json")
		raws, err := readEntityItems(cmd, raw)
		if err != nil {
			result.Error = err
			return result.write(cmd.OutOrStdout())
		}
		items = make([]entityAddItem, len(raws))
		itemErrors = make([]*entityError, len(raws))
		for i, raw := range raws {
			itemErrors[i] = decodeEntityItem(raw, &items[i])
		}
	case flags.Changed("kind"):
		var item entityAddItem
		item.Kind, _ = flags.GetString("kind")
		item.ID, _ = flags.GetString("id")
		if flags.Changed("label") {
			label, _ := flags.GetString("label")
			item.Label = &label
		}
		attr, _ := flags.GetString("attr")
		item.Attributes = json.RawMessage(attr)
		items = []entityAddItem{item}
		itemErrors = []*entityError{nil}
	default:
		result.Error = entityErr(entityInvalidInput, "--json or --kind is required")
		return result.write(cmd.OutOrStdout())
	}

	username := entityUsername()
	now := pudanats.GetCurrentTimestamp()
	var entities []db.Entity
	var indexes []int
	for i := range items {
		if itemErrors[i] == nil {
			itemErrors[i] = validateEntityAddItem(&items[i])
		}
		result.Results = append(result.Results, entityItemResult{Index: i, EntityID: items[i].ID, Error: itemErrors[i]})
		if itemErrors[i] == nil {
			entities = append(entities, db.Entity{EntityID: items[i].ID, Kind: items[i].Kind, Label: items[i].Label,
				Attributes: items[i].Attributes, Username: username, CreatedAt: now})
			indexes = append(indexes, i)
		}
	}

	store, err := db.Connect()
	if err != nil {
		result.Error = entityErr(entityDBError, "%v", err)
		return result.write(cmd.OutOrStdout())
	}
	defer store.Disconnect()
	valid := len(entities) == len(items)
	outcomes, committed, err := store.AddEntities(entities, update, valid && !dryRun)
	if err != nil {
		result.Error = entityErr(entityDBError, "%v", err)
		return result.write(cmd.OutOrStdout())
	}

	var events []entityEvent
	for j, outcome := range outcomes {
		item := &result.Results[indexes[j]]
		item.Version = outcome.Entity.Version
		item.Status = outcome.Status
		if outcome.Code != "" {
			item.Error = &entityError{Code: outcome.Code, Message: outcome.Message}
		}
		if committed && (outcome.Status == db.EntityCreated || outcome.Status == db.EntityUpdated) {
			events = append(events, entityEvent{Subject: pudanats.EntityAddSubject,
				MsgID: fmt.Sprintf("%s@%d", outcome.Entity.EntityID, outcome.Entity.Version), Payload: outcome.Entity})
		}
	}
	result.publish(store, events)
	return result.write(cmd.OutOrStdout())
}
