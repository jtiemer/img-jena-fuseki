"""Shared fixtures for container integration test modules."""

from typing import TYPE_CHECKING

import pytest

from integration.helpers import sparql_update

if TYPE_CHECKING:
    from conftest import FusekiInstance


@pytest.fixture(scope="module")
def seeded_fuseki(fuseki_instance: FusekiInstance) -> FusekiInstance:
    """Seed baseline default-graph and named-graph triples so tests are order-independent."""
    upd = sparql_update(
        fuseki_instance,
        """
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
        INSERT DATA {
          <http://example.org/test/item1> rdfs:label "fuseki integration test item" ;
                                          skos:prefLabel "preferred ontology concept" ;
                                          skos:altLabel "alternate synonym term" ;
                                          rdfs:comment "detailed description for text_long index" ;
                                          skos:definition "formal conceptual definition for long search" .
          GRAPH <http://example.org/namedgraph> {
            <http://example.org/test/item2> rdfs:label "named graph test item" .
          }
        }
        """,
    )
    assert upd.status in {200, 204}
    return fuseki_instance
