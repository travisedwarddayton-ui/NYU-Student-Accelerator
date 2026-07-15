"""Grounding layer — configurable, multi-source retrieval for the Coach.

Everything the Coach grounds an answer in is a **Source** (app.grounding.sources):
the student's own coursework, or a shared corpus (Eastern Fathers, Western
Scholastics, and — as institutions are onboarded — Reformed/Lutheran/etc.).

Two dials compose, never in code branches:
  * the **institution** declares which sources are *available* (the ceiling) and
    which are on by default — app.grounding.institution;
  * the **student** checks/unchecks boxes to *enable* a subset — stored per
    student. Active grounding = available ∩ enabled.

The Coach LangGraph (app.api.coach_graph) reads the active set and fans retrieval
out over exactly those sources, so a Protestant student who unchecks the Orthodox
Fathers simply drops that pool from retrieval, generation, and citations.

See docs/engineering/institution_level_data_model.md.
"""
