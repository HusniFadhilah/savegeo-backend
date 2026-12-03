# SAVEGEO Backend Operations Runbook

## Local workflow

### Security rollout requirements

The runtime image runs as UID/GID 10001. Before deploying it, back up the
database and runtime directory, verify the absolute runtime directory on the
server, and grant that UID read/write access to the mounted `var` directory.
Check existing model, upload and dMRV evidence files as well as newly created
files. The worker and API must mount the same runtime directory. Do not change
production ownership until the target directory and backup have been checked.
Keep existing host ownership and grant UID 10001 an explicit ACL on `var`, with
default ACLs on its directories. Test both the deployment account and UID 10001.
The production API binds to loopback behind Apache. `prepare_runtime_database.py`
verifies the Docker bridge gateway used by that proxy and records it as trusted;
Uvicorn proxy-header rewriting stays disabled so forwarding is interpreted once.

The web process loads carbon models from ONNX and JSON only. Keep legacy
pickle files and original metadata as backup. Convert trusted legacy models
offline with `python -m scripts.convert_trusted_carbon_model <file.pkl> --sha256
<independently-verified-hash>` and compare predictions before rollout. New
uploads accept ONNX, remain inactive and require review before activation.
Uploaded files must never be passed to the offline pickle converter.

`/api/live` checks process availability; `/api/ready` checks database access
and returns 503 on failure. Production smoke tests must also check schema
revision, authorized access and analysis results.

1. Create `.venv` with Python 3.11.
2. Install `pip install -e ".[dev]"`.
3. Copy `.env.example` to `.env` and set `DATABASE_URL`, JWT, GEE, and storage settings.
4. Run `alembic upgrade head`, `python -m scripts.seed_config`, and `python -m scripts.seed_rbac`.
5. Start `uvicorn app.main:app --reload --port 8086`.
6. Verify `/api/health` and `/docs`.

## Required checks

Run locally before opening a Pull Request:

```powershell
ruff check . --ignore E501 --ignore B904 --ignore B905
mypy app
bandit -r app -lll
pip-audit . --ignore-vuln PYSEC-2024-110
pytest
```

The CI workflow repeats these checks and adds Gitleaks and Trivy image scanning.

## GitHub Actions configuration

Production deployment secrets:

| Secret | Purpose |
|---|---|
| `DEPLOY_HOST` | Production server hostname/IP |
| `DEPLOY_SSH_PORT` | Production SSH port |
| `DEPLOY_USER` | Production SSH user |
| `BACKEND_REMOTE_DIR` | Backend path on production |
| `BACKEND_HEALTH_URL` | Backend health URL |
| `VPN_CONFIG_B64` | Base64 OpenVPN configuration |
| `VPN_AUTH_B64` | Base64 OpenVPN credentials |
| `SSH_KNOWN_HOSTS` | SSH host fingerprints |
| `SSH_PASSWORD` | Production SSH password |

Doltinuku deployment secrets:

| Secret | Purpose |
|---|---|
| `SFTP_DOLTINUKU_SERVER` | Doltinuku hostname/IP |
| `SFTP_DOLTINUKU_PORT` | SFTP/SSH port |
| `SFTP_DOLTINUKU_USERNAME` | SFTP/SSH user |
| `SFTP_DOLTINUKU_PASSWORD` | SFTP/SSH and sudo password |

AI review configuration uses `OCR_LLM_URL`, `OCR_LLM_AUTH_TOKEN`, `OCR_LLM_MODEL`, and optional `OCR_LLM_USE_ANTHROPIC`.

## Deployment sequence

1. Pull Request runs CI and AI code review.
2. Merge to `main` triggers the selected deployment workflow.
3. Lint, typecheck, security audit, tests, Gitleaks, and Trivy must pass.
4. Source is synchronized to the target server.
5. Database backup and Alembic migration run before restart.
6. Systemd/API health checks and public-domain checks run after restart.

The production and Doltinuku workflows are independent because they target different servers.

## Runtime layout

Production values are supplied by the server `.env`, not Git. Runtime data must persist outside source synchronization:

```text
var/uploads/
var/saved_models/
var/gee-credentials/
var/disaster_rasters/
var/exports/
var/carbon_tile_cache/
```

### Earth Engine service-account credentials

Admin can store multiple service-account JSON keys. Key material stays in the
private encrypted credential storage; the database contains only metadata and
the storage object path. Keep one credential active as the primary and run the
connection check on each intended backup. At initialization and after an
authentication/permission failure during a dMRV analysis, SaveGeo tries the
primary first and then previously checked backups. A key with a failed check is
skipped until it passes a new check.

