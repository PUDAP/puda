package nats

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"os/signal"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/google/uuid"
	"github.com/nats-io/nats.go"
)

func requireSuccessfulLifecycleResponse(commandName string, response *puda.NATSMessage) error {
	if response == nil || response.Response == nil {
		return fmt.Errorf("%s response is missing response data", commandName)
	}
	if response.Response.Status != puda.StatusSuccess {
		if response.Response.Status == puda.StatusError {
			return fmt.Errorf("%s failed: %s", commandName, GetResponseMessage(response))
		}
		return fmt.Errorf("%s response has unexpected status %q", commandName, response.Response.Status)
	}
	return nil
}

func requireSuccessfulQueueResponse(response *puda.NATSMessage) error {
	return requireSuccessfulLifecycleResponse("queued command", response)
}

func endMachines(machineIDs []string, endFn func(string) error) error {
	var endErrs []error
	for _, machineID := range machineIDs {
		if err := endFn(machineID); err != nil {
			endErrs = append(endErrs, fmt.Errorf("END command failed for machine %s: %w", machineID, err))
		}
	}
	return errors.Join(endErrs...)
}

// endAllMachines sends END commands to all started machines and
// returns every failure as one joined error.
func endAllMachines(nc *nats.Conn, startedMachines []string, runID, userID, username string, timeoutSeconds int, stepNumber int, abort bool, store *db.Store) error {
	if abort {
		log.Printf("Aborting runs on all machines")
	} else {
		log.Printf("Ending runs on all machines")
	}
	return endMachines(startedMachines, func(machineID string) error {
		response, err := SendEndCommand(nc, machineID, runID, userID, username, timeoutSeconds, stepNumber, abort, store)
		if err != nil {
			return err
		}
		return requireSuccessfulLifecycleResponse("END", response)
	})
}

type startedMachineCleanup struct {
	mu       sync.Mutex
	once     sync.Once
	machines map[string]struct{}
	endFn    func([]string) error
	endErr   error
}

func newStartedMachineCleanup(endFn func([]string) error) *startedMachineCleanup {
	return &startedMachineCleanup{machines: make(map[string]struct{}), endFn: endFn}
}

func (cleanup *startedMachineCleanup) markStarted(machineID string) {
	cleanup.mu.Lock()
	cleanup.machines[machineID] = struct{}{}
	cleanup.mu.Unlock()
}

func (cleanup *startedMachineCleanup) end() error {
	cleanup.once.Do(func() {
		cleanup.mu.Lock()
		machineIDs := make([]string, 0, len(cleanup.machines))
		for machineID := range cleanup.machines {
			machineIDs = append(machineIDs, machineID)
		}
		cleanup.mu.Unlock()
		sort.Strings(machineIDs)
		cleanup.endErr = cleanup.endFn(machineIDs)
	})
	return cleanup.endErr
}

func joinProtocolAndCleanupErrors(protocolErr, cleanupErr error) error {
	return errors.Join(protocolErr, cleanupErr)
}

type commandResult struct {
	index    int
	request  puda.CommandRequest
	response *puda.NATSMessage
	err      error
}

// StepRange selects an inclusive range of protocol steps. EndStep 0 means
// through the final protocol step.
type StepRange struct {
	StartStep int
	EndStep   int
}

// StepConfirmationFunc gates a protocol step before its commands are sent.
// Returning an error aborts the run without dispatching that step.
type StepConfirmationFunc func(ctx context.Context, stepNumber int, commands []puda.CommandRequest) error

func requestStepConfirmation(ctx context.Context, stepNumber int, commands []puda.CommandRequest, confirmation StepConfirmationFunc) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if confirmation == nil {
		return nil
	}
	if err := confirmation(ctx, stepNumber, commands); err != nil {
		return err
	}
	return ctx.Err()
}

