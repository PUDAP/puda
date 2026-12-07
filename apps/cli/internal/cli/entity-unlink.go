package cli

import (
	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/google/uuid"
	"github.com/spf13/cobra"
)

var entityUnlinkCmd = &cobra.Command{
	Use:   "unlink",
	Short: "Retract an entity link",
	Long: `Retract a link by its link_id. Links are append-only: this records a new
link whose "retracts" names the target and copies its entity, role, run,
machine and command. The result's link_id is the retraction's.

An already retracted link is "unchanged" (reporting the existing retraction).
An unknown link_id fails with NOT_FOUND; a retraction cannot itself be
retracted (INVALID_TARGET): link the entity again instead.

Example:
  puda entity unlink --link <link_id>`,
	Args: cobra.NoArgs,
	RunE: runEntityUnlink,
}

func init() {
	entityUnlinkCmd.Flags().String("link", "", "link_id to retract (required)")
}

func runEntityUnlink(cmd *cobra.Command, args []string) error {
	target, _ := cmd.Flags().GetString("link")
	result := newEntityResult(false)
	if target == "" {
		result.Error = entityErr(entityInvalidInput, "--link is required")
		return result.write(cmd.OutOrStdout())
	}
	if err := requireNATSProfile(); err != nil {
		result.Error = entityErr(entityNoNATS, "%v", err)
		return result.write(cmd.OutOrStdout())
	}
	store, err := db.Connect()
	if err != nil {
		result.Error = entityErr(entityDBError, "%v", err)
		return result.write(cmd.OutOrStdout())
	}
	defer store.Disconnect()
	outcome, err := store.UnlinkEntity(target, db.EntityLink{LinkID: uuid.Must(uuid.NewV7()).String(),
		LinkedAt: pudanats.GetCurrentTimestamp(), Source: "cli", Username: entityUsername()})
	if err != nil {
		result.Error = entityErr(entityDBError, "%v", err)
		return result.write(cmd.OutOrStdout())
	}
	item := entityItemResult{Index: 0, EntityID: outcome.Link.EntityID, Status: outcome.Status}
	if outcome.Code != "" {
		item.Error = &entityError{Code: outcome.Code, Message: outcome.Message}
	} else {
		item.LinkID = outcome.Link.LinkID
		item.Retracts = target
	}
	result.Results = append(result.Results, item)
	if outcome.Status == db.EntityCreated {
		result.publish(store, []entityEvent{{Subject: pudanats.EntityLinkSubject, MsgID: outcome.Link.LinkID, Payload: outcome.Link}})
	}
	return result.write(cmd.OutOrStdout())
}
