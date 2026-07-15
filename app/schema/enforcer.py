"""Schema Enforcer — the single gateway for all Neo4j writes.

NOTHING writes to Neo4j directly. Every write goes through StudentGraph.
This module defines the student tree structure and rejects any write that
would violate it.

Rules:
1. Every node (except shared refs) MUST connect to a Student via a defined relationship
2. Every node MUST have required properties validated by Pydantic
3. No node can be created without its parent relationship
4. No relationship can be created that isn't in the schema definition
5. shared ref nodes (University, Course, Department, Textbook) are the only exception

Usage:
    graph = StudentGraph(student_email="tseal3@wgu.edu")
    graph.create_email(subject="...", from_addr="...", ...)
    graph.create_deadline(title="...", due_date="...", ...)
    graph.create_alert(type="...", title="...", ...)
"""

import logging
from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)


# =============================================================================
# SCHEMA DEFINITION — the student tree
# =============================================================================

# Maps each node label to:
#   - relationship from Student
#   - required properties
#   - optional properties
#   - allowed child relationships

STUDENT_TREE_SCHEMA = {
    "EmailThread": {
        "parent_rel": "HAS_EMAIL",
        "required": ["subject", "student_email"],
        "optional": ["from_addr", "snippet", "date", "category", "embedding",
                      "gmail_id", "mined_at", "mining_version", "cluster_id",
                      "anomaly_score", "importance_score"],
        "children": {
            "EXTRACTED": ["Deadline", "ActionItem", "FinancialEvent", "GradeUpdate", "ScheduleChange"],
            "MENTIONS": ["Person", "Organization", "Date", "Money", "Location", "Topic", "Event", "Product"],
            "SIMILAR": ["EmailThread"],
            "IN_CLUSTER": ["TopicCluster"],
        },
    },
    "Contact": {
        "parent_rel": "HAS_CONTACT",
        "required": ["email"],
        "optional": ["domain", "pagerank"],
        "children": {
            "SENT": ["EmailThread"],
        },
    },
    "Deadline": {
        "parent_rel": "HAS_DEADLINE",
        "required": ["id", "student_email", "status"],
        "optional": ["title", "due_date", "course_code", "type", "confidence", "created_at"],
        "children": {
            "SUPERSEDES": ["Deadline"],
            "FOR_COURSE": ["Course"],
        },
    },
    "ActionItem": {
        "parent_rel": "HAS_ACTION",
        "required": ["id", "student_email", "status"],
        "optional": ["description", "type", "priority", "due_date", "completed", "confidence", "created_at"],
        "children": {
            "SUPERSEDES": ["ActionItem"],
        },
    },
    "FinancialEvent": {
        "parent_rel": "HAS_FINANCIAL",
        "required": ["id", "student_email", "status"],
        "optional": ["title", "type", "amount", "currency", "due_date", "action_required", "confidence", "created_at"],
        "children": {
            "SUPERSEDES": ["FinancialEvent"],
            "FOR_COURSE": ["Course"],
        },
    },
    "GradeUpdate": {
        "parent_rel": "HAS_GRADE",
        "required": ["id", "student_email", "status"],
        "optional": ["course_code", "assessment", "result", "score", "date", "confidence", "created_at"],
        "children": {
            "FOR_COURSE": ["Course"],
        },
    },
    "ScheduleChange": {
        "parent_rel": "HAS_SCHEDULE_CHANGE",
        "required": ["id", "student_email", "status"],
        "optional": ["description", "change_type", "old_value", "new_value",
                      "effective_date", "course_code", "confidence", "created_at"],
        "children": {
            "FOR_COURSE": ["Course"],
        },
    },
    "StudentAlert": {
        "parent_rel": "HAS_ALERT",
        "required": ["id", "student_email", "type", "priority", "status"],
        "optional": ["title", "body", "entity_type", "created_at", "seen_at", "dismissed_at"],
        "children": {
            "ABOUT": ["Deadline", "ActionItem", "FinancialEvent", "GradeUpdate",
                       "ScheduleChange", "EmailThread", "Contact"],
        },
    },
    "TopicCluster": {
        "parent_rel": "HAS_CLUSTER",
        "required": ["id", "student_email"],
        "optional": ["label", "email_count", "top_subjects", "centroid", "created_at", "updated_at"],
        "children": {},
    },
    "CalendarEvent": {
        "parent_rel": "HAS_EVENT",
        "required": ["student_email"],
        "optional": ["title", "start", "end", "location", "recurring", "embedding"],
        "children": {},
    },
    "MiningRun": {
        "parent_rel": "HAS_MINING_RUN",
        "required": ["id", "student_email"],
        "optional": ["started_at", "completed_at", "status", "emails_processed",
                      "entities_extracted", "alerts_generated", "mining_version",
                      "llm_tokens_used", "duration_seconds", "drift_detected", "drift_score"],
        "children": {},
    },
}

