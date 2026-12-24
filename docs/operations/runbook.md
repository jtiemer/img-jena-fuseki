# Runbook

Step-by-step procedures for local development, testing, and data management.

## Local Setup

### 1. Validate scaffolding & unit tests

Runs offline file, config, `entrypoint.sh` syntax, and Python CLI checks:

```bash
uv run pytest -v
```

### 2. Build image

```bash
uv run pgfuseki image build
```

### 3. Create and start dev container

```bash
uv run pgfuseki dev create
```

### 4. Verify health

```bash
uv run pgfuseki ping
```

Expected: ISO 8601 timestamp. If nothing returns, do not assume it is merely stunned.

### 5. Query initial state

```bash
curl -fsS -u admin:change-me \
  -H "Accept: application/sparql-results+json" \
  -G "http://localhost:3030/default/query" \
  --data-urlencode "query=SELECT (COUNT(?s) as ?count) WHERE { ?s ?p ?o }"
```

Expected: `count = 0`.

### 6. Insert a triple

```bash
curl -fsS -u admin:change-me -X POST \
  "http://localhost:3030/default/update" \
  --data-urlencode "update=PREFIX ex: <http://example.org/> PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> INSERT DATA { ex:item1 rdfs:label \"Test Item\" . }"
```

### 7. Query the triple

```bash
curl -fsS -u admin:change-me \
  -H "Accept: application/sparql-results+json" \
  -G "http://localhost:3030/default/query" \
  --data-urlencode "query=PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> SELECT ?label WHERE { ?s rdfs:label ?label }"
```

Expected: JSON containing `Test Item`.

### 8. Fulltext search

```bash
curl -fsS -u admin:change-me \
  -H "Accept: application/sparql-results+json" \
  -G "http://localhost:3030/default/query" \
  --data-urlencode "query=PREFIX text: <http://jena.apache.org/text#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?s ?label WHERE { (?s ?score ?label) text:query (rdfs:label \"test\") . }"
```

### 9. Verify persistence

Restart and re-query:

```bash
uv run pgfuseki dev restart
curl -fsS -u admin:change-me \
  -H "Accept: application/sparql-results+json" \
  -G "http://localhost:3030/default/query" \
  --data-urlencode "query=PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> SELECT ?label WHERE { ?s rdfs:label ?label }"
```

Expected: `Test Item` still returned, none the worse for the interruption.

---

## Integration Tests

Run the full container integration test suite (auto-builds `pgfuseki:<version>-test` if absent, runs all OCI contract,
security, RDF/Lucene/GSP/SHACL, persistence, CLI, and JSON logging checks, and tears down isolated containers/volumes):

```bash
uv run pytest -m integration -v
```

Coverage (25 capabilities in `tests/capabilities.yaml`): OCI contract, 4-role Shiro RBAC & fail-closed credentials,
SPARQL `SELECT`/`ASK`/`CONSTRUCT`/`DESCRIBE` + content negotiation, SPARQL Update, named-graph isolation, Lucene
(`rdfs:label`, `skos:prefLabel`, `skos:altLabel`, `rdfs:comment`, `skos:definition`), GSP read/write/delete, SHACL,
restart persistence, offline Jena CLI (`tdb2.*`, `jena.textindexer`), online `/$/compact/default`, config overrides,
`DATASET_NAME`, `ConsoleJson` exceptions, streaming backup & atomic cold restore DR drills (`filesystem`, S3 WORM +
KMS against `moto`, Azure Blob + X25519 against `azurite`), 3-topology TLS/mTLS Caddy DMZ tests, and enterprise
JWT/EasyAuth Shiro RBAC.

---

## Data Management (Backup, Verify, Restore, Prune)

```bash
# Streaming MVCC backup (zero write freeze, zstd + dual SHA-256 manifest)
PGFUSEKI_BACKUP_PASSWORD=change-me uv run pgfuseki data backup --target-dir ./backups --dev

# List, verify, prune, and atomic cold restore (rebuilds TDB2 + Lucene)
uv run pgfuseki data list --target-dir ./backups
uv run pgfuseki data verify --target-dir ./backups --dataset default
uv run pgfuseki data prune --target-dir ./backups --dry-run
uv run pgfuseki data restore --mode cold --target-dir ./backups --dev
```

See [Operations Guide](operations.md#backup--restore) for AWS S3 WORM, Azure Blob / ADLS Gen2, client-side AEAD
encryption, and cloud lifecycle policy JSON generation.

## Cleanup

Remove the container and data volume cleanly so that it becomes an ex-container:

```bash
uv run pgfuseki dev delete --purge-volume
```

---

## Troubleshooting

### Port 3030 in use

The port auto-resolves. Override manually:

```bash
uv run pgfuseki dev create --port 3031
```

Or find the current listener:

```bash
docker ps | grep 3030
```

### Lucene indexing error on startup

Entrypoint checks for `text:TextDataset` in `config.ttl`. To run without fulltext:

```bash
REQUIRE_LUCENE=false uv run pgfuseki dev create
```

### Invalid credentials

Inspect the mounted Shiro config:

```bash
docker exec fuseki-dev cat /fuseki/config/shiro.ini
```

### Offline database query

Query TDB2 directly via CLI (automatically stops and restarts the dev container to release TDB2's lock):

```bash
uv run pgfuseki data query "SELECT * WHERE { ?s ?p ?o } LIMIT 10"
```

### Container permission errors

On Linux, `mktemp -d` creates directories with mode 700 owned by the host UID. If mounting into the container as a
config override, ensure the directory is readable by UID 10001:

```bash
chmod 755 /path/to/config/dir
chmod 644 /path/to/config/dir/*
```

### Manual recovery after an interrupted cold restore (`.restore-prev-*`)

If a host crash or filesystem error interrupts the live swap and rollback cannot finish cleanly, `pgfuseki data restore`
leaves Fuseki **stopped** and preserves the prior dataset directories under `/fuseki/data/.restore-prev-<stage-id>/`.
Inspect the volume and restore the previous generation manually before restarting Fuseki:

```bash
docker run --rm --entrypoint sh -v fuseki-dev-data:/fuseki/data pgfuseki:<tag> -c '
  ls -la /fuseki/data
  # Replace <stage-id> and <dataset> after verifying the preserved directory:
  # rm -rf /fuseki/data/<dataset> /fuseki/data/<dataset>-lucene
  # mv /fuseki/data/.restore-prev-<stage-id>/<dataset> /fuseki/data/<dataset>
  # mv /fuseki/data/.restore-prev-<stage-id>/<dataset>-lucene /fuseki/data/<dataset>-lucene
'
```
