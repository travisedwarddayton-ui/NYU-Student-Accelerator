"""Compat shim: real Mongo client lives in app.mongo_driver after the FalkorDB migration.

Kept as a redirect so any stale `from app.mongo import ...` import surfaces as a clear
error pointing at the new module name.
"""

raise ImportError(
    "app.mongo is the historical (deleted-then-restored) module name. "
    "Use `from app.mongo_driver import get_students_collection, get_db, get_mongo_client` instead. "
    "See app/mongo_driver.py."
)
