package cli

import (
	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/google/uuid"
	"github.com/spf13/cobra"
)

var entityLinkCmd = &cobra.Command{
	Use:   "link",
	Short: "Link entities to a run",
	Long: `Link entities to an existing run in the project database.

Each item is {"entity_id", "role", "machine_id"?, "command_id"?}. Roles:
  input   - used or consumed by the run
  output  - produced by the run
  subject - processed or measured, not consumed
  context - work order, batch record, fixture
--machine and --command are defaults for items that do not set them. The
entity does not need to be in the registry; any prefix:value ID is accepted.

An identical active link (same entity, role, run, machine and command) is
"unchanged" and reports its link_id. Otherwise a new link is "created".
The run must exist (RUN_NOT_FOUND). The whole batch (at most 10000 items) is
validated first and written in one transaction: if any item fails nothing is
written and the others are "skipped". --dry-run reports what would happen
without writing or publishing.

Examples:
  puda entity link --run <run_id> --json '{"entity_id":"puda:S-0412","role":"input"}'
  puda entity link --run <run_id> --machine first --json '[{"entity_id":"lims:S-1","role":"subject"},{"entity_id":"puda:P-9","role":"output"}]'`,
	Args: cobra.NoArgs,
	RunE: runEntityLink,
}

func init() {
	entityLinkCmd.Flags().String("run", "", "Existing run ID (required)")
	entityLinkCmd.Flags().String("machine", "", "Default machine_id for items")
	entityLinkCmd.Flags().String("command", "", "Default command_id for items")
	entityLinkCmd.Flags().String("json", "", `Item object or array of items, or "-" to read stdin (required)`)
	entityLinkCmd.Flags().Bool("dry-run", false, "Validate and report without writing or publishing")
}

type entityLinkItem struct {
	EntityID  string  `json:"entity_id"`
	Role      string  `json:"role"`
	MachineID *string `json:"machine_id"`
	CommandID *string `json:"command_id"`
}

func validateEntityLink(link db.EntityLink) *entityError {
	if err := validateEntityID(link.EntityID); err != nil {
		return err
	}
	if !entityRoles[link.Role] {
		return entityErr(entityInvalidRole, "role %q must be input, output, subject or context", link.Role)
	}
	if link.MachineID != nil && !entityMachineIDPattern.MatchString(*link.MachineID) {
		return entityErr(entityInvalidInput, "machine_id %q must match ^[A-Za-z0-9_-]+$", *link.MachineID)
	}
	if link.CommandID != nil && !entityCommandIDPattern.MatchString(*link.CommandID) {
		return entityErr(entityInvalidInput, "command_id %q must be 1-128 printable ASCII characters without spaces", *link.CommandID)
	}
	return nil
}

func runEntityLink(cmd *cobra.Command, args []string) error {
	flags := cmd.Flags()
	runID, _ := flags.GetString("run")
	machineID, _ := flags.GetString("machine")
	commandID, _ := flags.GetString("command")
	raw, _ := flags.GetString("json")
	dryRun, _ := flags.GetBool("dry-run")
	result := newEntityResult(false)
	result.DryRun = dryRun
	if !dryRun {
		if err := requireNATSProfile(); err != nil {
			result.Error = entityErr(entityNoNATS, "%v", err)
			return result.write(cmd.OutOrStdout())
		}
	}

	if runID == "" || len(runID) > 128 {
		result.Error = entityErr(entityInvalidInput, "--run is required (1-128 characters)")
		return result.write(cmd.OutOrStdout())
	}
	if !flags.Changed("json") {
		result.Error = entityErr(entityInvalidInput, "--json is required")
		return result.write(cmd.OutOrStdout())
	}
	raws, itemsErr := readEntityItems(cmd, raw)
	if itemsErr != nil {
		result.Error = itemsErr
		return result.write(cmd.OutOrStdout())
	}

	username := entityUsername()
	now := pudanats.GetCurrentTimestamp()
	var links []db.EntityLink
	var indexes []int
	for i, raw := range raws {
		var item entityLinkItem
		itemErr := decodeEntityItem(raw, &item)
		link := db.EntityLink{LinkID: uuid.Must(uuid.NewV7()).String(), LinkedAt: now, EntityID: item.EntityID,
			Role: item.Role, RunID: runID, MachineID: item.MachineID, CommandID: item.CommandID, Source: "cli", Username: username}
		if link.MachineID == nil {
			link.MachineID = optionalString(machineID)
		}
		if link.CommandID == nil {
			link.CommandID = optionalString(commandID)
		}
		if itemErr == nil {
			itemErr = validateEntityLink(link)
		}
		result.Results = append(result.Results, entityItemResult{Index: i, EntityID: item.EntityID, Error: itemErr})
		if itemErr == nil {
			links = append(links, link)
			indexes = append(indexes, i)
		}
	}

	store, err := db.Connect()
	if err != nil {
		result.Error = entityErr(entityDBError, "%v", err)
		return result.write(cmd.OutOrStdout())
	}
	defer store.Disconnect()
	outcomes, committed, err := store.LinkEntities(links, len(links) == len(raws) && !dryRun)
	if err != nil {
		result.Error = entityErr(entityDBError, "%v", err)
		return result.write(cmd.OutOrStdout())
	}

	var events []entityEvent
	for j, outcome := range outcomes {
		item := &result.Results[indexes[j]]
		item.Status = outcome.Status
		if outcome.Code != "" {
			item.Error = &entityError{Code: outcome.Code, Message: outcome.Message}
		}
		// A dry run's new link_id is never written, so it is not reported.
		if outcome.Status == db.EntityUnchanged || committed {
			item.LinkID = outcome.Link.LinkID
		}
		if committed && outcome.Status == db.EntityCreated {
			events = append(events, entityEvent{Subject: pudanats.EntityLinkSubject, MsgID: outcome.Link.LinkID, Payload: outcome.Link})
		}
	}
	result.publish(store, events)
	return result.write(cmd.OutOrStdout())
}