Rate-limit and quota responses do not trigger an identity switch. The Earth
Engine client and carbon analysis retry logic use bounded backoff, and parallel
jobs must stay within the quotas for their authorized Cloud project and account.
Use Google Cloud/Earth Engine quota settings or reduce worker concurrency when
those limits are reached; do not add accounts to evade quota limits.

### Carbon COG cache and monitoring

Production compose mounts `./var/carbon_tile_cache` at
`/app/var/carbon_tile_cache` and sets `CARBON_TILE_CACHE_DIR` to that path.
Keep this directory on persistent storage so rendered COG tiles survive API
restarts and deployments. `CARBON_TILE_CACHE_TTL_SECONDS` controls expiry
(default 24 hours).

Probe external source reachability and tile counters with:

```bash
curl -fsS https://begeo.husnifd.my.id/api/carbon/datasets/health
curl -fsS https://begeo.husnifd.my.id/api/carbon/tiles/metrics
```

The response includes per-dataset HTTP status/latency and process-local tile
cache counters (`requests`, `cache_hits`, `cache_misses`, `source_reads`,
`rendered`, `empty`, and `errors`). COG tile render logs are emitted at INFO
with dataset, XYZ coordinates, source count, and elapsed milliseconds; source
read failures remain at DEBUG because missing ocean tiles are expected.
World-scale low-zoom requests that would open more than
`CARBON_TILE_MAX_SOURCE_TILES` COGs are skipped with a transparent response;
zooming into the AOI then requests the detailed, cacheable tiles.

For disaster imagery, database `local_file_path` values must point to the target server. Thumbnail URLs use `/disaster-thumbnails/...` and the web server must proxy that path to FastAPI.

### Local Ollama on the LEN H100 server

The chatbot supports Ollama through its OpenAI-compatible `/v1` API. When the
production API runs in Docker on the same LEN host as Ollama, configure the
server `.env` with the exact model name shown by `ollama list`:

```dotenv
AI_PROVIDER=ollama
AI_MODEL=<model-from-ollama-list>
OLLAMA_BASE_URL=http://host.docker.internal:11434/v1
```

`docker-compose.prod.yml` maps `host.docker.internal` to the Linux host
gateway. Production deployment installs an iptables guard for the host's
Ollama (`11434`) and OpenCode (`4096`) ports. It allows loopback and the current
IPv4 addresses of only the SaveGeo API and analysis-worker containers, and
drops other inbound TCP connections to those ports. Deployment refreshes the
allowlist after recreating containers; a systemd unit reapplies it after Docker
starts on reboot. During a release the ports are closed to all non-loopback
sources while containers are replaced. Keep the provider ports out of public Apache and firewall
rules. Check the active rules with:

```bash
sudo iptables -S SAVEGEO_AI_PROVIDER
sudo ip6tables -S SAVEGEO_AI_PROVIDER6
sudo systemctl status savegeo-ai-provider-firewall.service --no-pager
```

Ollama binds to `127.0.0.1` by default. To let the API container connect,
configure its service on the H100 host to listen on the host interfaces; the
iptables rules above limit access to SaveGeo's API and analysis worker:

```bash
sudo systemctl edit ollama
# under [Service]: Environment="OLLAMA_HOST=0.0.0.0:11434"
sudo systemctl daemon-reload
sudo systemctl restart ollama
curl --fail http://127.0.0.1:11434/api/tags
ollama ps

# From the deployed backend directory, verify the exact runtime path too:
python -m scripts.check_ollama
```

Keep ports `11434` and `4096` private to the host/VPN. Do not put Ollama credentials or
the VPN/SSH password in Git; the local OpenAI-compatible client uses the
required but ignored key value `ollama`. If the API and GPU server are
separate machines, configure the firewall on the provider host to allow only
the SaveGeo server's private/VPN address to the provider port, and set
`OLLAMA_BASE_URL` to that private address or an SSH local-forward endpoint.
The LEN host firewall cannot filter traffic to another machine. Select **Ollama
(lokal)** in Admin → System Config → AI Controller when the database contains
an existing `ai.provider` value, because database configuration takes
precedence over the environment fallback.

### Documented test accounts

Create or rotate the four role accounts only on the server, using temporary
environment variables. Do not put these values in `.env.example`, GitHub
Actions, or a commit:

