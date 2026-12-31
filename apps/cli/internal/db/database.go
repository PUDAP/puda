package db

import (
	"context"
	"database/sql"
	_ "embed"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
	_ "modernc.org/sqlite"
)

//go:embed init.sql
var initSQL string

// Store wraps a SQLite database connection and provides methods for database operations.
type Store struct {
	db *sql.DB
}

// Connect initializes the database connection using an explicit SQLite path when
// provided, or falls back to the PUDA project configuration.
// Relative paths are resolved from the current working directory.
func Connect(dbPathOverride ...string) (*Store, error) {
	dbPath := ""
	if len(dbPathOverride) > 0 && strings.TrimSpace(dbPathOverride[0]) != "" {
		dbPath = dbPathOverride[0]
	} else {
		cfg, err := puda.LoadProjectConfig()
		if err != nil {
			return nil, err
		}
		dbPath = cfg.Database.Path
	}

	if dbPath == "" {
		return nil, fmt.Errorf("database path is required")
	}

	// Ensure the directory exists (SQLite creates the file but not parent directories)
	if dir := filepath.Dir(dbPath); dir != "." && dir != "" {
		if err := os.MkdirAll(dir, 0755); err != nil {
			return nil, fmt.Errorf("failed to create database directory: %w", err)
		}
	}

	// Open or create the database file
	conn, err := sql.Open("sqlite", dbPath)
	if err != nil {
		return nil, fmt.Errorf("failed to open database: %w", err)
	}

	// Keep connection-local pragmas effective for every operation and allow
	// separate CLI processes to wait for concurrent SQLite writers.
	conn.SetMaxOpenConns(1)
	if _, err := conn.Exec("PRAGMA busy_timeout = 5000"); err != nil {
		conn.Close()
		return nil, fmt.Errorf("failed to set busy timeout: %w", err)
	}

	// Enable foreign keys
	if _, err := conn.Exec("PRAGMA foreign_keys = ON"); err != nil {
		conn.Close()
		return nil, fmt.Errorf("failed to enable foreign keys: %w", err)
	}

	store := &Store{db: conn}

	// Initialize schema if database is new
	if err := store.initSchema(); err != nil {
		conn.Close()
		return nil, fmt.Errorf("failed to initialize schema: %w", err)
	}

	return store, nil
}

// Disconnect closes the database connection.
func (s *Store) Disconnect() error {
	if s.db != nil {
		return s.db.Close()
	}
	return nil
}

// runColumns are the run columns added after the first release, in the
// order init.sql declares them; ensureRunColumns adds any that are missing.
var runColumns = []struct{ name, definition string }{
	{"protocol_sha256", "TEXT REFERENCES protocol(sha256)"},
	{"protocol_description", "TEXT"},
	{"username", "TEXT"},
	{"user_id", "TEXT"},
	{"steps", "TEXT"},
	{"notes", "TEXT"},
	{"status", "TEXT CHECK (status IN ('running', 'completed', 'failed', 'aborted'))"},
	{"ended_at", "TEXT"},
	{"error", "TEXT"},
	{"last_step", "INTEGER"},
}

// initSchema creates tables and repeat-safely upgrades existing databases:
// it rebuilds a protocol table keyed by protocol_id into one keyed by the
// commands' SHA-256 (migrateProtocolTable) and adds missing run columns.
// Everything runs in one IMMEDIATE transaction, so concurrent CLI processes
// opening an old database wait for the first one's upgrade and then see the
// new schema.
func (s *Store) initSchema() error {
	ctx := context.Background()
	conn, err := s.db.Conn(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()
	// Rebuilding tables must not cascade: DROP TABLE run with foreign keys on
	// would delete every command_log row. The pragma is a no-op inside a
	// transaction, so it is switched around it.
	if _, err := conn.ExecContext(ctx, "PRAGMA foreign_keys = OFF"); err != nil {
		return err
	}
	defer conn.ExecContext(ctx, "PRAGMA foreign_keys = ON")
	if _, err := conn.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
		return err
	}
	defer conn.ExecContext(ctx, "ROLLBACK")
	if err := migrateProtocolTable(ctx, conn); err != nil {
		return fmt.Errorf("failed to migrate the protocol table: %w", err)
	}
	if _, err := conn.ExecContext(ctx, initSQL); err != nil {
		return fmt.Errorf("failed to create schema: %w", err)
	}
	if err := ensureRunColumns(ctx, conn); err != nil {
		return err
	}
	_, err = conn.ExecContext(ctx, "COMMIT")
	return err
}