func sendQueueCommandBatch(ctx context.Context, publishInterlock *sync.Mutex, js nats.JetStreamContext, dispatcher *ResponseDispatcher, requests []puda.CommandRequest, startIndex int, totalCommands int, runID, userID, username string, store *db.Store, progress *RunProgress) error {
	if len(requests) == 1 {
		logProtocolCommandDispatch(startIndex+1, totalCommands, requests[0])
	} else {
		log.Printf("Sending %d commands in parallel for step %d", len(requests), requests[0].StepNumber)
		for idx, request := range requests {
			logProtocolCommandDispatch(startIndex+idx+1, totalCommands, request)
		}
	}

	results := make(chan commandResult, len(requests))
	var wg sync.WaitGroup
	for idx, request := range requests {
		wg.Add(1)
		go func(idx int, request puda.CommandRequest) {
			defer wg.Done()
			if puda.IsWaitCommand(request) {
				results <- commandResult{
					index:   startIndex + idx,
					request: request,
					err:     executeWaitCommand(ctx, request),
				}
				return
			}
			response, err := SendQueueCommandWithContext(ctx, publishInterlock, js, dispatcher, request, runID, userID, username, store)
			results <- commandResult{
				index:    startIndex + idx,
				request:  request,
				response: response,
				err:      err,
			}
		}(idx, request)
	}

	wg.Wait()
	close(results)

	for result := range results {
		progress.responded(result.response)
		commandPosition := result.index + 1
		if result.err != nil {
			return fmt.Errorf("command %d/%d failed or timed out: %w", commandPosition, totalCommands, result.err)
		}

		if puda.IsWaitCommand(result.request) {
			log.Printf("Command %d/%d succeeded: wait (step %d)", commandPosition, totalCommands, result.request.StepNumber)
			continue
		}

		if err := requireSuccessfulQueueResponse(result.response); err != nil {
			return fmt.Errorf("command %d/%d failed: %w", commandPosition, totalCommands, err)
		}

		log.Printf("Command %d/%d succeeded: %s (step %d)", commandPosition, totalCommands, result.request.Name, result.request.StepNumber)

		// Log response details
		responseJSON, err := json.MarshalIndent(result.response, "", "  ")
		if err != nil {
			log.Printf("Response (unable to marshal): %+v", result.response)
		} else {
			log.Printf("Response: %s", string(responseJSON))
		}
	}

	return nil
}

func logProtocolCommandDispatch(position, totalCommands int, request puda.CommandRequest) {
	if puda.IsWaitCommand(request) {
		if request.MachineID != "" {
			log.Printf("Waiting command %d/%d (step %d) for machine %s", position, totalCommands, request.StepNumber, request.MachineID)
			return
		}
		log.Printf("Waiting command %d/%d (step %d)", position, totalCommands, request.StepNumber)
		return
	}
	log.Printf("Sending command %d/%d: %s (step %d) to machine %s", position, totalCommands, request.Name, request.StepNumber, request.MachineID)
}

func executeWaitCommand(ctx context.Context, request puda.CommandRequest) error {
	duration, err := puda.ParseWaitDuration(request.Params)
	if err != nil {
		return fmt.Errorf("wait: %w", err)
	}
	if request.MachineID != "" {
		log.Printf("Waiting %s (step %d) for machine %s", duration, request.StepNumber, request.MachineID)
	} else {
		log.Printf("Waiting %s (step %d)", duration, request.StepNumber)
	}
	if duration == 0 {
		return ctx.Err()
	}
	timer := time.NewTimer(duration)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return fmt.Errorf("wait interrupted: %w", ctx.Err())
	case <-timer.C:
		return nil
	}
}

// RunProgress records what SendQueueCommandsWithProgress did, for the run's
// end status: the highest step whose commands were dispatched, the last
// response (to a command, or to a refused start) and whether SIGINT/SIGTERM
// stopped it.
type RunProgress struct {
	mu          sync.Mutex
	lastStep    *int
	response    *puda.NATSMessage
	interrupted bool
}

func (p *RunProgress) responded(response *puda.NATSMessage) {
	if p == nil || response == nil {
		return
	}
	p.mu.Lock()
	p.response = response
	p.mu.Unlock()
}

// Response is the last response received, nil if there was none.
func (p *RunProgress) Response() *puda.NATSMessage {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.response
}

func (p *RunProgress) stepStarted(stepNumber int) {
	if p == nil {
		return
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.lastStep == nil || stepNumber > *p.lastStep {
		p.lastStep = &stepNumber
	}
}

func (p *RunProgress) interrupt() {
	if p == nil {
		return
	}
	p.mu.Lock()
	p.interrupted = true
	p.mu.Unlock()
}

// LastStep is the highest step number whose commands were dispatched (a wait
// step counts when it started), nil if none was.
func (p *RunProgress) LastStep() *int {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.lastStep == nil {
		return nil
	}
	step := *p.lastStep
	return &step
}

// Interrupted reports whether SIGINT or SIGTERM stopped the run.
func (p *RunProgress) Interrupted() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.interrupted
}

// Outcome maps the run's result to its end status (db.RunCompleted,
// db.RunFailed or db.RunAborted) and error text, nil when there is none.
func (p *RunProgress) Outcome(runErr error) (string, *string) {
	var errText *string
	if runErr != nil {
		text := runErr.Error()
		errText = &text
	}
	switch {
	case p.Interrupted():
		return db.RunAborted, errText
	case runErr != nil:
		return db.RunFailed, errText
	default:
		return db.RunCompleted, nil
	}
}

