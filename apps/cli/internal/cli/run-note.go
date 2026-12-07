package cli

import (
	"encoding/json"
	"fmt"
	"strings"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/google/uuid"
	"github.com/spf13/cobra"
)

var runNoteCmd = &cobra.Command{
	Use:   "note --run <run_id> --text <text>",
	Short: "Append a note to a run and publish it",
	Long: `Append a UTC-stamped note to a run in the project database, then publish it
as puda.run.note (Edge Protocol §12.2) so a logger stores it with the run.

The run can be a protocol run or a manual run such as "manual" (which
"puda machine home" also uses); it must exist in the project database of the current directory.
Existing notes are preserved: the note is appended as "[<noted_at>] <text>",
separated by a blank line. Markdown links to reports, plots, logs and data are
stored verbatim, without reading or uploading the linked files.

Prints one JSON object:
  run_id, note_id (UUIDv7), noted_at, notes (all notes of the run, read back)
  published      true when the broker accepted puda.run.note
  publish_error  why it was not published (NATS unreachable, RUN_EVENTS
                 stream missing)
  queued         true when the unpublished note was stored in the project
                 outbox; a later puda command that publishes events sends it
A failed publish keeps the local note and still exits 0. RUN_EVENTS uses interest retention, so with no logger consuming it the
broker acks but keeps nothing.

Errors (non-zero exit, nothing written):
  --text cannot be blank     give the note text
  ... need a NATS profile    no NATS profile is active: add one with
                             "puda profile add <name> --servers nats://<host>:4222"
                             (or "puda profile switch <name>"), then retry
  run "<id>" does not exist  check the run ID ("Run ID:" in the protocol run
                             output, or puda db exec "SELECT run_id FROM run")
                             and run the command in that run's project

Example:
  puda run note --run 7d0c9a7e-3c2b-4b8e-9a51-2f7e6d1c0b44 --text "Result: peak 1.2 mA. [plot](plots/cv.svg)"
  puda run note --run manual --text "Recalibrated the balance before the session"`,
	Args: cobra.NoArgs,
	RunE: runRunNote,
}

func init() {
	runNoteCmd.Flags().String("run", "", "Run ID of an existing run (required)")
	runNoteCmd.Flags().String("text", "", "Note text to append (required, nonblank)")
	runNoteCmd.MarkFlagRequired("run")
	runNoteCmd.MarkFlagRequired("text")
}

type runNoteResult struct {
	RunID   string `json:"run_id"`
	NoteID  string `json:"note_id"`
	NotedAt string `json:"noted_at"`
	Notes   string `json:"notes"`
	runEventResult
}

func runRunNote(cmd *cobra.Command, args []string) error {
	runID, _ := cmd.Flags().GetString("run")
	text, _ := cmd.Flags().GetString("text")
	if strings.TrimSpace(text) == "" {
		return fmt.Errorf("--text cannot be blank")
	}
	if err := requireNATSProfile(); err != nil {
		return err
	}
	store, err := db.Connect()
	if err != nil {
		return err
	}
	defer store.Disconnect()
	notedAt := pudanats.GetCurrentTimestamp()
	notes, err := store.AppendRunNote(runID, text, notedAt)
	if err != nil {
		return err
	}
	result := runNoteResult{RunID: runID, NoteID: uuid.Must(uuid.NewV7()).String(), NotedAt: notedAt, Notes: notes}
	var username, userID string
	if cfg, err := puda.LoadGlobalConfig(); err == nil {
		username, userID = cfg.User.Username, cfg.User.UserID
	}
	result.publish(nil, store, pudanats.RunNote{
		NoteID: result.NoteID, RunID: runID, NotedAt: notedAt, Username: username, UserID: userID, Text: text,
	})
	return json.NewEncoder(cmd.OutOrStdout()).Encode(result)
}