func tableColumns(ctx context.Context, conn *sql.Conn, table string) (map[string]bool, error) {
	rows, err := conn.QueryContext(ctx, "SELECT name FROM pragma_table_info(?)", table)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	columns := map[string]bool{}
	for rows.Next() {
		var name string
		if err := rows.Scan(&name); err != nil {
			return nil, err
		}
		columns[name] = true
	}
	return columns, rows.Err()
}

// ensureRunColumns adds the run columns an older database lacks.
func ensureRunColumns(ctx context.Context, conn *sql.Conn) error {
	columns, err := tableColumns(ctx, conn, "run")
	if err != nil {
		return err
	}
	for _, column := range runColumns {
		if columns[column.name] {
			continue
		}
		// Names and definitions come from the fixed list above, never user input.
		if _, err := conn.ExecContext(ctx, "ALTER TABLE run ADD COLUMN "+column.name+" "+column.definition); err != nil {
			return fmt.Errorf("failed to add run.%s: %w", column.name, err)
		}
	}
	return nil
}

// migrateProtocolTable converts a database whose protocol table is keyed by
// protocol_id (CLI 0.2.0-rc3 and earlier) and does nothing otherwise.
//
// SQLite cannot change a primary key, so protocol and run are rebuilt:
//   - protocol gets one row per distinct commands text, keyed by its SHA-256
//     computed here over the stored bytes, keeping the earliest created_at.
//     Rows without commands have nothing to key and are not copied; their
//     protocol_id, description and user still reach their runs.
//   - run keeps every row and column, and gets protocol_sha256,
//     protocol_description, username and user_id from its old protocol row.
//     The old table kept the first commands stored under a protocol_id, so an
//     old run points at that version, which may not be what it ran. status
//     stays NULL (unknown).
//
// protocol.project_id (never written) is dropped. Other tables keep their
// rows: foreign keys are off while the tables are swapped.
func migrateProtocolTable(ctx context.Context, conn *sql.Conn) error {
	protocolColumns, err := tableColumns(ctx, conn, "protocol")
	if err != nil {
		return err
	}
	if !protocolColumns["protocol_id"] || protocolColumns["sha256"] {
		return nil
	}
	runColumnsBefore, err := tableColumns(ctx, conn, "run")
	if err != nil {
		return err
	}
	if len(runColumnsBefore) > 0 {
		// Old databases may predate steps/notes; add them before copying.
		if err := ensureRunColumns(ctx, conn); err != nil {
			return err
		}
	}

	type oldProtocol struct {
		rowID    int64
		commands string
	}
	rows, err := conn.QueryContext(ctx, "SELECT rowid, commands FROM protocol WHERE commands IS NOT NULL ORDER BY created_at, rowid")
	if err != nil {
		return err
	}
	var protocols []oldProtocol
	for rows.Next() {
		var p oldProtocol
		var commands any
		if err := rows.Scan(&p.rowID, &commands); err != nil {
			rows.Close()
			return err
		}
		switch v := commands.(type) {
		case string:
			p.commands = v
		case []byte:
			p.commands = string(v)
		default:
			p.commands = fmt.Sprint(v)
		}
		protocols = append(protocols, p)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return err
	}

	statements := []string{
		`CREATE TABLE protocol_new (
    sha256 TEXT PRIMARY KEY,
    commands TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)`,
		`CREATE TEMP TABLE protocol_hash (old_rowid INTEGER PRIMARY KEY, sha256 TEXT NOT NULL)`,
	}
	for _, statement := range statements {
		if _, err := conn.ExecContext(ctx, statement); err != nil {
			return err
		}
	}
	for _, p := range protocols {
		sha := puda.CommandsSHA256(p.commands)
		// Copy commands and created_at in SQL so their stored values and
		// types are unchanged; the first (earliest) row of a hash wins.
		if _, err := conn.ExecContext(ctx, `INSERT OR IGNORE INTO protocol_new (sha256, commands, created_at)
			SELECT ?, commands, created_at FROM protocol WHERE rowid = ?`, sha, p.rowID); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, "INSERT INTO temp.protocol_hash (old_rowid, sha256) VALUES (?, ?)", p.rowID, sha); err != nil {
			return err
		}
	}

	if len(runColumnsBefore) > 0 {
		var definitions []string
		for _, column := range runColumns {
			definitions = append(definitions, column.name+" "+column.definition)
		}
		create := "CREATE TABLE run_new (\n    run_id TEXT PRIMARY KEY,\n    protocol_id TEXT,\n    " +
			strings.Join(definitions, ",\n    ") + ",\n    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP\n)"
		if _, err := conn.ExecContext(ctx, create); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, `INSERT INTO run_new (run_id, protocol_id, protocol_sha256, protocol_description,
				username, user_id, steps, notes, status, ended_at, error, created_at)
			SELECT r.run_id, r.protocol_id, h.sha256, p.description, p.username, p.user_id,
				r.steps, r.notes, NULL, NULL, NULL, r.created_at
			FROM run r
			LEFT JOIN protocol p ON p.protocol_id = r.protocol_id
			LEFT JOIN temp.protocol_hash h ON h.old_rowid = p.rowid
			ORDER BY r.rowid`); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, "DROP TABLE run"); err != nil {
			return err
		}
	}
	for _, statement := range []string{
		"DROP TABLE protocol",
		"ALTER TABLE protocol_new RENAME TO protocol",
		"DROP TABLE temp.protocol_hash",
	} {
		if _, err := conn.ExecContext(ctx, statement); err != nil {
			return err
		}
	}
	if len(runColumnsBefore) > 0 {
		if _, err := conn.ExecContext(ctx, "ALTER TABLE run_new RENAME TO run"); err != nil {
			return err
		}
	}
	return nil
}