// SendQueueCommands sends queued protocol commands. Pass nil confirmation to
// dispatch every step without an interactive gate.
func SendQueueCommands(nc *nats.Conn, js nats.JetStreamContext, dispatcher *ResponseDispatcher, requests []puda.CommandRequest, runID, userID, username string, store *db.Store, confirmation StepConfirmationFunc) error {
	return SendQueueCommandsWithProgress(nc, js, dispatcher, requests, runID, userID, username, store, confirmation, nil)
}

// SendQueueCommandsWithProgress is SendQueueCommands that also records its
// progress in progress (nil to skip).
func SendQueueCommandsWithProgress(nc *nats.Conn, js nats.JetStreamContext, dispatcher *ResponseDispatcher, requests []puda.CommandRequest, runID, userID, username string, store *db.Store, confirmation StepConfirmationFunc, progress *RunProgress) (returnErr error) {
	const defaultTimeout = 30 // for immediate commands which should complete pretty much instantly

	if len(requests) == 0 {
		return fmt.Errorf("no commands to send")
	}

	endStepNumber := len(requests) + 1
	if lastStepNumber := requests[len(requests)-1].StepNumber; lastStepNumber > 0 {
		endStepNumber = lastStepNumber + 1
	}

	// Collect unique machine IDs. wait is handled locally and is not a machine.
	machineIDs := make(map[string]bool)
	for _, req := range requests {
		if puda.IsWaitCommand(req) {
			continue
		}
		if req.MachineID == "" {
			return fmt.Errorf("command missing machine_id: %+v", req)
		}
		machineIDs[req.MachineID] = true
	}

	machineIDList := make([]string, 0, len(machineIDs))
	for id := range machineIDs {
		machineIDList = append(machineIDList, id)
	}

	// Set up signal handling for graceful shutdown. Cancellation takes the same
	// interlock as queue publication, so no publish can begin after cancellation.
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var publishInterlock sync.Mutex

	sigChan := make(chan os.Signal, 1)
	signal.Notify(sigChan, os.Interrupt, syscall.SIGTERM)
	defer signal.Stop(sigChan)
	signalDone := make(chan struct{})
	defer close(signalDone)

	cleanup := newStartedMachineCleanup(func(machineIDs []string) error {
		// Interrupted (SIGINT/SIGTERM): stop whatever is still running on the
		// edges; the CLI stopped waiting for it, so nothing would report it.
		return endAllMachines(nc, machineIDs, runID, userID, username, defaultTimeout, endStepNumber, ctx.Err() != nil, store)
	})
	defer func() {
		returnErr = joinProtocolAndCleanupErrors(returnErr, cleanup.end())
	}()

	// Signal handling only requests cancellation. END publication is
	// centralized in the main execution path's once-only deferred cleanup.
	go func() {
		select {
		case <-sigChan:
		case <-signalDone:
			return
		}
		progress.interrupt()
		fmt.Fprintln(os.Stderr, "Gracefully Stopping... press Ctrl+C again to force")
		log.Printf("Interrupt signal received; stopping command publication...")
		publishInterlock.Lock()
		cancel()
		publishInterlock.Unlock()

		select {
		case <-sigChan:
			fmt.Fprintln(os.Stderr, "Force stopping.")
			os.Exit(1)
		case <-signalDone:
		}
	}()

	if len(machineIDList) > 0 {
		log.Printf("Sending START commands to all machines: %v", machineIDList)
	}
	for _, machineID := range machineIDList {
		if ctx.Err() != nil {
			return fmt.Errorf("interrupted before starting machines")
		}

		response, err := SendStartCommandWithContext(ctx, &publishInterlock, nc, machineID, runID, userID, username, defaultTimeout, store, func() {
			cleanup.markStarted(machineID)
		})
		if err != nil {
			return fmt.Errorf("START command failed for machine %s: %w", machineID, err)
		}
		if err := requireSuccessfulLifecycleResponse("START", response); err != nil {
			progress.responded(response)
			return fmt.Errorf("START command failed for machine %s: %w", machineID, err)
		}
	}

	// Send commands step-by-step. Commands with the same step number form a
	// barrier: they are sent in parallel, then all must finish before moving on.
	for idx := 0; idx < len(requests); {
		if ctx.Err() != nil {
			return fmt.Errorf("interrupted during command execution")
		}

		stepNumber := requests[idx].StepNumber
		batchEnd := idx + 1
		for batchEnd < len(requests) && requests[batchEnd].StepNumber == stepNumber {
			batchEnd++
		}

		if err := requestStepConfirmation(ctx, stepNumber, requests[idx:batchEnd], confirmation); err != nil {
			return fmt.Errorf("step %d confirmation failed: %w", stepNumber, err)
		}

		progress.stepStarted(stepNumber)
		if err := sendQueueCommandBatch(ctx, &publishInterlock, js, dispatcher, requests[idx:batchEnd], idx, len(requests), runID, userID, username, store, progress); err != nil {
			return err
		}
		idx = batchEnd
	}

	log.Printf("All %d commands completed successfully", len(requests))
	if len(machineIDList) > 0 {
		log.Printf("Sending END commands to all machines: %v", machineIDList)
	}
	return nil
}