```bash
export SAVEGEO_PASSWORD_SAVEGEOGEOSPATIAL='(value supplied by the operator)'
export SAVEGEO_PASSWORD_EXAMPLE_USER='(value supplied by the operator)'
export SAVEGEO_PASSWORD_DEMO_ADMIN='(value supplied by the operator)'
export SAVEGEO_PASSWORD_SUPER_ADMIN='(value supplied by the operator)'
.venv/bin/python -m scripts.seed_rbac
.venv/bin/python -m scripts.ensure_test_accounts
unset SAVEGEO_PASSWORD_SAVEGEOGEOSPATIAL SAVEGEO_PASSWORD_EXAMPLE_USER \
  SAVEGEO_PASSWORD_DEMO_ADMIN SAVEGEO_PASSWORD_SUPER_ADMIN
```

The command is idempotent. It assigns `SavegeoGeospatial` to
`geospatial_expert`, `example_user` to `viewer`, `demo_admin` to `admin`, and
`super_admin` to the full-access state (`role_id = NULL`). It prints usernames
and role names only; passwords and password hashes are never printed.

## Verification

```bash
curl -fsS https://begeo.husnifd.my.id/api/health
curl -fsSI https://savegeo.husnifd.my.id/
```

Check systemd and recent logs on the server:

```bash
systemctl is-active savegeo-backend.service
journalctl -u savegeo-backend.service -n 150 --no-pager
```

## Rollback

1. Stop the deployment workflow if it is still running.
2. Restore the previous application commit on the target server.
3. Restore the pre-deploy PostgreSQL dump if a migration must be reverted.
4. Restart `savegeo-backend.service`.
5. Verify `/api/health`, authentication, and the affected feature.

## dMRV foundation, evidence and review (migrations 0039–0044)

1. `alembic upgrade head` creates the project, membership, boundary, field-data, monitoring-period, durable-job, evidence-package, submission, and review-finding tables.
2. `python -m scripts.seed_rbac` grants the project-creation permission to the built-in `admin` role. Project reads and mutations still require explicit project membership and role checks.
3. The API stores ZIP packages under `DMRV_EVIDENCE_DIR` (`/app/var/dmrv/evidence` in production). This path is on the persistent `./var:/app/var` mount. Back up the database and this directory as a consistent set; package rows alone cannot recover the ZIP contents.
4. ZIP manifests and entry checksums are checked on verify and download. This is not object-lock/WORM storage and does not replace a retention policy or restore drill. No production restore drill has been completed for this feature.
5. Evidence packages built from the current field-summary snapshot are intentionally incomplete. Submission is blocked until every required component is provided and reviewed. `approved` means internal reviewer approval only; external verification and issuance require separately documented authorized records.
6. A rollback below migration `0043_dmrv_evidence_packages` removes submission/review tables; a rollback below `0042_dmrv_monitoring_periods` also removes evidence package metadata. Restore the database and evidence files from the same verified backup rather than downgrading production data in place.

## Reproducible model training (DVC and MLflow)

The optional `mlops` extra installs DVC and MLflow without adding them to the production API runtime. The committed `dvc.yaml` pipeline reads a field/reference CSV whose location and training parameters are set in `params.yaml`; sensitive measurements must be stored in a private DVC remote, not Git. Configure that remote in the operator's local DVC config before pushing data.

```bash
pip install -e '.[mlops]'
dvc remote add --local --default savegeo <private-object-storage-uri>
dvc add data/training/carbon.csv
dvc push
dvc repro train_grouped_carbon
```

The trainer rejects missing/non-finite values, fewer than five independent plot groups, constant targets, and models that fail the configured GroupKFold preflight when `--register` is used. Defaults require R2 >= 0 and candidate RMSE below the mean-baseline RMSE; adjust `training.minimum_r2` and `training.max_baseline_rmse_ratio` only for a documented domain policy. OOF metrics, baseline, dataset and artifact SHA-256 values, feature/target schema, seed, estimator settings, installed distribution versions and Git revision are written to the run manifest. `--mlflow` additionally logs parameters, metrics and artifacts to `MLFLOW_TRACKING_URI`; credentials and tracking URI belong in the deployment secret store. The project does not yet include a complete environment lockfile, so the resolved-version manifest improves auditability but does not by itself guarantee bit-for-bit reproduction across machines.

