package db

import (
	"database/sql"
	"encoding/json"
	"fmt"
	"reflect"
	"time"
)

// Entity is one registry version; its JSON is the puda.entity.add payload
// (Edge Protocol §12.1).
type Entity struct {
	EntityID   string          `json:"entity_id"`
	Version    int             `json:"version"`
	Kind       string          `json:"kind"`
	Label      *string         `json:"label"`
	Attributes json.RawMessage `json:"attributes"`
	Username   *string         `json:"username"`
	CreatedAt  string          `json:"created_at"`
}

// EntityLink is one append-only link row; its JSON is the puda.entity.link
// payload (Edge Protocol §12.1).
type EntityLink struct {
	LinkID    string  `json:"link_id"`
	LinkedAt  string  `json:"linked_at"`
	EntityID  string  `json:"entity_id"`
	Role      string  `json:"role"`
	RunID     string  `json:"run_id"`
	MachineID *string `json:"machine_id"`
	CommandID *string `json:"command_id"`
	Source    string  `json:"source"`
	Username  *string `json:"username"`
	Retracts  *string `json:"retracts"`
}

// Outcome statuses and error codes of entity writes.
const (
	EntityCreated       = "created"
	EntityUpdated       = "updated"
	EntityUnchanged     = "unchanged"
	EntityConflict      = "CONFLICT"
	EntityRunNotFound   = "RUN_NOT_FOUND"
	EntityNotFound      = "NOT_FOUND"
	EntityInvalidTarget = "INVALID_TARGET"
)

// EntityOutcome is the result for one item: a Status, or a Code and Message
// when the item failed. Entity or Link holds the written or existing row.
type EntityOutcome struct {
	Entity  Entity
	Link    EntityLink
	Status  string
	Code    string
	Message string
}

const entityLinkColumns = `link_id, linked_at, entity_id, role, run_id, machine_id, command_id, source, username, retracts`

// activeEntityLink filters entity_link rows aliased l to active links: not a
// retraction and not retracted.
const activeEntityLink = `l.retracts IS NULL AND NOT EXISTS (SELECT 1 FROM entity_link r WHERE r.retracts = l.link_id)`

// entityTx runs plan in one transaction and commits only when commit is set
// and no item failed. Items are planned in order, so later items see earlier ones.
func (s *Store) entityTx(commit bool, plan func(*sql.Tx) ([]EntityOutcome, error)) ([]EntityOutcome, bool, error) {
	tx, err := s.db.Begin()
	if err != nil {
		return nil, false, err
	}
	defer tx.Rollback()
	outcomes, err := plan(tx)
	if err != nil {
		return nil, false, err
	}
	for _, outcome := range outcomes {
		if outcome.Code != "" {
			commit = false
		}
	}
	if !commit {
		return outcomes, false, nil
	}
	if err := tx.Commit(); err != nil {
		return nil, false, err
	}
	return outcomes, true, nil
}

// AddEntities writes registry versions. An item equal to the current version
// is unchanged; a different one is a conflict unless update is set, which
// writes the next version. The item's Version is assigned here.
func (s *Store) AddEntities(items []Entity, update, commit bool) ([]EntityOutcome, bool, error) {
	return s.entityTx(commit, func(tx *sql.Tx) ([]EntityOutcome, error) {
		outcomes := make([]EntityOutcome, len(items))
		for i, item := range items {
			current, err := scanEntity(tx.QueryRow(`SELECT entity_id, version, kind, label, attributes, username, created_at
				FROM entity WHERE entity_id = ? ORDER BY version DESC LIMIT 1`, item.EntityID))
			switch {
			case err == sql.ErrNoRows:
				item.Version = 1
				outcomes[i].Status = EntityCreated
			case err != nil:
				return nil, fmt.Errorf("failed to read entity: %w", err)
			case sameEntity(current, item):
				outcomes[i] = EntityOutcome{Entity: current, Status: EntityUnchanged}
				continue
			case !update:
				outcomes[i] = EntityOutcome{Entity: current, Code: EntityConflict,
					Message: fmt.Sprintf("entity %s differs from its current version %d; use --update to write version %d", item.EntityID, current.Version, current.Version+1)}
				continue
			default:
				item.Version = current.Version + 1
				outcomes[i].Status = EntityUpdated
			}
			if _, err := tx.Exec(`INSERT INTO entity (entity_id, version, kind, label, attributes, username, created_at)
				VALUES (?, ?, ?, ?, ?, ?, ?)`, item.EntityID, item.Version, item.Kind, item.Label, string(item.Attributes), item.Username, item.CreatedAt); err != nil {
				return nil, fmt.Errorf("failed to insert entity: %w", err)
			}
			outcomes[i].Entity = item
		}
		return outcomes, nil
	})
}

