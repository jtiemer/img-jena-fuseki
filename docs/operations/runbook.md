# Runbook

Step-by-step procedures for local development, testing, and data management.

## Local Setup

### 1. Validate scaffolding

Checks file presence, shell syntax, and (optionally) `shellcheck`/`shfmt`:

```bash
bash tests/smoke_test.sh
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
  --data-urlencode "update=PREFIX ex: <http://example.org/> INSERT DATA { ex:item1 ex:name \"Test Item\" . }"
```

### 7. Query the triple

```bash
curl -fsS -u admin:change-me \
  -H "Accept: application/sparql-results+json" \
  -G "http://localhost:3030/default/query" \
  --data-urlencode "query=PREFIX ex: <http://example.org/> SELECT ?name WHERE { ?s ex:name ?name }"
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
  --data-urlencode "query=PREFIX ex: <http://example.org/> SELECT ?name WHERE { ?s ex:name ?name }"
```

Expected: `Test Item` still returned, none the worse for the interruption.

---

## Integration Tests

Run the full integration test suite (builds image, creates test container, runs all checks, cleans up):

```bash
uv run pgfuseki image build --for-tests
bash tests/integration_test.sh
```

Test coverage: SPARQL query/update, named-graph isolation, Lucene search, GSP read/write, SHACL validation, restart
persistence, Jena CLI offline query, config mount override.

---

## Data Management

For transaction-safe backups, stop the container and use `tdb2.tdbbackup` (see
[operations guide](operations.md#transaction-safe-backup-cli-tools)). Automated backup/restore tooling is tracked in
issues `#31` and `#32`.

---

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