Without DVC, a candidate can be trained directly with `python -m scripts.train_reproducible_model` and the same CLI arguments. `--register` stores a content-addressed ONNX artifact as an inactive candidate; it never activates or makes the model default. Evaluation and independent review in Admin are still required before activation. DVC execution and MLflow connectivity require the operator's dataset, private remote and tracking service, so they are not claimed as production-verified here.

Reference-raster GEE training follows the same lifecycle: new saved ensembles receive content-derived version names, encrypted spatial out-of-fold evidence and the `evaluated` state. Training no longer switches the serving version. A reviewer still needs to inspect that evidence and activate the exact artifact in Admin.

Earth Engine analysis jobs (carbon, vegetation and land cover/change) pin the current serving-code identity. The pin includes the product version, deployment commit when available, a SHA-256 over the carbon, vegetation, land-cover, dataset-registry and shared GEE serving modules, and the configured land-cover model registry checksum. A queued job is rejected with 409 if the serving deployment or registry changes before execution. Database-backed ONNX and frozen GEE carbon ensembles additionally pin their row, version, artifact checksum and approval digest. The manifest records the serving revision for later report generation. This pins application code and registered model configuration; it does not freeze mutable collections/assets hosted by Earth Engine.

### Field predictions from GEE

`POST /api/admin/carbon-calibration/datasets/{dataset_id}/field-predictions` starts a stored `CarbonCalibrationRun` for one pool/year and a batch of up to 500 observations. It automatically selects the highest-scoring active GEE saved ensemble for that pool, requiring a current encrypted evaluation and independent approval. Pass `offset` to process later batches. The run endpoint is `GET /api/admin/carbon-calibration/runs/{run_id}`. Predictions are keyed by model name/version, year and artifact checksum; reruns reuse matching values and refuse to overwrite different values under the same identity. Admin UI then pairs the stored predictions against field calibration/validation plots and saves the resulting assessment automatically; SOC requires an explicit matching depth, and time-gap/coverage exclusions remain visible. The automatic assessment does not create a calibration candidate; run the manual assessment after all required batches are present when fitting a calibration candidate.

Plot polygons in `carbon_field_plots.geometry_normalized` are used when available. Older observations without a polygon use a circular buffer with area equal to the recorded plot area and center at its coordinates. Run metrics disclose which observations lacked valid pixels and include a checksum of the generated prediction snapshot. This provides automatic prediction pairing for eligible saved GEE ensembles; it does not create field observations, validate unapproved models, or establish representativeness. Jobs currently use the carbon-calibration in-process executor, so operators must monitor/reconcile queued or running rows after a process restart.

### Reports from saved analysis jobs

`POST /api/reports/analysis-jobs/{job_id}/executive-summary` creates a DOCX from the persisted successful result and server provenance. It enforces job ownership and feature access and refuses client-supplied replacement metrics. The carbon workspace exposes this report per completed analysis job; its existing complete PDF export remains available. No report approval/version workflow is implied by this endpoint.

### Pre-deploy recovery bundle

The production deploy step now refuses to continue when PostgreSQL is not running or the pre-deploy custom-format dump fails its non-empty and `pg_restore --list` checks. It atomically writes the dump, archives `var/dmrv/evidence` when present, and records SHA-256 checksums plus the deployed application commit in a manifest. These artifacts are kept under the sibling `private-backups` directory with restrictive permissions. This step does not encrypt artifacts, schedule off-host copies, or prove restoreability; do not treat it as a completed disaster-recovery control until encrypted storage, retention, and an isolated restore drill are configured and recorded.

### Operations not verified here

DVC/MLflow, the GEE field extraction route, report download, production database migrations, and live inference are not exercised by the code changes described above. A DVC dataset, private remote and MLflow tracking service must be configured by the operator. The pre-deploy bundle checks structural readability and checksums only; it is not a substitute for a restore drill.

### Encrypted backup to local S3-compatible storage

The GitHub workflows `backup-production.yml` and `restore-drill-production.yml` use the server's private S3-compatible endpoint, backed by SeaweedFS. This storage is on the same host and disk as SaveGeo; it protects against database or application-level problems, but it is not an off-site backup and cannot protect against loss of that host or disk. The server schedule is weekly to keep the versioned full backups within available disk space. Retention is 30 days; the restore drill runs after the weekly backup.

Run `sudo bash scripts/install_backup_host_dependencies.sh` once on the Ubuntu production host, then `bash scripts/setup_local_s3_backup_storage.sh` from the deployed backend directory. The setup creates `.env.backup`, an age identity, S3 credentials, a SeaweedFS data directory, and the local service. Keep `.env.backup`, `private-backups/local-s3/s3-config.json`, and `private-backups/local-s3/secrets/age-identity.txt` out of GitHub and source control; the setup script applies restrictive file permissions. The S3 API listens only on `127.0.0.1:8333`.