// LinkEntities writes links. The run must exist; an identical active link is
// unchanged and reports the existing link_id.
func (s *Store) LinkEntities(links []EntityLink, commit bool) ([]EntityOutcome, bool, error) {
	return s.entityTx(commit, func(tx *sql.Tx) ([]EntityOutcome, error) {
		outcomes := make([]EntityOutcome, len(links))
		runs := map[string]bool{}
		for i, link := range links {
			exists, checked := runs[link.RunID]
			if !checked {
				var count int
				if err := tx.QueryRow("SELECT COUNT(*) FROM run WHERE run_id = ?", link.RunID).Scan(&count); err != nil {
					return nil, fmt.Errorf("failed to read run: %w", err)
				}
				exists = count > 0
				runs[link.RunID] = exists
			}
			if !exists {
				outcomes[i] = EntityOutcome{Link: link, Code: EntityRunNotFound, Message: fmt.Sprintf("run %q does not exist in the project database", link.RunID)}
				continue
			}
			existing, err := scanEntityLink(tx.QueryRow(`SELECT `+entityLinkColumns+` FROM entity_link l
				WHERE entity_id = ? AND role = ? AND run_id = ? AND machine_id IS ? AND command_id IS ? AND `+activeEntityLink+`
				ORDER BY linked_at LIMIT 1`, link.EntityID, link.Role, link.RunID, link.MachineID, link.CommandID))
			if err == nil {
				outcomes[i] = EntityOutcome{Link: existing, Status: EntityUnchanged}
				continue
			}
			if err != sql.ErrNoRows {
				return nil, fmt.Errorf("failed to read links: %w", err)
			}
			if err := insertEntityLink(tx, link); err != nil {
				return nil, err
			}
			outcomes[i] = EntityOutcome{Link: link, Status: EntityCreated}
		}
		return outcomes, nil
	})
}

// UnlinkEntity retracts the link targetID. retraction supplies link_id,
// linked_at, source and username; the rest is copied from the target.
func (s *Store) UnlinkEntity(targetID string, retraction EntityLink) (EntityOutcome, error) {
	outcomes, _, err := s.entityTx(true, func(tx *sql.Tx) ([]EntityOutcome, error) {
		target, err := scanEntityLink(tx.QueryRow(`SELECT `+entityLinkColumns+` FROM entity_link WHERE link_id = ?`, targetID))
		if err == sql.ErrNoRows {
			return []EntityOutcome{{Code: EntityNotFound, Message: fmt.Sprintf("link %q does not exist", targetID)}}, nil
		}
		if err != nil {
			return nil, fmt.Errorf("failed to read link: %w", err)
		}
		if target.Retracts != nil {
			return []EntityOutcome{{Link: target, Code: EntityInvalidTarget,
				Message: fmt.Sprintf("link %s is itself a retraction; link the entity again instead", targetID)}}, nil
		}
		existing, err := scanEntityLink(tx.QueryRow(`SELECT `+entityLinkColumns+` FROM entity_link WHERE retracts = ? ORDER BY linked_at LIMIT 1`, targetID))
		if err == nil {
			return []EntityOutcome{{Link: existing, Status: EntityUnchanged}}, nil
		}
		if err != sql.ErrNoRows {
			return nil, fmt.Errorf("failed to read retractions: %w", err)
		}
		retraction.EntityID = target.EntityID
		retraction.Role = target.Role
		retraction.RunID = target.RunID
		retraction.MachineID = target.MachineID
		retraction.CommandID = target.CommandID
		retraction.Retracts = &target.LinkID
		if err := insertEntityLink(tx, retraction); err != nil {
			return nil, err
		}
		return []EntityOutcome{{Link: retraction, Status: EntityCreated}}, nil
	})
	if err != nil {
		return EntityOutcome{}, err
	}
	return outcomes[0], nil
}

// EntityRun is a run an entity has an active link in.
type EntityRun struct {
	RunID      string  `json:"run_id"`
	ProtocolID *string `json:"protocol_id"`
	CreatedAt  *string `json:"created_at"`
}

// EntityHop is an entity one run away from the shown one.
type EntityHop struct {
	EntityID string `json:"entity_id"`
	ViaRun   string `json:"via_run"`
}

// EntityView is the current registry version (nil if none), the active
// links, their runs, and the entities one run upstream and downstream.
type EntityView struct {
	Entity      *Entity
	Links       []EntityLink
	Runs        []EntityRun
	DerivedFrom []EntityHop
	UsedIn      []EntityHop
}