// marshalJSON safely marshals a value to JSON string, handling nil values.
func marshalJSON(v interface{}) (string, error) {
	if v == nil {
		return "", nil
	}
	bytes, err := json.Marshal(v)
	if err != nil {
		return "", fmt.Errorf("failed to marshal JSON: %w", err)
	}
	return string(bytes), nil
}

// InsertProject inserts a new project into the project table.
func (s *Store) InsertProject(projectID, name, description string) error {
	query := `
		INSERT INTO project (project_id, name, description, created_at)
		VALUES (?, ?, ?, ?)
	`

	_, err := s.db.Exec(query, projectID, name, description, time.Now())
	if err != nil {
		return fmt.Errorf("failed to insert project: %w", err)
	}

	return nil
}

// InsertProtocol stores a command list once: sha256 must be
// puda.CommandsSHA256(commandsJSON). An existing row is left unchanged.
func (s *Store) InsertProtocol(sha256, commandsJSON string) error {
	_, err := s.db.Exec(`INSERT OR IGNORE INTO protocol (sha256, commands, created_at) VALUES (?, ?, ?)`,
		sha256, commandsJSON, time.Now())
	if err != nil {
		return fmt.Errorf("failed to insert protocol: %w", err)
	}
	return nil
}

// Run statuses stored in run.status (NULL for runs recorded before them).
const (
	RunRunning   = "running"
	RunCompleted = "completed"
	RunFailed    = "failed"
	RunAborted   = "aborted"
)

// Run is a new run row. Manual runs leave the protocol fields nil; nil Steps
// means the full protocol.
type Run struct {
	RunID               string
	ProtocolID          *string
	ProtocolSHA256      *string
	ProtocolDescription *string
	Username            string
	UserID              string
	Steps               *string
}

