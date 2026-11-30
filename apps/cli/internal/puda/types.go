package puda

import "encoding/json"

// CommandRequest represents a command request
type CommandRequest struct {
	Name       string                 `json:"name"`
	Params     map[string]interface{} `json:"params"`
	Kwargs     map[string]interface{} `json:"kwargs,omitempty"`
	StepNumber int                    `json:"step_number"`
	MachineID  string                 `json:"machine_id"`
	Safety     *CommandSafety         `json:"safety,omitempty"`
}

// CommandSafety is protocol-level safety context copied from the live command
// catalog. It is used by the CLI confirmation gate and is not sent to the edge.
type CommandSafety struct {
	Summary       string   `json:"summary"`
	Hazards       []string `json:"hazards"`
	Requires      string   `json:"requires"`
	ForbiddenWhen string   `json:"forbidden_when"`
	Confirm       bool     `json:"confirm"`
}

// ImmediateCommand is the command name for immediate commands (matches puda.models.ImmediateCommand).
const (
	ImmediateCommandStart    = "start"
	ImmediateCommandComplete = "complete"
	ImmediateCommandPause    = "pause"
	ImmediateCommandResume   = "resume"
	ImmediateCommandReset    = "reset"
	ImmediateCommandEstop    = "estop"
)

// WaitCommandName is a protocol command handled by the CLI. It is not sent to a machine.
const WaitCommandName = "wait"

// WaitParamSeconds is the wait duration parameter. Seconds keep protocol
// delays readable; fractional values cover sub-second waits.
const WaitParamSeconds = "seconds"

// CommandResponseStatus represents the status of a command response
type CommandResponseStatus string

const (
	StatusSuccess CommandResponseStatus = "success"
	StatusError   CommandResponseStatus = "error"
)

// CommandResponse represents a command response
type CommandResponse struct {
	Status      CommandResponseStatus  `json:"status"`
	CompletedAt string                 `json:"completed_at"`
	Code        *string                `json:"code,omitempty"`
	Message     *string                `json:"message,omitempty"`
	Data        map[string]interface{} `json:"data,omitempty"`
}

// MessageType represents the type of NATS message
type MessageType string

const (
	MessageTypeCommand  MessageType = "command"
	MessageTypeResponse MessageType = "response"
)

// MessageHeader represents the header of a NATS message
type MessageHeader struct {
	ProtocolVersion string      `json:"protocol_version"`
	MessageType     MessageType `json:"message_type"`
	UserID          string      `json:"user_id"`
	Username        string      `json:"username"`
	MachineID       string      `json:"machine_id"`
	RunID           *string     `json:"run_id,omitempty"`
	Timestamp       string      `json:"timestamp"`
	// CommandID is set by the client on queued commands and echoed by the
	// edge (§8.1), so a reply is matched to exactly the command that caused it.
	CommandID string `json:"command_id,omitempty"`
}

// NATSMessage represents a complete NATS message
type NATSMessage struct {
	Header   MessageHeader    `json:"header"`
	Command  *CommandRequest  `json:"command,omitempty"`
	Response *CommandResponse `json:"response,omitempty"`
}

// MachineHeartbeat represents a machine's heartbeat information
type MachineHeartbeat struct {
	MachineID string `json:"machine_id"`
	Timestamp string `json:"timestamp"`
}

// ProtocolFile represents the structure of a protocol JSON file
type ProtocolFile struct {
	ProjectID   string           `json:"project_id"`
	ProtocolID  string           `json:"protocol_id"`
	UserID      string           `json:"user_id,omitempty"`
	Username    string           `json:"username,omitempty"`
	Description string           `json:"description"`
	Timestamp   string           `json:"timestamp"`
	Commands    []CommandRequest `json:"commands"`
}

type ConfigUser struct {
	Username string `json:"username"`
	UserID   string `json:"user_id"`
	// Default marks an identity generated from the OS username rather than
	// chosen with puda login.
	Default bool `json:"default,omitempty"`
}

// UnmarshalJSON keeps config loading compatible with the legacy "userid" key.
func (u *ConfigUser) UnmarshalJSON(data []byte) error {
	type configUserAlias struct {
		Username     string `json:"username"`
		UserID       string `json:"user_id"`
		LegacyUserID string `json:"userid"`
		Default      bool   `json:"default"`
	}

	var alias configUserAlias
	if err := json.Unmarshal(data, &alias); err != nil {
		return err
	}

	u.Username = alias.Username
	u.UserID = alias.UserID
	u.Default = alias.Default
	if u.UserID == "" {
		u.UserID = alias.LegacyUserID
	}

	return nil
}

type ConfigDatabase struct {
	Path string `json:"path"`
}

// Profile is one named NATS connection. A plaintext broker and an encrypted
// broker are different profiles.
type Profile struct {
	NATSServers    string `json:"nats_servers"`
	GatewayServers string `json:"gateway_servers,omitempty"`
	E2E            bool   `json:"e2e"`
	CA             string `json:"ca,omitempty"`
	KeyFile        string `json:"key_file,omitempty"`
}

// GlobalConfig represents the structure of the global PUDA CLI configuration file.
// This is stored in the user's config directory. User identity is shared.
// NATS connection settings live on the active profile.
type GlobalConfig struct {
	User          ConfigUser         `json:"user"`
	ActiveProfile string             `json:"active_profile,omitempty"`
	Profiles      map[string]Profile `json:"profiles,omitempty"`
}

// ProjectConfig represents the structure of the project-level PUDA CLI config.json file.
// This is stored in each project directory and contains project-specific settings.
type ProjectConfig struct {
	User        ConfigUser     `json:"user"`
	Database    ConfigDatabase `json:"database"`
	ProjectID   string         `json:"project_id"`
	ProjectRoot string         `json:"project_root"`
}
