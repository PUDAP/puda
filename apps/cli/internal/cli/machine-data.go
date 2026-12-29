package cli

import (
	"fmt"
	"strings"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/spf13/cobra"
)

var machineDataCommandName string

type machineDataEntry struct {
	Command string   `json:"command"`
	Summary string   `json:"summary"`
	Format  *string  `json:"format"`
	Uses    []string `json:"uses"`
	Stream  *string  `json:"stream"`
}

var machineDataCmd = &cobra.Command{
	Use:   "data <machine_id>",
	Short: "Show what data a machine's commands produce",
	Long: `Show the data each command of a machine produces, as declared with @data
in the edge driver: what the data means (summary), its format (e.g. csv, png,
xy, mpr) and what it can be used for (uses). Commands without @data are
omitted.

stream is the subject on which the command also publishes this data live while
it runs, or null. Replace a {parameter} in it with the value you pass to the
command, and start puda machine watch on it before the command: samples are not
kept. The command's result is still the complete data.

Use --command to show one or more commands by name (comma-separated).

Examples:
  puda machine data biologic
  puda machine data xrd --command scan`,
	Args: cobra.ExactArgs(1),
	RunE: func(cmd *cobra.Command, args []string) error {
		nc, err := connectMachineNATS()
		if err != nil {
			return err
		}
		defer nc.Close()
		payload, err := pudanats.GetMachineCommands(nc, args[0])
		if err != nil {
			return err
		}
		entries, err := machineDataEntries(args[0], payload.Catalog, machineDataCommandName)
		if err != nil {
			return err
		}
		if machineHuman {
			fmt.Fprint(cmd.OutOrStdout(), formatMachineData(entries))
			return nil
		}
		return writeJSON(cmd.OutOrStdout(), struct {
			MachineID string             `json:"machine_id"`
			Data      []machineDataEntry `json:"data"`
		}{args[0], entries})
	},
}

func init() {
	machineDataCmd.Flags().StringVar(&machineDataCommandName, "command", "", "Show only these commands (comma-separated)")
	machineCmd.AddCommand(machineDataCmd)
}

// machineDataEntries returns the @data of a machine's catalog commands, optionally only
// for the comma-separated names in namesSpec.
func machineDataEntries(machineID string, catalog []pudanats.MachineCommand, namesSpec string) ([]machineDataEntry, error) {
	byName := make(map[string]pudanats.MachineCommand, len(catalog))
	for _, c := range catalog {
		byName[c.Name] = c
	}
	selected := catalog
	if strings.TrimSpace(namesSpec) != "" {
		selected = nil
		for _, name := range parseCommandNames(namesSpec) {
			c, ok := byName[name]
			if !ok {
				return nil, fmt.Errorf("command %q is not advertised", name)
			}
			selected = append(selected, c)
		}
	}
	entries := []machineDataEntry{}
	for _, c := range selected {
		if c.Data == nil {
			continue
		}
		uses := c.Data.Uses
		if uses == nil {
			uses = []string{}
		}
		stream := c.Data.Stream
		if stream != nil {
			subject := pudanats.TlmStreamSubject(machineID, *stream)
			stream = &subject
		}
		entries = append(entries, machineDataEntry{c.Name, c.Data.Summary, c.Data.Format, uses, stream})
	}
	return entries, nil
}

func formatMachineData(entries []machineDataEntry) string {
	if len(entries) == 0 {
		return "No data declared.\n"
	}
	var b strings.Builder
	for i, e := range entries {
		if i > 0 {
			b.WriteString("\n")
		}
		fmt.Fprintf(&b, "%s\n    %s\n", e.Command, e.Summary)
		if e.Format != nil {
			fmt.Fprintf(&b, "    format: %s\n", *e.Format)
		}
		if len(e.Uses) > 0 {
			fmt.Fprintf(&b, "    uses: %s\n", strings.Join(e.Uses, "; "))
		}
		if e.Stream != nil {
			fmt.Fprintf(&b, "    stream: %s\n", *e.Stream)
		}
	}
	return b.String()
}
