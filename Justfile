# Repository-wide recipes. App-specific ones live next to each app (apps/cli/Justfile).

default:
    @just --list

# End-to-end suite: a real nats-server (plaintext and tls:// + payload encryption),
# test-edge SDK edges and the CLI built from apps/cli. Needs nats-server
# (PUDA_NATS_SERVER or PATH), Go (PUDA_GO or PATH) and openssl; a missing one fails the run.
# Usage: just e2e [pytest args], e.g. just e2e -k protocol
e2e *args:
    uv run --package puda pytest tests/e2e {{args}}
