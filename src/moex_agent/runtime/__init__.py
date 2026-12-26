"""Runtime background services (Phase 1 engineering contours).

This package orchestrates domain modules (strategies, risk, execution, data) into
continuous services with bounded queues, transactional outbox relay, periodic
reconciliation and persisted health telemetry. Live trading stays closed; runtime
services never import LLM agents.
"""
