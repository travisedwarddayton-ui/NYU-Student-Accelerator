"""Build first-level DAGs from syllabus data in Neo4j.

DAG layers:
1. Department → Course (OFFERED_BY)
2. Course → Course (REQUIRES — prerequisite chains)
3. Course → Topic (COVERS — what each course teaches)
4. Topic → Topic (BUILDS_ON — inferred from prerequisite + topic overlap)

The BUILDS_ON relationships are the most valuable — they show how concepts
flow through the curriculum. E.g., "data structures" BUILDS_ON "programming fundamentals"
because CSCI-UA 102 (which COVERS "data structures") REQUIRES CSCI-UA 101
(which COVERS "programming fundamentals").

Run: python -m app.syllabus.dag_builder
"""

import logging

from app.syllabus.catalog_graph import get_catalog_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)



def build_prerequisite_dag() -> dict:
    """Build and verify the prerequisite DAG. Returns stats."""
    stats = {}

    # Count existing nodes
    for label in ["Course", "Department", "Topic", "Textbook", "WeeklyTopic", "CourseAssignment"]:
        graph = get_catalog_graph()
        result = graph.query(
            f"MATCH (n:{label}) RETURN count(n) AS c"
        )
        stats[label] = result.result_set[0][0]

    # Count relationships
    for rel in ["REQUIRES", "COVERS", "IN_DEPARTMENT", "OFFERED_BY", "HAS_WEEK", "HAS_ASSIGNMENT", "USES_TEXTBOOK"]:
        graph = get_catalog_graph()
        result = graph.query(
            f"MATCH ()-[r:{rel}]->() RETURN count(r) AS c"
        )
        stats[f"rel_{rel}"] = result.result_set[0][0]

    # Build BUILDS_ON: if Course A REQUIRES Course B,
    # and A COVERS topic X, and B COVERS topic Y,
    # then X BUILDS_ON Y
    graph = get_catalog_graph()
    result = graph.query(
        """
        MATCH (a:Course)-[:REQUIRES]->(b:Course)
        MATCH (a)-[:COVERS]->(topicA:Topic)
        MATCH (b)-[:COVERS]->(topicB:Topic)
        WHERE topicA <> topicB
        MERGE (topicA)-[:BUILDS_ON]->(topicB)
        RETURN count(*) AS edges_created
        """
    )
    stats["builds_on_edges"] = result.result_set[0][0]

    # Find root courses (no prerequisites)
    graph = get_catalog_graph()
    result = graph.query(
        """
        MATCH (c:Course)
        WHERE NOT (c)-[:REQUIRES]->()
        AND c.university = 'nyu.edu'
        RETURN count(c) AS root_courses
        """
    )
    stats["root_courses"] = result.result_set[0][0]

    # Find terminal courses (nothing requires them)
    graph = get_catalog_graph()
    result = graph.query(
        """
        MATCH (c:Course)
        WHERE NOT ()-[:REQUIRES]->(c)
        AND c.university = 'nyu.edu'
        RETURN count(c) AS terminal_courses
        """
    )
    stats["terminal_courses"] = result.result_set[0][0]

    # Find longest prerequisite chain
    graph = get_catalog_graph()
    result = graph.query(
        """
        MATCH path = (c:Course)-[:REQUIRES*]->(root:Course)
        WHERE NOT (root)-[:REQUIRES]->()
        AND c.university = 'nyu.edu'
        RETURN c.code AS course, length(path) AS chain_length
        ORDER BY chain_length DESC
        LIMIT 5
        """
    )
    stats["longest_chains"] = [
        {"course": r[0], "depth": r[1]}
        for r in result.result_set
    ]

    logger.info(f"DAG stats: {stats}")
    return stats



def get_prerequisite_tree(course_code: str) -> dict:
    """Get the full prerequisite tree for a course (recursive)."""
    graph = get_catalog_graph()
    
    result = graph.query(
        """
        MATCH path = (c:Course {code: $code})-[:REQUIRES*0..10]->(prereq:Course)
        WITH nodes(path) AS chain
        UNWIND chain AS node
        WITH DISTINCT node
        OPTIONAL MATCH (node)-[:REQUIRES]->(req:Course)
        RETURN node.code AS code, node.title AS title,
               collect(req.code) AS requires
        """,
        {"code": course_code},
    )

    tree = {}
    for row in result.result_set:
        tree[row[0]] = {
            "title": row[1],
            "requires": row[2],
        }

    return tree



def get_topic_dag(department_code: str = None) -> dict:
    """Get the topic dependency DAG, optionally filtered by department."""
    graph = get_catalog_graph()
    
    where = ""
    params = {}
    if department_code:
        where = "WHERE c.department_code = $dept"
        params["dept"] = department_code

    # Topics and their dependencies
    result = graph.query(f"""
        MATCH (c:Course)-[:COVERS]->(t:Topic)
        {where}
        WITH t, collect(DISTINCT c.code) AS courses
        OPTIONAL MATCH (t)-[:BUILDS_ON]->(dep:Topic)
        RETURN t.name AS topic, courses,
               collect(DISTINCT dep.name) AS depends_on
        ORDER BY size(courses) DESC
        """, {**params})

    topics = []
    for row in result.result_set:
        topics.append({
            "topic": row[0],
            "courses": row[1],
            "depends_on": row[2],
        })

    return {"topics": topics, "count": len(topics)}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    stats = build_prerequisite_dag()
    print(f"\nDAG Statistics:")
    for k, v in stats.items():
        print(f"  {k}: {v}")