// InsertRun inserts a new run with status running.
func (s *Store) InsertRun(run Run) error {
	_, err := s.db.Exec(`
		INSERT INTO run (run_id, protocol_id, protocol_sha256, protocol_description, username, user_id, steps, status, created_at)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
	`, run.RunID, run.ProtocolID, run.ProtocolSHA256, run.ProtocolDescription, run.Username, run.UserID, run.Steps, RunRunning, time.Now())
	if err != nil {
		return fmt.Errorf("failed to insert run: %w", err)
	}
	return nil
}

// EndRun records how a run ended: status (completed, failed or aborted), the
// end time (UTC ISO 8601 with nanoseconds) and the error, nil when none. A
// reused manual run ID keeps its latest end.
func (s *Store) EndRun(runID, status, endedAt string, errText *string) error {
	result, err := s.db.Exec(`UPDATE run SET status = ?, ended_at = ?, error = ? WHERE run_id = ?`, status, endedAt, errText, runID)
	if err != nil {
		return fmt.Errorf("failed to record the end of run %s: %w", runID, err)
	}
	if count, err := result.RowsAffected(); err == nil && count == 0 {
		return fmt.Errorf("failed to record the end of run %s: run does not exist", runID)
	}
	return nil
}

// AppendRunNote atomically appends "[notedAt] text" to the notes of an
// existing run (protocol or manual). notedAt is the UTC time also published
// as noted_at. The returned notes are read back in the same transaction.
func (s *Store) AppendRunNote(runID, text, notedAt string) (string, error) {
	if strings.TrimSpace(text) == "" {
		return "", fmt.Errorf("note text cannot be blank")
	}
	entry := "[" + notedAt + "] " + text
	tx, err := s.db.Begin()
	if err != nil {
		return "", err
	}
	defer tx.Rollback()
	result, err := tx.Exec(`UPDATE run
		SET notes = CASE WHEN notes IS NULL OR notes = '' THEN ? ELSE notes || char(10) || char(10) || ? END
		WHERE run_id = ?`, entry, entry, runID)
	if err != nil {
		return "", fmt.Errorf("failed to append note: %w", err)
	}
	count, err := result.RowsAffected()
	if err != nil {
		return "", err
	}
	if count != 1 {
		return "", fmt.Errorf("run %q does not exist in this project's database", runID)
	}
	var notes string
	if err := tx.QueryRow("SELECT notes FROM run WHERE run_id = ?", runID).Scan(&notes); err != nil {
		return "", fmt.Errorf("failed to read saved notes: %w", err)
	}
	if err := tx.Commit(); err != nil {
		return "", err
	}
	return notes, nil
}

// EnsureRun creates a standalone machine run (status running, started by
// username/userID) if it does not already exist, and reports whether it
// created it. Existing run metadata and associated records are preserved.
func (s *Store) EnsureRun(runID, username, userID string) (bool, error) {
	result, err := s.db.Exec(`
		INSERT INTO run (run_id, protocol_id, username, user_id, status, created_at)
		VALUES (?, NULL, ?, ?, ?, ?)
		ON CONFLICT(run_id) DO NOTHING
	`, runID, username, userID, RunRunning, time.Now())
	if err != nil {
		return false, fmt.Errorf("failed to ensure run: %w", err)
	}
	count, err := result.RowsAffected()
	if err != nil {
		return false, fmt.Errorf("failed to ensure run: %w", err)
	}
	return count == 1, nil
}

// TakeStepNumber returns the step number for a command about to be sent in the
// run: one more than any taken or logged before. It is never given out twice,
// so a command sent while another still runs gets its own step.
func (s *Store) TakeStepNumber(runID string) (int, error) {
	var step int
	err := s.db.QueryRow(`
		UPDATE run SET last_step = 1 + MAX(COALESCE(last_step, 0),
			COALESCE((SELECT MAX(step_number) FROM command_log WHERE run_id = run.run_id), 0))
		WHERE run_id = ? RETURNING last_step
	`, runID).Scan(&step)
	if err != nil {
		return 0, fmt.Errorf("failed to take a step number: %w", err)
	}
	return step, nil
}

// ReopenRun marks a reused run ID (e.g. manual) running again after a new
// start: status running, ended_at and error cleared.
func (s *Store) ReopenRun(runID string) error {
	_, err := s.db.Exec(`UPDATE run SET status = ?, ended_at = NULL, error = NULL WHERE run_id = ?`, RunRunning, runID)
	return err
}

