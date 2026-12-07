package nats

import (
	"database/sql"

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

// ProjectForRun returns the project of the current directory for run.start:
// its ID from puda.config and its name and description from the project
// database. Missing values are empty (description nil).
func ProjectForRun(store *db.Store) RunProject {
	var project RunProject
	if cfg, err := puda.LoadProjectConfig(); err == nil {
		project.ProjectID = cfg.ProjectID
	}
	if store == nil {
		return project
	}
	var id, name, description sql.NullString
	err := store.QueryRow(`SELECT project_id, name, description FROM project
		WHERE project_id = ? OR ? = '' ORDER BY created_at LIMIT 1`, project.ProjectID, project.ProjectID).Scan(&id, &name, &description)
	if err != nil { // no project row (sql.ErrNoRows) or an unreadable database
		return project
	}
	project.ProjectID = id.String
	project.Name = name.String
	if description.Valid && description.String != "" {
		project.Description = &description.String
	}
	return project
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