Each weekly run encrypts the database, dMRV evidence, and selected persistent runtime data with age before upload. Plaintext archives are not written to the host temporary directory. The workflow enables versioning and applies a scoped lifecycle rule. The restore drill checks encrypted checksums, restores the database into a network-isolated disposable PostgreSQL container, checks the Alembic marker and application table count, and safely extracts evidence/runtime archives into temporary directories. Keep active `SECRET_ENCRYPTION_KEYS` available separately for recovery; they are deliberately not included in the backup. A successful workflow run verifies storage and restore mechanics, but same-host placement still carries host/disk-loss risk.

The deployment also keeps a verified pre-deploy PostgreSQL dump under `../private-backups`. Run `restore-local-backup-drill-production.yml` manually to restore the latest dump into a disposable PostgreSQL container with networking disabled. This verifies that the on-host database backup can be read and restored without writing to production. It does not replace a backup on a separate host or cloud service. The backup scripts read only their allowlisted settings from the private backup environment file as data and never execute that file.

### Durable field-prediction extraction

Field prediction requests now commit to `carbon_calibration_runs` and return immediately. The `field-prediction-worker` Compose service claims rows with `FOR UPDATE SKIP LOCKED`, maintains an expiring lease and heartbeat, retries transient provider failures with bounded backoff, and requeues expired leases after a worker restart. Final prediction rows publish only while the worker still owns the lease. Migration `0060_durable_field_prediction_queue` is required before enabling the new worker. Production deployment and an Earth Engine extraction run remain unverified.

### Portfolio dashboard and analysis preflight

`GET /api/dmrv/dashboard` returns a membership-filtered portfolio summary across projects, analysis jobs, monitoring periods, evidence packages, submissions, and risk records, with an optional date window. `GET /api/dmrv/projects/{id}/dashboard` provides the same summary for one project. The existing portfolio page uses the cross-project endpoint for its counters and recent jobs. `/api/analysis-jobs/preflight` reports local input/workload checks; the analysis queue and project-analysis path block invalid geometry/date/year/cloud/resolution input, and completed jobs retain only quality signals actually reported by their data providers. GEE credentials and catalog availability are checked at execution time and are intentionally reported as deferred during local preflight.

### GEE model review and activation

Configured custom land-cover classifier assets are now registered as immutable `UploadedModel` releases with a config checksum. `POST /api/admin/landcover-models/releases/{id}/evaluate` samples the exact GEE release at independent holdout locations, computes confusion-matrix metrics on the server, retains holdout data encrypted, and records split/source declarations. The existing request-review, independent-review, and activate routes apply to these releases. Custom GEE asset serving fails closed until approval and activation; analysis jobs pin the active release id, version, artifact hash, and approval digest. Built-in upstream reference products remain code/data adapters and do not claim field validation; custom GEE providers need a server-side evaluation adapter before activation is supported.

### Metrics, trace context, and structured logs (C-10)

`GET /api/admin/metrics` (permission `config.read`) returns Prometheus text with
`savegeo_http_requests_total`, `savegeo_http_request_duration_seconds_{sum,count}`
(labelled by route template, never raw path), `savegeo_integration_calls_total`
and `savegeo_integration_duration_seconds_sum` per integration, and
`savegeo_fallback_total{integration,reason}` for every use of a degraded path
(secondary AI provider, static AI reply, remote or checked boundary polygons,
public Chloris tiles, Earth Engine credential failover, relaxed Sentinel-2 cloud
threshold, wider-window gap fill). Every outbound HTTP call of the API and all workers is
counted by `savegeo_outbound_requests_total{integration,outcome}` (outcome `ok`,
`client_error`, `error`) with `savegeo_outbound_request_duration_seconds_{sum,count}`; the
integration name is derived from the target host only (known provider aliases, otherwise the
registrable domain, at most 64 names and then `external_other`), so integrations added later
are covered without code changes (set `OUTBOUND_TELEMETRY=0` in `.env` to switch this off). Each process writes a snapshot to
`METRICS_DIR` (`/app/var/metrics` in production) and the endpoint sums the fresh
ones, so API and workers appear together.

