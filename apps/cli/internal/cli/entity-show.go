package cli

import (
	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/spf13/cobra"
)

var entityShowCmd = &cobra.Command{
	Use:   "show <entity_id>",
	Short: "Show an entity, its active links and one-hop lineage",
	Long: `Show one entity from the project database as JSON:
  entity       - current registry version, or null (links need no registry entry)
  links        - active links (not retractions, not retracted)
  runs         - the runs of those links
  derived_from - entities linked as input or subject in runs where this
                 entity is an output
  used_in      - entities linked as output in runs where this entity is an
                 input or subject
Lineage is one run away only; call show again to follow it further.

Example:
  puda entity show puda:S-0412`,
	RunE: runEntityShow,
}

type entityShowEntity struct {
	Kind       string  `json:"kind"`
	Label      *string `json:"label"`
	Attributes any     `json:"attributes"`
	Version    int     `json:"version"`
	CreatedAt  string  `json:"created_at"`
	Username   *string `json:"username"`
}

type entityShowLink struct {
	LinkID    string  `json:"link_id"`
	RunID     string  `json:"run_id"`
	Role      string  `json:"role"`
	MachineID *string `json:"machine_id"`
	CommandID *string `json:"command_id"`
	Source    string  `json:"source"`
	Username  *string `json:"username"`
	LinkedAt  string  `json:"linked_at"`
}

type entityShowResult struct {
	OK          bool              `json:"ok"`
	EntityID    string            `json:"entity_id"`
	Entity      *entityShowEntity `json:"entity"`
	Links       []entityShowLink  `json:"links"`
	Runs        []db.EntityRun    `json:"runs"`
	DerivedFrom []db.EntityHop    `json:"derived_from"`
	UsedIn      []db.EntityHop    `json:"used_in"`
	Error       *entityError      `json:"error,omitempty"`
}

func runEntityShow(cmd *cobra.Command, args []string) error {
	result := entityShowResult{Links: []entityShowLink{}, Runs: []db.EntityRun{}, DerivedFrom: []db.EntityHop{}, UsedIn: []db.EntityHop{}}
	if len(args) != 1 {
		result.Error = entityErr(entityInvalidInput, "exactly one entity_id is required")
		return writeEntityJSON(cmd.OutOrStdout(), result, false)
	}
	result.EntityID = args[0]
	if err := validateEntityID(args[0]); err != nil {
		result.Error = err
		return writeEntityJSON(cmd.OutOrStdout(), result, false)
	}
	store, err := db.Connect()
	if err != nil {
		result.Error = entityErr(entityDBError, "%v", err)
		return writeEntityJSON(cmd.OutOrStdout(), result, false)
	}
	defer store.Disconnect()
	view, err := store.ShowEntity(args[0])
	if err != nil {
		result.Error = entityErr(entityDBError, "%v", err)
		return writeEntityJSON(cmd.OutOrStdout(), result, false)
	}
	if e := view.Entity; e != nil {
		result.Entity = &entityShowEntity{Kind: e.Kind, Label: e.Label, Attributes: e.Attributes,
			Version: e.Version, CreatedAt: e.CreatedAt, Username: e.Username}
	}
	for _, link := range view.Links {
		result.Links = append(result.Links, entityShowLink{LinkID: link.LinkID, RunID: link.RunID, Role: link.Role,
			MachineID: link.MachineID, CommandID: link.CommandID, Source: link.Source, Username: link.Username, LinkedAt: link.LinkedAt})
	}
	result.Runs, result.DerivedFrom, result.UsedIn = view.Runs, view.DerivedFrom, view.UsedIn
	result.OK = true
	return writeEntityJSON(cmd.OutOrStdout(), result, true)
}