// RunProtocol executes a protocol. confirmation is invoked immediately before
// each selected step is dispatched; nil skips the gate.
// stepsExpr preserves the CLI selector verbatim; nil means a full run.
func RunProtocol(protocolFile *puda.ProtocolFile, stepsExpr *string, confirmation StepConfirmationFunc) (returnErr error) {
	stepRanges, err := parseProtocolSteps(stepsExpr)
	if err != nil {
		return err
	}

	// A run requires a PUDA project (see OpenRunProject).
	store, project, err := OpenRunProject()
	if err != nil {
		return err
	}
	defer store.Disconnect()

	// Load global config for NATS servers and user identity
	globalCfg, err := puda.LoadGlobalConfig()
	if err != nil {
		return fmt.Errorf("failed to load global config: %w", err)
	}

	conn, err := puda.ResolveConnection(globalCfg)
	if err != nil {
		return err
	}
	if err := ApplyConnection(conn); err != nil {
		return err
	}
	finalNatsServers := conn.Servers

	// Fetch user identity from config
	finalUserID := globalCfg.User.UserID
	finalUsername := globalCfg.User.Username

	// The full command list (not only the selected steps), encoded once: the
	// same text is stored, hashed and published as commands_json.
	commandsJSON, protocolSHA256, err := puda.CommandsJSON(protocolFile.Commands)
	if err != nil {
		return err
	}

	// The run, recorded once its run.start is published.
	runID := uuid.New().String()
	run := db.Run{
		RunID:               runID,
		ProtocolID:          &protocolFile.ProtocolID,
		ProtocolSHA256:      &protocolSHA256,
		ProtocolDescription: optionalText(protocolFile.Description),
		Username:            finalUsername,
		UserID:              finalUserID,
		Steps:               stepsExpr,
	}
	progress := &RunProgress{}

	// finish runs once run.start was published: it records how the run ended
	// and publishes run.end. It runs once, from the first deferred call: the
	// one registered after the NATS connection, so before the connection closes.
	var js nats.JetStreamContext
	startPublished, runRecorded, finished := false, false, false
	finish := func(runErr error) {
		if finished || !startPublished {
			return
		}
		finished = true
		status, errText := progress.Outcome(runErr)
		end := RunEnd{RunID: runID, EndedAt: GetCurrentTimestamp(), Username: finalUsername, UserID: finalUserID,
			Status: status, Error: errText, LastStep: progress.LastStep()}
		if runRecorded {
			if err := store.EndRun(runID, end.Status, end.EndedAt, end.Error); err != nil {
				log.Printf("Warning: %v", err)
			}
		}
		if err := PublishRunEnd(js, end); err != nil {
			queued := ""
			if QueueRunEvent(store, end, err) {
				queued = "; queued in the project outbox, a later puda command publishes it"
			}
			log.Printf("Warning: run %s ended %s but %s was not published to %s: %v%s", runID, status, RunEndSubject, RunEventsStream, err, queued)
			return
		}
		log.Printf("Published %s (%s) to %s", RunEndSubject, status, RunEventsStream)
	}
	defer func() { finish(returnErr) }()

	log.Printf("Protocol created by %s (%s) at %s", finalUsername, finalUserID, protocolFile.Timestamp)
	log.Printf("Description: %s", protocolFile.Description)

	log.Printf("Run ID: %s", runID)
	log.Printf("Ran by: %s (%s)", finalUsername, finalUserID)

	// Parse NATS servers
	log.Printf("Connecting to NATS servers: %v", finalNatsServers)

	// Connect to NATS
	nc, err := Connect(finalNatsServers, nats.MaxReconnects(3), nats.ReconnectWait(2*time.Second))
	if err != nil {
		return fmt.Errorf("failed to connect to NATS: %w", err)
	}
	defer nc.Close()

	js, err = nc.JetStream()
	if err != nil {
		return fmt.Errorf("failed to get JetStream context: %w", err)
	}
	defer func() { finish(returnErr) }()

	log.Printf("Connected to NATS servers")
	FlushOutbox(js, store)

	// Create response dispatcher with a single long-lived subscription per user
	dispatcher := NewResponseDispatcher(js, finalUserID)
	if err := dispatcher.Start(); err != nil {
		return fmt.Errorf("failed to start response dispatcher: %w", err)
	}
	defer dispatcher.Close()

	// Extract commands from protocol file
	commands := protocolFile.Commands
	if len(commands) == 0 {
		return fmt.Errorf("protocol contains no commands")
	}

	maxStepNumber := commands[0].StepNumber
	for _, command := range commands[1:] {
		if command.StepNumber > maxStepNumber {
			maxStepNumber = command.StepNumber
		}
	}
	if len(stepRanges) > 0 {
		for _, stepRange := range stepRanges {
			if stepRange.StartStep < 1 || stepRange.StartStep > maxStepNumber {
				return fmt.Errorf("step range start must be between 1 and %d", maxStepNumber)
			}
			endStep := stepRange.EndStep
			if endStep == 0 {
				endStep = maxStepNumber
			}
			if endStep < 1 || endStep > maxStepNumber {
				return fmt.Errorf("step range end must be between 1 and %d", maxStepNumber)
			}
			if endStep < stepRange.StartStep {
				return fmt.Errorf("step range end must be greater than or equal to start")
			}
		}

		log.Printf("Running protocol step selection: %s", formatStepRanges(stepRanges))
		filteredCommands := make([]puda.CommandRequest, 0, len(commands))
		for _, command := range commands {
			if stepSelected(command.StepNumber, stepRanges, maxStepNumber) {
				filteredCommands = append(filteredCommands, command)
			}
		}
		commands = filteredCommands
	}
	log.Printf("Loaded %d commands from protocol, executing %d command(s)\n", len(protocolFile.Commands), len(commands))

	// Publish run.start before recording the run or sending any machine
	// command. Without it observers would see commands of an unknown run, so a
	// failed publish stops here with nothing recorded.
	start := ProtocolRunStart(runID, protocolFile, commandsJSON, protocolSHA256, stepsExpr, project, finalUsername, finalUserID)
	if err := PublishRunStart(js, start); err != nil {
		return fmt.Errorf("no machine command was sent: run.start could not be published to the %s stream (check that it is provisioned, e.g. with infra/nats/jetstream/setup_streams.sh, and that the broker is reachable): %w", RunEventsStream, err)
	}
	startPublished = true
	log.Printf("Published %s to %s", RunStartSubject, RunEventsStream)

	if err := store.InsertProtocol(protocolSHA256, commandsJSON); err != nil {
		log.Printf("Warning: failed to insert protocol into database: %v", err)
		run.ProtocolSHA256 = nil
	}
	if err := store.InsertRun(run); err != nil {
		log.Printf("Warning: failed to insert run into database: %v", err)
	} else {
		runRecorded = true
	}

	// Send protocol commands
	if err := SendQueueCommandsWithProgress(nc, js, dispatcher, commands, runID, finalUserID, finalUsername, store, confirmation, progress); err != nil {
		log.Printf("Protocol commands failed: %v", err)
		return err
	}

	log.Printf("Protocol commands completed successfully!")
	return nil
}

func stepSelected(stepNumber int, stepRanges []StepRange, maxStepNumber int) bool {
	for _, stepRange := range stepRanges {
		endStep := stepRange.EndStep
		if endStep == 0 {
			endStep = maxStepNumber
		}
		if stepNumber >= stepRange.StartStep && stepNumber <= endStep {
			return true
		}
	}
	return false
}

func formatStepRanges(stepRanges []StepRange) string {
	parts := make([]string, 0, len(stepRanges))
	for _, stepRange := range stepRanges {
		if stepRange.EndStep == 0 {
			parts = append(parts, fmt.Sprintf("%d-", stepRange.StartStep))
		} else if stepRange.StartStep == stepRange.EndStep {
			parts = append(parts, fmt.Sprintf("%d", stepRange.StartStep))
		} else {
			parts = append(parts, fmt.Sprintf("%d-%d", stepRange.StartStep, stepRange.EndStep))
		}
	}
	return strings.Join(parts, ",")
}

// optionalText returns nil for an empty string.
func optionalText(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}