// LastQueuedStep returns the highest step number of the queued commands
// logged for the run, nil when there are none.
func (s *Store) LastQueuedStep(runID string) (*int, error) {
	var last sql.NullInt64
	if err := s.db.QueryRow(`SELECT MAX(step_number) FROM command_log WHERE run_id = ? AND command_type = 'queue'`, runID).Scan(&last); err != nil {
		return nil, fmt.Errorf("failed to read step numbers: %w", err)
	}
	if !last.Valid {
		return nil, nil
	}
	step := int(last.Int64)
	return &step, nil
}

// InsertCommandLog inserts a new command log entry into the command_log table.
func (s *Store) InsertCommandLog(message *puda.NATSMessage, commandType string) error {
	var runID interface{}
	if message.Header.RunID != nil && *message.Header.RunID != "" {
		runID = *message.Header.RunID
	} else {
		runID = nil
	}
	machineID := message.Header.MachineID

	var stepNumber *int
	var commandName *string
	if message.Command != nil {
		stepNumber = &message.Command.StepNumber
		commandName = &message.Command.Name
	}

	payloadJSON, err := marshalJSON(message)
	if err != nil {
		return fmt.Errorf("failed to marshal message: %w", err)
	}

	query := `
		INSERT OR IGNORE INTO command_log (run_id, step_number, command_name, payload, machine_id, command_type, created_at)
		VALUES (?, ?, ?, ?, ?, ?, ?)
	`

	_, err = s.db.Exec(query, runID, stepNumber, commandName, payloadJSON, machineID, commandType, time.Now())
	if err != nil {
		return fmt.Errorf("failed to insert command_log: %w", err)
	}

	return nil
}

// OutboxEvent is an outbox row: an event to publish (payload unsealed JSON).
type OutboxEvent struct {
	ID      int64
	Subject string
	MsgID   string
	Payload []byte
}

// QueueEvent stores an event whose publish failed with lastError in the
// outbox; an event already queued under msgID is left as it is.
func (s *Store) QueueEvent(subject, msgID string, payload []byte, lastError string) error {
	_, err := s.db.Exec(`INSERT OR IGNORE INTO outbox (subject, msg_id, payload, last_error) VALUES (?, ?, ?, ?)`,
		subject, msgID, string(payload), lastError)
	return err
}

// OutboxEvents returns the queued events, oldest first.
func (s *Store) OutboxEvents() ([]OutboxEvent, error) {
	rows, err := s.db.Query(`SELECT id, subject, msg_id, payload FROM outbox ORDER BY id`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var events []OutboxEvent
	for rows.Next() {
		var event OutboxEvent
		if err := rows.Scan(&event.ID, &event.Subject, &event.MsgID, &event.Payload); err != nil {
			return nil, err
		}
		events = append(events, event)
	}
	return events, rows.Err()
}

// RecordOutboxPublish deletes a queued event once it is published; with err (the
// publish failed) it keeps the event and counts the attempt instead.
func (s *Store) RecordOutboxPublish(id int64, err error) error {
	if err == nil {
		_, err = s.db.Exec(`DELETE FROM outbox WHERE id = ?`, id)
		return err
	}
	_, dbErr := s.db.Exec(`UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?`, err.Error(), id)
	return dbErr
}

// Query executes a SQL query that returns rows (e.g., SELECT).
func (s *Store) Query(query string) (*sql.Rows, error) {
	return s.db.Query(query)
}

// QueryRow runs a parameterized query that returns at most one row.
func (s *Store) QueryRow(query string, args ...any) *sql.Row {
	return s.db.QueryRow(query, args...)
}

// ExecSQL executes a SQL command that doesn't return rows (e.g., INSERT, UPDATE, DELETE).
func (s *Store) ExecSQL(query string) (sql.Result, error) {
	return s.db.Exec(query)
}

// GetInitSQL returns the initialization SQL schema.
func GetInitSQL() string {
	return initSQL
}
