"""Shared NYU course-catalog graph.

The course catalog (Department / Course / Topic / prerequisite chains) is
GLOBAL public data — it is the same for every student — so it lives in one
shared FalkorDB graph, not in any student's per-student graph.

Historically both the scraper (nyu_catalog) and the DAG builder reached for
this graph via `get_student_graph("<some placeholder email>")`, but they
used DIFFERENT placeholder emails ("student@example.com" vs
"student@nyu.edu"), so the scraper wrote the catalog into one graph and the
DAG builder queried a different, empty one — the prerequisite DAG never had
any data to build on.  This module gives both sides one explicit namespace.
"""

from app.neo4j_driver import get_student_graph

# Deliberate non-student namespace for the shared catalog.  get_student_graph
# sanitises this into a stable graph name; it is NOT a student email.
CATALOG_GRAPH_KEY = "nyu_course_catalog"


def get_catalog_graph():
    """The single shared graph that holds the public NYU course catalog."""
    return get_student_graph(CATALOG_GRAPH_KEY)
