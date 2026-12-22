package nats

import (
	"database/sql"
	"errors"
	"fmt"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/nats-io/nats.go"
)

// Run event subjects on the RUN_EVENTS stream (Edge Protocol §12.2).
const (
	RunStartSubject = "puda.run.start"
	RunNoteSubject  = "puda.run.note"
	RunEndSubject   = "puda.run.end"
	RunEventsStream = "RUN_EVENTS"
)

// RunStart is the puda.run.start payload. Protocol is nil for a manual run;
// Steps is nil for the whole protocol.
type RunStart struct {
	RunID     string           `json:"run_id"`
	StartedAt string           `json:"started_at"`
	Username  string           `json:"username"`
	UserID    string           `json:"user_id"`
	Steps     *string          `json:"steps"`
	Project   RunProject       `json:"project"`
	Protocol  *RunProtocolInfo `json:"protocol"`
}

// RunProject identifies the project database the run is recorded in.
type RunProject struct {
	ProjectID   string  `json:"project_id"`
	Name        string  `json:"name"`
	Description *string `json:"description"`
}

// RunProtocolInfo is the protocol of a run. CommandsJSON is the full command
// list as JSON text and SHA256 the hash of its UTF-8 bytes (puda.CommandsJSON).
type RunProtocolInfo struct {
	ProtocolID   string  `json:"protocol_id"`
	Description  *string `json:"description"`
	SHA256       string  `json:"sha256"`
	CommandsJSON string  `json:"commands_json"`
}

// RunNote is the puda.run.note payload; Text has no timestamp prefix.
type RunNote struct {
	NoteID   string `json:"note_id"`
	RunID    string `json:"run_id"`
	NotedAt  string `json:"noted_at"`
	Username string `json:"username"`
	UserID   string `json:"user_id"`
	Text     string `json:"text"`
}

// RunEnd is the puda.run.end payload.
type RunEnd struct {
	RunID    string  `json:"run_id"`
	EndedAt  string  `json:"ended_at"`
	Username string  `json:"username"`
	UserID   string  `json:"user_id"`
	Status   string  `json:"status"`
	Error    *string `json:"error"`
	LastStep *int    `json:"last_step"`
}

// PublishRunStart publishes a start with Nats-Msg-Id run_id.
func PublishRunStart(js nats.JetStreamContext, event RunStart) error {
	return publishSealedEvent(js, RunStartSubject, event.RunID, event)
}

// PublishRunNote publishes a note with Nats-Msg-Id note_id.
func PublishRunNote(js nats.JetStreamContext, event RunNote) error {
	return publishSealedEvent(js, RunNoteSubject, event.NoteID, event)
}

// PublishRunEnd publishes an end with Nats-Msg-Id <run_id>:end:<ended_at>, so
// repeated ends of a reused manual run ID are not dropped as duplicates.
func PublishRunEnd(js nats.JetStreamContext, event RunEnd) error {
	return publishSealedEvent(js, RunEndSubject, RunEndMsgID(event), event)
}

// QueueRunEvent stores a run.note or run.end whose publish failed with err in
// store's outbox (QueueEvent) and reports whether it did. run.start is never
// queued.
func QueueRunEvent(store *db.Store, event any, err error) bool {
	switch event := event.(type) {
	case RunNote:
		return QueueEvent(store, RunNoteSubject, event.NoteID, event, err)
	case RunEnd:
		return QueueEvent(store, RunEndSubject, RunEndMsgID(event), event, err)
	}
	return false
}

// RunEndMsgID is the Nats-Msg-Id of a run end.
func RunEndMsgID(event RunEnd) string {
	return event.RunID + ":end:" + event.EndedAt
}

// OpenRunProject opens the project database of the current directory for a
// command that starts a run (protocol run, machine start, machine run without --run-id) and
// returns it with the project for run.start. A run requires a PUDA project:
// SQLite mirrors every run event the CLI sends, so a run must have a local
// project database and a real project in run.start. Outside a project, or
// when the project database has no project row, it fails; callers check it
// before connecting, publishing or sending anything.
func OpenRunProject() (*db.Store, RunProject, error) {
	if path, err := puda.ProjectConfigPath(); err == nil && path == "" {
		return nil, RunProject{}, fmt.Errorf("run this inside a PUDA project: no puda.config in the current directory (create one with puda init)")
	}
	cfg, err := puda.LoadProjectConfig()
	if err != nil {
		return nil, RunProject{}, fmt.Errorf("run this inside a PUDA project: %w", err)
	}
	store, err := db.Connect()
	if err != nil {
		return nil, RunProject{}, fmt.Errorf("run this inside a PUDA project: %w", err)
	}
	var project RunProject
	var description sql.NullString
	err = store.QueryRow(`SELECT project_id, name, description FROM project
		WHERE project_id = ? OR ? = '' ORDER BY created_at LIMIT 1`, cfg.ProjectID, cfg.ProjectID).Scan(&project.ProjectID, &project.Name, &description)
	if err == nil && (project.ProjectID == "" || project.Name == "") {
		err = fmt.Errorf("its project_id or name is empty")
	}
	if err != nil {
		store.Disconnect()
		if errors.Is(err, sql.ErrNoRows) {
			return nil, RunProject{}, fmt.Errorf("the project database %s has no project row for project_id %q (create the project with puda init)", cfg.Database.Path, cfg.ProjectID)
		}
		return nil, RunProject{}, fmt.Errorf("failed to read the project from the project database %s: %w", cfg.Database.Path, err)
	}
	if description.Valid && description.String != "" {
		project.Description = &description.String
	}
	return store, project, nil
}

// ProtocolRunStart builds the run.start of a protocol run.
func ProtocolRunStart(runID string, protocolFile *puda.ProtocolFile, commandsJSON, sha256 string, steps *string, project RunProject, username, userID string) RunStart {
	return RunStart{
		RunID:     runID,
		StartedAt: GetCurrentTimestamp(),
		Username:  username,
		UserID:    userID,
		Steps:     steps,
		Project:   project,
		Protocol: &RunProtocolInfo{
			ProtocolID:   protocolFile.ProtocolID,
			Description:  optionalText(protocolFile.Description),
			SHA256:       sha256,
			CommandsJSON: commandsJSON,
		},
	}
}
