"""Apache Shiro 4-role RBAC matrix integration tests."""

import re
import urllib.parse
from typing import TYPE_CHECKING

import pytest

from integration.helpers import ADMIN_AUTH, BACKUP_USER_AUTH, RO_USER_AUTH, RW_USER_AUTH, sparql_query, sparql_update
from perfectly_good_fuseki.http_client import http_request

if TYPE_CHECKING:
    from conftest import FusekiInstance

pytestmark = pytest.mark.integration


@pytest.mark.capability("shiro_rbac")
def test_shiro_rbac_enforcement(seeded_fuseki: FusekiInstance) -> None:
    """Verify full (principal, endpoint, HTTP verb) RBAC truth table and failure modes."""
    forbid_ttl = '<http://example.org/forbid> <http://example.org/p> "no" .\n'
    forbid_update = 'INSERT DATA { <http://example.org/forbid> <http://example.org/p> "no" . }'
    shacl_valid = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "@prefix ex: <http://example.org/test/> .\n"
        "ex:LabelShape a sh:NodeShape ; sh:targetNode ex:item1 ; "
        "sh:property [ sh:path rdfs:label ; sh:minCount 1 ] .\n"
    )
    shacl_invalid = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix foaf: <http://xmlns.com/foaf/0.1/> .\n"
        "@prefix ex: <http://example.org/test/> .\n"
        "ex:NameShape a sh:NodeShape ; sh:targetNode ex:item1 ; "
        "sh:property [ sh:path foaf:name ; sh:minCount 1 ] .\n"
    )
    select_qs = urllib.parse.urlencode({"query": "SELECT * WHERE {} LIMIT 1"})
    update_form = urllib.parse.urlencode({"update": forbid_update})

    # 1. /$/ping is reachable (200) anonymously and with every valid principal
    for principal in (None, BACKUP_USER_AUTH, RO_USER_AUTH, RW_USER_AUTH, ADMIN_AUTH):
        ping_resp = http_request(seeded_fuseki.host, seeded_fuseki.port, "GET", "/$/ping", auth=principal)
        assert ping_resp is not None and ping_resp.status == 200

    # 2. Anonymous requests rejected with 401 on EVERY protected endpoint and verb
    anon_protected: list[tuple[str, str, str | None, dict[str, str] | None]] = [
        ("GET", f"/default/query?{select_qs}", None, {"Accept": "application/sparql-results+json"}),
        ("POST", "/default/update", update_form, {"Content-Type": "application/x-www-form-urlencoded"}),
        ("GET", "/default/get?default", None, {"Accept": "text/turtle"}),
        ("POST", "/default/get?default", forbid_ttl, {"Content-Type": "text/turtle"}),
        ("GET", "/default/data?default", None, {"Accept": "text/turtle"}),
        ("POST", "/default/data?default", forbid_ttl, {"Content-Type": "text/turtle"}),
        ("PUT", "/default/data?default", forbid_ttl, {"Content-Type": "text/turtle"}),
        ("DELETE", "/default/data?default", None, None),
        ("POST", "/default/shacl?graph=default", shacl_valid, {"Content-Type": "text/turtle"}),
        ("POST", "/default", forbid_update, {"Content-Type": "application/sparql-update"}),
        ("GET", "/$/server", None, None),
        ("GET", "/$/datasets", None, None),
        ("GET", "/$/stats", None, None),
        ("POST", "/$/backup/default", None, None),
        ("POST", "/$/compact/default", None, None),
    ]
    for method, path, body, headers in anon_protected:
        resp = http_request(seeded_fuseki.host, seeded_fuseki.port, method, path, body=body, headers=headers, auth=None)
        assert resp is not None and resp.status == 401, f"expected 401 for anon {method} {path}, got {resp}"

    # 3. Bad passwords, removed 'reader' user, and unknown users rejected with 401
    for bad_auth in (
        ("admin", "wrong-pass"),
        ("rw_user", "wrong-pass"),
        ("ro_user", "wrong-pass"),
        ("backup_user", "wrong-pass"),
        ("reader", "change-me"),
        ("ghost", "change-me"),
    ):
        assert sparql_query(seeded_fuseki, "SELECT * WHERE {} LIMIT 1", auth=bad_auth).status == 401

    # 3b. Dedicated backup_user: allowed ONLY on GET /default/get (including N-Quads MVCC export);
    #     405 on POST/PUT/DELETE /default/get; 403 on /query, /shacl, /update, /data, POST /default, and /$/**.
    nq_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "GET",
        "/default/get",
        headers={"Accept": "application/n-quads"},
        auth=BACKUP_USER_AUTH,
    )
    assert nq_resp is not None and nq_resp.status == 200
    assert "fuseki integration test item" in nq_resp.body
    assert "http://example.org/namedgraph" in nq_resp.body

    for write_method in ("POST", "PUT", "DELETE"):
        has_body = write_method in {"POST", "PUT"}
        refused = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            write_method,
            "/default/get?default",
            body=forbid_ttl if has_body else None,
            headers={"Content-Type": "text/turtle"} if has_body else None,
            auth=BACKUP_USER_AUTH,
        )
        assert refused is not None and refused.status == 405

    assert sparql_query(seeded_fuseki, "SELECT * WHERE {} LIMIT 1", auth=BACKUP_USER_AUTH).status == 403
    assert sparql_update(seeded_fuseki, forbid_update, auth=BACKUP_USER_AUTH).status == 403
    bk_shacl = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "POST",
        "/default/shacl?graph=default",
        body=shacl_valid,
        headers={"Content-Type": "text/turtle"},
        auth=BACKUP_USER_AUTH,
    )
    assert bk_shacl is not None and bk_shacl.status == 403
    for method in ("GET", "POST", "PUT", "DELETE"):
        has_body = method in {"POST", "PUT"}
        resp = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            method,
            "/default/data?default",
            body=forbid_ttl if has_body else None,
            headers={"Content-Type": "text/turtle"} if has_body else None,
            auth=BACKUP_USER_AUTH,
        )
        assert resp is not None and resp.status == 403, f"expected 403 for backup_user {method} /default/data"

    # 4. Read endpoints (/query + Lucene, GET /get, /shacl valid & invalid) work for ALL 3 roles,
    #    and read-only GSP /get refuses POST/PUT/DELETE with 405 for ALL 3 roles (even admin).
    for role_name, auth in (("ro_user", RO_USER_AUTH), ("rw_user", RW_USER_AUTH), ("admin", ADMIN_AUTH)):
        q_resp = sparql_query(
            seeded_fuseki,
            """
            PREFIX text: <http://jena.apache.org/text#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?s ?label WHERE { (?s ?score ?label) text:query (rdfs:label "integration") . }
            """,
            auth=auth,
        )
        assert q_resp.status == 200, f"{role_name} Lucene query failed"
        assert any("integration" in b["label"]["value"] for b in q_resp.json()["results"]["bindings"])

        get_resp = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            "GET",
            "/default/get?default",
            headers={"Accept": "text/turtle"},
            auth=auth,
        )
        assert get_resp is not None and get_resp.status == 200, f"{role_name} GET /default/get failed"

        for write_method in ("POST", "PUT", "DELETE"):
            has_body = write_method in {"POST", "PUT"}
            refused = http_request(
                seeded_fuseki.host,
                seeded_fuseki.port,
                write_method,
                "/default/get?default",
                body=forbid_ttl if has_body else None,
                headers={"Content-Type": "text/turtle"} if has_body else None,
                auth=auth,
            )
            assert refused is not None and refused.status == 405, (
                f"expected 405 for {role_name} {write_method} /default/get, got {refused}"
            )

        ok_shacl = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            "POST",
            "/default/shacl?graph=default",
            body=shacl_valid,
            headers={"Content-Type": "text/turtle"},
            auth=auth,
        )
        assert ok_shacl is not None and ok_shacl.status == 200 and re.search(r"sh:conforms\s+true\b", ok_shacl.body)

        bad_shacl = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            "POST",
            "/default/shacl?graph=default",
            body=shacl_invalid,
            headers={"Content-Type": "text/turtle"},
            auth=auth,
        )
        assert bad_shacl is not None and bad_shacl.status == 200 and re.search(r"sh:conforms\s+false\b", bad_shacl.body)

    # 5. ro_user strictly denied (403) on SPARQL update and all 4 GSP /data verbs
    assert sparql_update(seeded_fuseki, forbid_update, auth=RO_USER_AUTH).status == 403
    for method in ("GET", "POST", "PUT", "DELETE"):
        has_body = method in {"POST", "PUT"}
        resp = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            method,
            "/default/data?default",
            body=forbid_ttl if has_body else None,
            headers={"Content-Type": "text/turtle"} if has_body else None,
            auth=RO_USER_AUTH,
        )
        assert resp is not None and resp.status == 403, f"expected 403 for ro_user {method} /default/data"

    # 6. rw_user allowed on SPARQL update (INSERT + DELETE) and all 4 GSP /data verbs (POST, PUT, GET, DELETE)
    assert sparql_update(
        seeded_fuseki,
        'INSERT DATA { <http://example.org/rw-probe> <http://example.org/p> "ok" . }',
        auth=RW_USER_AUTH,
    ).status in {200, 204}
    assert sparql_update(
        seeded_fuseki,
        'DELETE DATA { <http://example.org/rw-probe> <http://example.org/p> "ok" . }',
        auth=RW_USER_AUTH,
    ).status in {200, 204}

    rw_gsp_path = "/default/data?graph=http://example.org/rw-gsp-probe"
    for method, body in (
        ("POST", '<http://example.org/rw-gsp> <http://example.org/p> "post" .\n'),
        ("PUT", '<http://example.org/rw-gsp> <http://example.org/p> "put" .\n'),
    ):
        resp = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            method,
            rw_gsp_path,
            body=body,
            headers={"Content-Type": "text/turtle"},
            auth=RW_USER_AUTH,
        )
        assert resp is not None and 200 <= resp.status < 300, f"rw_user {method} /default/data failed: {resp}"
    rw_gsp_get = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "GET",
        rw_gsp_path,
        headers={"Accept": "text/turtle"},
        auth=RW_USER_AUTH,
    )
    assert rw_gsp_get is not None and rw_gsp_get.status == 200 and '"put"' in rw_gsp_get.body
    rw_gsp_del = http_request(seeded_fuseki.host, seeded_fuseki.port, "DELETE", rw_gsp_path, auth=RW_USER_AUTH)
    assert rw_gsp_del is not None and 200 <= rw_gsp_del.status < 300

    # 7. backup_user, ro_user, and rw_user strictly denied (403) on dataset-root POST /* and ALL /$/** endpoints
    admin_paths = (
        ("GET", "/$/server"),
        ("GET", "/$/datasets"),
        ("GET", "/$/stats"),
        ("POST", "/$/backup/default"),
        ("POST", "/$/compact/default"),
    )
    for role_name, auth in (("backup_user", BACKUP_USER_AUTH), ("ro_user", RO_USER_AUTH), ("rw_user", RW_USER_AUTH)):
        root_post = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            "POST",
            "/default",
            body=forbid_update,
            headers={"Content-Type": "application/sparql-update"},
            auth=auth,
        )
        assert root_post is not None and root_post.status == 403, f"expected 403 for {role_name} POST /default"
        for method, admin_path in admin_paths:
            resp = http_request(seeded_fuseki.host, seeded_fuseki.port, method, admin_path, auth=auth)
            assert resp is not None and resp.status == 403, f"expected 403 for {role_name} {method} {admin_path}"

    # 8. Admin allowed on control-plane inspection endpoints (/$/server, /$/datasets, /$/stats)
    for admin_get_path in ("/$/server", "/$/datasets", "/$/stats"):
        resp = http_request(seeded_fuseki.host, seeded_fuseki.port, "GET", admin_get_path, auth=ADMIN_AUTH)
        assert resp is not None and resp.status == 200, f"expected 200 for admin GET {admin_get_path}"

    # 9. Verify NONE of the rejected write attempts (anon, ro_user, rw_user, or 405 /get) mutated the dataset
    verify_clean = sparql_query(
        seeded_fuseki,
        "SELECT ?o WHERE { <http://example.org/forbid> ?p ?o }",
        auth=ADMIN_AUTH,
    )
    assert verify_clean.status == 200
    assert verify_clean.json()["results"]["bindings"] == []
