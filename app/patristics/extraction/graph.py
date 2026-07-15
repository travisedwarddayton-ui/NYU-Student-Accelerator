"""Patristic concept-extraction graph builder.

Iteration 1 wiring (auditable by construction — the node list IS the audit trail):

    E0 select_batch -> E1 preprocess -> E2 candidate_concepts
       -> E11 write_back -> E12 audit -> END

Later iterations insert E3..E10 and E13 between E2 and E11 without touching E0/E12.
"""
from __future__ import annotations

from langgraph.graph import END, StateGraph

from .state import ExtractionState
from . import nodes


def build_graph():
    g = StateGraph(ExtractionState)
    g.add_node("E0_select", nodes.select_batch)
    g.add_node("E1_preprocess", nodes.preprocess)
    g.add_node("E2_candidates", nodes.candidate_concepts)
    g.add_node("E3_ground", nodes.ground_spans)
    g.add_node("E4_verify", nodes.verify_grounder)
    g.add_node("E5_canonicalize", nodes.canonicalize)
    g.add_node("E6_loci", nodes.assign_loci)
    g.add_node("E7_relations", nodes.extract_relations)
    g.add_node("E8_certainty", nodes.assign_certainty)
    g.add_node("E9_coverage", nodes.coverage_check)
    g.add_node("E10_ambiguity", nodes.ambiguity_gate)
    g.add_node("E11_write", nodes.write_back)
    g.add_node("E13_hitl", nodes.hitl_queue)
    g.add_node("E12_audit", nodes.audit)

    g.set_entry_point("E0_select")
    g.add_edge("E0_select", "E1_preprocess")
    g.add_edge("E1_preprocess", "E2_candidates")
    g.add_edge("E2_candidates", "E3_ground")
    g.add_edge("E3_ground", "E4_verify")
    g.add_edge("E4_verify", "E5_canonicalize")
    g.add_edge("E5_canonicalize", "E6_loci")
    g.add_edge("E6_loci", "E7_relations")
    g.add_edge("E7_relations", "E8_certainty")
    g.add_edge("E8_certainty", "E9_coverage")
    g.add_edge("E9_coverage", "E10_ambiguity")
    g.add_edge("E10_ambiguity", "E11_write")
    g.add_edge("E11_write", "E13_hitl")
    g.add_edge("E13_hitl", "E12_audit")
    g.add_edge("E12_audit", END)
    return g.compile()
