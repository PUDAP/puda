package loadgen

import (
	"context"
	"errors"
	"testing"

	"github.com/nats-io/nats.go"
)

func TestFetchErrorsAfterCancellationAreIgnored(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if shouldRecordFetchError(ctx, errors.New("connection closed")) {
		t.Fatal("shutdown fetch error should be ignored")
	}
	if shouldRecordFetchError(context.Background(), nats.ErrTimeout) {
		t.Fatal("normal fetch timeout should be ignored")
	}
	if !shouldRecordFetchError(context.Background(), errors.New("broken")) {
		t.Fatal("live fetch error should be recorded")
	}
}
