"""Homework — agentic Word-document co-creation.

A student opens an assignment tile, then chats with the doc agent to
build a real document.  The agent pulls from the student's coursework
(assignment chunks + sibling materials linked by shared concepts) and
synthesises every sentence — nothing on the page is templated.

Pieces:
  • doc_graph.py    — LangGraph (interpret → retrieve? → compose) that
                      turns one chat turn into an updated document.
  • retrieval.py    — coursework grounding (assignment- or course-scoped).
  • docx_export.py  — structured blocks → a real .docx via python-docx.

The block model is deliberately small so the editor, the live preview,
and the .docx export all render from one source of truth:

    {"id": str, "type": "heading"|"paragraph", "level": 1..3, "text": str}
"""
