-- ANN_DATA ARTIFACT REGISTRY (approved 2026-12-01 by user).
-- One GSM may yield multiple .h5ad artifacts; path/adapter/validation belong
-- to the artifact row. Existing geo_anndata_import_* tables stay the run
-- history/state; this table adds the per-artifact registry. No rows are
-- deleted from history tables by this migration.
CREATE TABLE IF NOT EXISTS geo_anndata_artifacts (
    artifact_id       VARCHAR NOT NULL UNIQUE,   -- stable id (uuid4)
    run_id            VARCHAR NOT NULL,
    gsm_id            VARCHAR NOT NULL,
    output_path       VARCHAR NOT NULL,          -- project-relative .h5ad path
    artifact_kind     VARCHAR,                   -- expression | gex_partition | hto_partition | passthrough | dense | unknown
    adapter_name      VARCHAR NOT NULL,
    adapter_version   VARCHAR,                   -- sha256 digest of adapter source; NULL when not evidenced
    validation_status VARCHAR NOT NULL CHECK (validation_status IN ('valid','invalid','unvalidated')),
    schema_version    VARCHAR,
    schema_sha256     VARCHAR,
    checksum_sha256   VARCHAR,                   -- sha256 of the .h5ad file
    n_obs             BIGINT,
    n_vars            BIGINT,
    created_at        TIMESTAMP NOT NULL,
    validated_at      TIMESTAMP,                 -- set ONLY after independent file validation
    PRIMARY KEY (run_id, gsm_id, output_path),
    FOREIGN KEY (run_id) REFERENCES geo_anndata_import_runs(run_id),
    FOREIGN KEY (gsm_id) REFERENCES geo_samples(gsm_id)
);
