package nats

import (
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

// GetCurrentTimestamp returns the current UTC time as ISO 8601 with nanoseconds
// (YYYY-MM-DDTHH:MM:SS.nnnnnnnnnZ). Whole seconds made two commands sent in
// the same second identical in time, so loggers keyed on (tags, timestamp)
// overwrote one with the other (Edge Protocol §4.3).
func GetCurrentTimestamp() string {
	return time.Now().UTC().Format("2006-01-02T15:04:05.000000000Z")
}

// BuildCommandPayload builds a NATS message payload from a command request
func BuildCommandPayload(request puda.CommandRequest, machineID, runID, userID, username string) puda.NATSMessage {
	// Safety is protocol orchestration metadata. Edge command payloads retain
	// their existing wire schema and receive only executable command fields.
	request.Safety = nil
	runIDPtr := &runID
	return puda.NATSMessage{
		Header: puda.MessageHeader{
			ProtocolVersion: ProtocolVersion,
			MessageType:     puda.MessageTypeCommand,
			UserID:          userID,
			Username:        username,
			MachineID:       machineID,
			RunID:           runIDPtr,
			Timestamp:       GetCurrentTimestamp(),
		},
		Command: &request,
	}
}

// GetResponseMessage extracts a human-readable message from a response
func GetResponseMessage(response *puda.NATSMessage) string {
	if response.Response == nil {
		return "unknown error"
	}
	if response.Response.Message != nil {
		return *response.Response.Message
	}
	if response.Response.Code != nil {
		return *response.Response.Code
	}
	return "unknown error"
}
