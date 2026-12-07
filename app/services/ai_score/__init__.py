"""AI Damage Score Explainer tab: why did the platform's AI damage score keep or drop each damage?"""

from app.core.registry import Service

from .router import SERVICE_ID, router, search
from .settings import SETTINGS

SERVICE = Service(
    id=SERVICE_ID,
    title="AI Damage Score Explainer",
    description="Runs the platform's AI damage scoring path (as POST /api/ai_damage_score) read-only for many "
                "assessments in parallel with your AICDB token, and shows which damage each filter rule removed. "
                "Nothing is written to any database.",
    icon="🧮",
    order=43,
    router=router,
    settings=SETTINGS,
    search=search,
)
