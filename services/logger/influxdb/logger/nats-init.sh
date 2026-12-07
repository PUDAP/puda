#!/bin/sh
# Use the subscriber's NATS configuration, including optional TLS/E2EE settings.
# Checks the provisioned response, entity and run streams and this logger's durable
# consumers; never creates, updates or deletes a stream (a missing one is an error).
set -eu
exec /opt/puda/bin/python /opt/puda/subscriber.py --init-streams
