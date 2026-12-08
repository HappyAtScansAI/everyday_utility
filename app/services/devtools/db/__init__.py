"""🗄️ Database console for Dev Tools: MongoDB + PostgreSQL connections, query, explain, schema, export, history.

Routes live in router.py under /api/devtools/db. Postgres runs through the psql CLI, MongoDB through pymongo
(imported lazily). See router.py for the safety model.
"""

from .router import router

__all__ = ["router"]
