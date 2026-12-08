"""AI damage score tab: run the platform's AI damage score API for many assessments at once and see the answers."""

from app.core.registry import Service

from .router import SERVICE_ID, router, search
from .settings import SETTINGS

SERVICE = Service(
    id=SERVICE_ID,
    title="AI Damage Score",
    description="Paste assessment uuids and call POST /api/ai_damage_score for all of them in parallel with your "
                "token. Shows scores, conditions, whether it was stored, comments and every damage (type, severity, "
                "part, car angle, area / sub_area).",
    icon="🧮",
    order=43,
    router=router,
    settings=SETTINGS,
    search=search,
)