# Shared reference nodes — NOT per-student, no parent_rel required
SHARED_NODES = {"University", "Course", "Department", "Textbook",
                "Person", "Organization", "Date", "Money", "Location",
                "Topic", "Event", "Product", "WeeklyTopic", "CourseAssignment"}


class SchemaViolation(Exception):
    """Raised when a write would violate the student tree schema."""
    pass


# =============================================================================
# StudentGraph — the ONLY way to write student data to Neo4j
# =============================================================================

class StudentGraph:
    """Write gateway for a single student's graph. Enforces tree structure."""

    def __init__(self, student_email: str):
        self.email = student_email
        # Using FalkorDB per-student graphs
        self.graph = get_student_graph(student_email)

    def _validate_label(self, label: str):
        if label not in STUDENT_TREE_SCHEMA and label not in SHARED_NODES:
            raise SchemaViolation(f"Unknown node label: {label}. Not in schema.")

    def _validate_required(self, label: str, props: dict):
        schema = STUDENT_TREE_SCHEMA.get(label)
        if not schema:
            return  # shared node — no required fields enforced
        missing = [f for f in schema["required"] if f not in props or props[f] is None]
        if missing:
            raise SchemaViolation(f"{label} missing required properties: {missing}")

    def _validate_relationship(self, from_label: str, rel_type: str, to_label: str):
        """Check that this relationship is allowed in the schema."""
        # Student -> anything via parent_rel is always valid
        if from_label == "Student":
            expected_rels = {s["parent_rel"] for s in STUDENT_TREE_SCHEMA.values()}
            expected_rels.add("ATTENDS")
            expected_rels.add("ENROLLED_IN")
            if rel_type not in expected_rels:
                raise SchemaViolation(
                    f"Student cannot have relationship [{rel_type}]. "
                    f"Allowed: {expected_rels}"
                )
            return

        schema = STUDENT_TREE_SCHEMA.get(from_label)
        if not schema:
            return  # shared node — relationships not enforced

        allowed_children = schema.get("children", {})
        if rel_type not in allowed_children:
            raise SchemaViolation(
                f"{from_label} cannot have relationship [{rel_type}]. "
                f"Allowed: {list(allowed_children.keys())}"
            )

        allowed_targets = allowed_children[rel_type]
        if to_label not in allowed_targets:
            raise SchemaViolation(
                f"{from_label}-[{rel_type}]->{to_label} not allowed. "
                f"Allowed targets for [{rel_type}]: {allowed_targets}"
            )

    # ----- Node creation methods -----

    def create_node(self, label: str, props: dict, link_to_student: bool = True) -> None:
        """Create a node and link it to the Student. Validates schema first."""
        self._validate_label(label)

        if label in SHARED_NODES:
            link_to_student = False

        if link_to_student:
            props["student_email"] = self.email
            self._validate_required(label, props)

            schema = STUDENT_TREE_SCHEMA[label]
            parent_rel = schema["parent_rel"]

            # Build SET clause from props
            set_parts = ", ".join(f"n.{k} = ${k}" for k, v in props.items() if v is not None)

            # Using FalkorDB query API
            query = f"""
            MATCH (s:Student {{email: $email}})
            CREATE (n:{label})
            SET {set_parts}
            CREATE (s)-[:{parent_rel}]->(n)
            """
            self.graph.query(query, {"email": self.email, **{k: v for k, v in props.items() if v is not None}})
        else:
            # Shared node — no student link
            set_parts = ", ".join(f"n.{k} = ${k}" for k, v in props.items() if v is not None)
            merge_key = next(iter(props))  # Use first prop as merge key
            query = f"""
            MERGE (n:{label} {{{merge_key}: ${merge_key}}})
            SET {set_parts}
            """
            self.graph.query(query, {**{k: v for k, v in props.items() if v is not None}})

    def merge_node(self, label: str, merge_props: dict, set_props: dict = None,
                   link_to_student: bool = True) -> None:
        """Merge (upsert) a node. Creates Student link on first creation."""
        self._validate_label(label)

        all_props = {**merge_props, **(set_props or {})}

        if label in SHARED_NODES:
            link_to_student = False

        if link_to_student:
            all_props["student_email"] = self.email
            self._validate_required(label, all_props)

            schema = STUDENT_TREE_SCHEMA[label]
            parent_rel = schema["parent_rel"]

            merge_clause = ", ".join(f"{k}: ${k}" for k in merge_props)
            set_clause = ""
            if set_props:
                set_clause = "SET " + ", ".join(f"n.{k} = ${k}" for k, v in set_props.items() if v is not None)

            # Using FalkorDB query API
            query = f"""
            MATCH (s:Student {{email: $email}})
            MERGE (n:{label} {{{merge_clause}}})
            {set_clause}
            MERGE (s)-[:{parent_rel}]->(n)
            """
            self.graph.query(query, {"email": self.email, **{k: v for k, v in all_props.items() if v is not None}})
        else:
            merge_clause = ", ".join(f"{k}: ${k}" for k in merge_props)
            set_clause = ""
            if set_props:
                set_clause = "ON CREATE SET " + ", ".join(f"n.{k} = ${k}" for k, v in set_props.items() if v is not None)

            # Using FalkorDB query API
            query = f"MERGE (n:{label} {{{merge_clause}}}) {set_clause}"
            self.graph.query(query, {**{k: v for k, v in all_props.items() if v is not None}})

    def create_relationship(self, from_label: str, from_match: dict,
                            rel_type: str, to_label: str, to_match: dict,
                            rel_props: dict = None) -> None:
        """Create a relationship between two nodes. Validates against schema."""
        self._validate_relationship(from_label, rel_type, to_label)

        from_clause = ", ".join(f"{k}: ${k}" for k in from_match)
        to_clause = ", ".join(f"t_{k}: $t_{k}" for k in to_match)
        to_params = {f"t_{k}": v for k, v in to_match.items()}

        rel_set = ""
        if rel_props:
            rel_set = " SET " + ", ".join(f"r.{k} = $r_{k}" for k in rel_props)
            to_params.update({f"r_{k}": v for k, v in rel_props.items()})

        # Ensure from_node belongs to this student (if not shared)
        student_filter = ""
        if from_label not in SHARED_NODES:
            student_filter = f" AND a.student_email = $email"

        # Using FalkorDB query API
        query = f"""
        MATCH (a:{from_label} {{{from_clause}}}){student_filter.replace('$email', "'" + self.email + "'")}
        MATCH (b:{to_label} {{{to_clause.replace('t_', '')}}})
        MERGE (a)-[r:{rel_type}]->(b)
        {rel_set}
        """
        # Fix the replacement logic
        final_query = query.replace(to_clause.replace('t_', ''), to_clause)
        self.graph.query(final_query, {**from_match, **to_params})

    # ----- Convenience methods for common operations -----

    def create_email(self, subject: str, from_addr: str = None, snippet: str = None,
                     date: str = None, category: str = None, embedding: list = None,
                     gmail_id: str = None) -> None:
        """Create an EmailThread node linked to this student."""
        self.merge_node(
            "EmailThread",
            merge_props={"subject": subject, "date": date, "student_email": self.email},
            set_props={"from_addr": from_addr, "snippet": snippet,
                       "category": category, "embedding": embedding, "gmail_id": gmail_id},
        )

    def create_deadline(self, id: str, title: str, status: str = "active",
                        due_date: str = None, course_code: str = None,
                        type: str = "other", confidence: float = 0.8) -> None:
        """Create a Deadline node linked to this student."""
        self.merge_node(
            "Deadline",
            merge_props={"id": id},
            set_props={"title": title, "status": status, "due_date": due_date,
                        "course_code": course_code, "type": type, "confidence": confidence,
                        "student_email": self.email,
                        "created_at": datetime.now(timezone.utc).isoformat()},
        )

    def create_action_item(self, id: str, description: str, status: str = "active",
                           type: str = "other", priority: str = "normal",
                           due_date: str = None, confidence: float = 0.8) -> None:
        """Create an ActionItem node linked to this student."""
        self.merge_node(
            "ActionItem",
            merge_props={"id": id},
            set_props={"description": description, "status": status, "type": type,
                        "priority": priority, "due_date": due_date, "completed": False,
                        "confidence": confidence, "student_email": self.email,
                        "created_at": datetime.now(timezone.utc).isoformat()},
        )

    def create_financial_event(self, id: str, title: str, type: str,
                               status: str = "active", amount: float = None,
                               due_date: str = None, action_required: bool = False,
                               confidence: float = 0.8) -> None:
        """Create a FinancialEvent node linked to this student."""
        self.merge_node(
            "FinancialEvent",
            merge_props={"id": id},
            set_props={"title": title, "type": type, "status": status,
                        "amount": amount, "currency": "USD", "due_date": due_date,
                        "action_required": action_required, "confidence": confidence,
                        "student_email": self.email,
                        "created_at": datetime.now(timezone.utc).isoformat()},
        )

    def create_alert(self, id: str, type: str, title: str, body: str,
                     priority: str, entity_type: str, status: str = "new") -> None:
        """Create a StudentAlert node linked to this student."""
        self.merge_node(
            "StudentAlert",
            merge_props={"id": id},
            set_props={"type": type, "title": title, "body": body,
                        "priority": priority, "status": status,
                        "entity_type": entity_type, "student_email": self.email,
                        "created_at": datetime.now(timezone.utc).isoformat()},
        )

    def create_contact(self, email: str, domain: str = None) -> None:
        """Create a Contact node linked to this student."""
        if not domain and "@" in email:
            domain = email.split("@")[-1]
        self.merge_node(
            "Contact",
            merge_props={"email": email},
            set_props={"domain": domain},
        )

    # ----- Audit -----

    def audit(self) -> dict:
        """Check for orphaned nodes or schema violations. Returns report."""
        # Using FalkorDB query API
        query = """
        MATCH (s:Student {email: $email})-[r]->()
        RETURN type(r) AS rel, count(r) AS cnt
        ORDER BY cnt DESC
        """
        result = self.graph.query(query, {"email": self.email})
        tree = {r[0]: r[1] for r in result.result_set}

        # Find orphans
        query = """
        MATCH (n)
        WHERE n.student_email = $email
          AND NOT (n:Student)
          AND NOT EXISTS {{ (s:Student {{email: $email}}})-[*1..2]->(n) }}
        RETURN labels(n)[0] AS label, count(n) AS cnt
        """
        result = self.graph.query(query, {"email": self.email})
        orphans = {r[0]: r[1] for r in result.result_set}

        # Validate all relationships are in schema
        query = """
        MATCH (s:Student {email: $email})-[r]->(n)
        WITH type(r) AS rel, labels(n)[0] AS target
        RETURN DISTINCT rel, target
        """
        result = self.graph.query(query, {"email": self.email})
        relationships = [(r[0], r[1]) for r in result.result_set]

        violations = []
        expected_rels = {s["parent_rel"] for s in STUDENT_TREE_SCHEMA.values()}
        expected_rels.update({"ATTENDS", "ENROLLED_IN"})
        for rel, target in relationships:
            if rel not in expected_rels:
                violations.append(f"Unexpected Student-[{rel}]->{target}")

        return {
            "student": self.email,
            "tree": tree,
            "orphans": orphans,
            "violations": violations,
            "healthy": len(orphans) == 0 and len(violations) == 0,
        }


def get_schema_definition() -> dict:
    """Return the full schema definition for documentation/tooling."""
    return {
        "student_tree": STUDENT_TREE_SCHEMA,
        "shared_nodes": list(SHARED_NODES),
    }