// ShowEntity reads an entity and its one-hop lineage. derived_from is the
// active input and subject links of runs where the entity is an output;
// used_in is the active outputs of runs where it is an input or subject.
func (s *Store) ShowEntity(entityID string) (EntityView, error) {
	view := EntityView{Links: []EntityLink{}, Runs: []EntityRun{}}
	current, err := scanEntity(s.db.QueryRow(`SELECT entity_id, version, kind, label, attributes, username, created_at
		FROM entity WHERE entity_id = ? ORDER BY version DESC LIMIT 1`, entityID))
	if err == nil {
		view.Entity = &current
	} else if err != sql.ErrNoRows {
		return view, fmt.Errorf("failed to read entity: %w", err)
	}

	rows, err := s.db.Query(`SELECT `+entityLinkColumns+` FROM entity_link l WHERE entity_id = ? AND `+activeEntityLink+` ORDER BY linked_at, link_id`, entityID)
	if err != nil {
		return view, fmt.Errorf("failed to read links: %w", err)
	}
	seen := map[string]bool{}
	var runIDs []string
	for rows.Next() {
		link, err := scanEntityLink(rows)
		if err != nil {
			rows.Close()
			return view, err
		}
		view.Links = append(view.Links, link)
		if !seen[link.RunID] {
			seen[link.RunID] = true
			runIDs = append(runIDs, link.RunID)
		}
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return view, err
	}

	for _, runID := range runIDs {
		run := EntityRun{RunID: runID}
		var createdAt any
		err := s.db.QueryRow("SELECT protocol_id, created_at FROM run WHERE run_id = ?", runID).Scan(&run.ProtocolID, &createdAt)
		if err != nil && err != sql.ErrNoRows {
			return view, fmt.Errorf("failed to read run: %w", err)
		}
		switch v := createdAt.(type) {
		case time.Time:
			text := v.UTC().Format(time.RFC3339Nano)
			run.CreatedAt = &text
		case string:
			run.CreatedAt = &v
		}
		view.Runs = append(view.Runs, run)
	}

	if view.DerivedFrom, err = s.entityHops(entityID, "'output'", "'input', 'subject'"); err != nil {
		return view, err
	}
	if view.UsedIn, err = s.entityHops(entityID, "'input', 'subject'", "'output'"); err != nil {
		return view, err
	}
	return view, nil
}

// entityHops lists other entities with an active link of otherRoles in runs
// where entityID has an active link of ownRoles. The role lists are constants.
func (s *Store) entityHops(entityID, ownRoles, otherRoles string) ([]EntityHop, error) {
	rows, err := s.db.Query(`WITH active AS (SELECT * FROM entity_link l WHERE `+activeEntityLink+`)
		SELECT DISTINCT o.entity_id, o.run_id FROM active me JOIN active o ON o.run_id = me.run_id
		WHERE me.entity_id = ? AND me.role IN (`+ownRoles+`) AND o.role IN (`+otherRoles+`) AND o.entity_id <> me.entity_id
		ORDER BY o.run_id, o.entity_id`, entityID)
	if err != nil {
		return nil, fmt.Errorf("failed to read lineage: %w", err)
	}
	defer rows.Close()
	hops := []EntityHop{}
	for rows.Next() {
		var hop EntityHop
		if err := rows.Scan(&hop.EntityID, &hop.ViaRun); err != nil {
			return nil, err
		}
		hops = append(hops, hop)
	}
	return hops, rows.Err()
}

type rowScanner interface {
	Scan(dest ...any) error
}

func scanEntity(row rowScanner) (Entity, error) {
	var entity Entity
	var attributes string
	err := row.Scan(&entity.EntityID, &entity.Version, &entity.Kind, &entity.Label, &attributes, &entity.Username, &entity.CreatedAt)
	entity.Attributes = json.RawMessage(attributes)
	return entity, err
}

func scanEntityLink(row rowScanner) (EntityLink, error) {
	var link EntityLink
	err := row.Scan(&link.LinkID, &link.LinkedAt, &link.EntityID, &link.Role, &link.RunID,
		&link.MachineID, &link.CommandID, &link.Source, &link.Username, &link.Retracts)
	return link, err
}

func insertEntityLink(tx *sql.Tx, link EntityLink) error {
	_, err := tx.Exec(`INSERT INTO entity_link (`+entityLinkColumns+`) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
		link.LinkID, link.LinkedAt, link.EntityID, link.Role, link.RunID,
		link.MachineID, link.CommandID, link.Source, link.Username, link.Retracts)
	if err != nil {
		return fmt.Errorf("failed to insert entity link: %w", err)
	}
	return nil
}

// sameEntity compares kind, label and attributes, the attributes as JSON values.
func sameEntity(a, b Entity) bool {
	if a.Kind != b.Kind || (a.Label == nil) != (b.Label == nil) || (a.Label != nil && *a.Label != *b.Label) {
		return false
	}
	var left, right any
	if json.Unmarshal(a.Attributes, &left) != nil || json.Unmarshal(b.Attributes, &right) != nil {
		return false
	}
	return reflect.DeepEqual(left, right)
}
