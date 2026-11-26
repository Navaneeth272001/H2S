-- E006 — agent local H2S : accusé de transmission des commandes batterie (Point 1), traçabilité IA → Moteur de règles → Jumeau numérique (Point 3), et provenance simulée (I1).
--
--   1. local_commands : suivi de l'accusé matériel reçu de H2S_Shelly_RPi sur h2s/site4/commands/ack
--      (command_ref, transmission_status, acknowledged_at, verification_details).
--   2. local_decisions : indicateur booléen transmission_verified, détails de vérification des relais Shelly,
--      et métadonnées de provenance IA / règles (prediction_id, rule_triggered, expected_soc_pct).
--   3. decision_cache : conservation de l'objet traceability reçu avec l'ordre signé du cloud.
--   4. local_measurements & local_aggregated : conservation de la provenance simulée (is_simulated).
--
-- Rejouable ; appliquée par h2s_agent.storage.migrate.

ALTER TABLE local_commands ADD COLUMN IF NOT EXISTS command_ref VARCHAR(64);
ALTER TABLE local_commands ADD COLUMN IF NOT EXISTS transmission_status VARCHAR(32) DEFAULT 'SENT';
ALTER TABLE local_commands ADD COLUMN IF NOT EXISTS acknowledged_at TIMESTAMPTZ;
ALTER TABLE local_commands ADD COLUMN IF NOT EXISTS verification_details JSONB;
CREATE INDEX IF NOT EXISTS ix_local_commands_command_ref ON local_commands (command_ref) WHERE command_ref IS NOT NULL;

ALTER TABLE local_decisions ADD COLUMN IF NOT EXISTS transmission_verified BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE local_decisions ADD COLUMN IF NOT EXISTS verification_details JSONB;
ALTER TABLE local_decisions ADD COLUMN IF NOT EXISTS prediction_id VARCHAR(100);
ALTER TABLE local_decisions ADD COLUMN IF NOT EXISTS rule_triggered VARCHAR(100);
ALTER TABLE local_decisions ADD COLUMN IF NOT EXISTS expected_soc_pct DOUBLE PRECISION;

ALTER TABLE decision_cache ADD COLUMN IF NOT EXISTS traceability JSONB;

ALTER TABLE local_measurements ADD COLUMN IF NOT EXISTS is_simulated BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE local_aggregated ADD COLUMN IF NOT EXISTS is_simulated BOOLEAN NOT NULL DEFAULT FALSE;