Every response carries a W3C `traceparent` header (an incoming valid one is
honoured) and `X-Request-ID`; both ids are on each log line. Production sets
`LOG_FORMAT=json` so logs are one JSON object per line.

Central tracing is off until a collector exists. Set `OTEL_EXPORTER_OTLP_ENDPOINT` (an
`http(s)` base URL; spans go to `<endpoint>/v1/traces` as OTLP/HTTP JSON), optionally
`OTEL_EXPORTER_OTLP_HEADERS` (`key=value,...`, for example an API key) and `OTEL_SERVICE_NAME`,
in the server `.env` and recreate the containers. Server spans carry the route template, method,
and status; client spans carry only the integration name, method, and status. URLs, query strings,
headers, bodies, and user ids are never exported. Export runs on a background thread with a
bounded queue and cannot slow or fail a request; `savegeo_trace_spans_exported_total` and
`savegeo_trace_spans_dropped_total{reason}` show whether the collector keeps up. Until an endpoint
is configured, correlation is by `trace_id`/`request_id` in the logs.

### Credential inventory and secrets at rest (R-9)

Provider API keys and key-pool entries in `system_config` are sealed with the
operator keyring (`enc:v1:` prefix). Legacy plaintext rows stay readable until
sealed. Inventory, then seal, from the deployed backend directory:

    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.credential_inventory
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.encrypt_config_secrets          # dry run
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.encrypt_config_secrets --apply

The inventory prints names, state (`sealed`/`plaintext`/`env`/`missing`), age, and
the next action; it never prints a value. `provider_rotation_required` means only
the provider account owner can reissue the key; sealing does not replace that.

### Paged list endpoints and error codes (C-7, C-3)

Lists that grow with data accept `limit` (default 500, max 1000) and `offset`; the
body shape is unchanged and `X-Total-Count`/`X-Next-Offset` carry the totals.
After editing `app/core/problem.py`, run `python -m scripts.export_error_codes`
and copy `app/core/error_codes.json` to the frontend `src/services/apiErrorCodes.json`.


### Security headers behind the reverse proxy

The API sends one correct set of security headers. The proxy layers in front of it (nginx at the edge,
Apache on the host) add their own copies, some contradictory (`X-Frame-Options: DENY` and `SAMEORIGIN`)
and one `Content-Security-Policy` spread over several lines. That configuration is not in this repository.
Check a deployed URL, from any machine, with:

    python -m scripts.check_security_headers https://<host>/api/live

It prints one `PROBLEM` line per duplicated, contradictory, or multi-line security header and exits 1; it
exits 0 only when each header is sent once on one line. Use it as the acceptance test after any proxy change.

### Provider health, reference-model review, and secret redaction (C-12, C-8, M-3)

`GET /api/admin/providers/health` (permission `config.read`) runs free, read-only checks of Earth Engine
(evaluates the constant 1), Planetary Computer and Copernicus STAC (catalog root), NASA FIRMS (`mapkey_status`),
Chloris (reachability and configuration), and Airbus OneAtlas (token request). Results are cached for 30 seconds
(`?force=true` skips the cache) and contain a status (`ok`, `unconfigured`, `auth_failed`, `rate_limited`,
`timeout`, `unreachable`, `http_error`, `invalid_response`) and a latency, never a key, token, or upstream body.
`GET /api/admin/ai/health` does the same for the AI providers.

`GET /api/admin/models/registry` lists uploaded and reference models (carbon, disaster, land cover) in one schema.
Reference models carry a `definition_sha256` and a `review_status`: `unreviewed`, `approved` or `rejected` for the
exact definition reviewed, or `needs_review` once the definition changed after a review.
`POST /api/admin/models/registry/{registry}/{key}/review` (permission `model.approve`, recent MFA) records a review
and an audit-log entry; `GET .../reviews` lists them. A review is a record: it does not switch a model on or off.
Migration `0072_reference_model_reviews` adds the table; it is additive.

Log lines are redacted by pattern and by value. Every credential the process reads (settings, sealed
`system_config` values, AI provider keys and key pools) is registered with `app.core.logging_security`, and its exact
value, also URL-encoded, is replaced by `[REDACTED_SECRET]` in log messages and tracebacks. This covers providers that
echo a rejected key inside a sentence, which no pattern can recognise. `tests/test_secret_leak_dynamic.py` drives
FIRMS, OneAtlas, the five AI providers (probes and SDK calls), SMTP, and Earth Engine with a canary secret against an
upstream that echoes it, and fails if the canary reaches a log line or a client-facing error.
