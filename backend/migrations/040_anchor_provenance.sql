ALTER TABLE evaluator_anchors
    ADD COLUMN source_rehearsal text REFERENCES rehearsals(code),
    ADD COLUMN provenance text NOT NULL DEFAULT 'pending'
        CHECK (provenance IN ('confirmed','independent','pending')),
    ADD COLUMN provenance_by text REFERENCES users(username),
    ADD COLUMN provenance_at timestamptz;
ALTER TABLE evaluator_anchors
    ADD CONSTRAINT evaluator_anchors_provenance_shape CHECK (
        (provenance='confirmed' AND source_rehearsal IS NOT NULL)
        OR (provenance='independent' AND source_rehearsal IS NULL)
        OR (provenance='pending')
    );
