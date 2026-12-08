"""Settings of the AI damage score tab (⚙ Settings drawer). Defaults are local URLs only."""

from app.core.registry import SettingField

DEFAULT_SCORE_API_BASE_URL = "http://localhost:8001/au"
DEFAULT_AICDB_BASE_URL = "http://127.0.0.1:8000/aicdb"
DEFAULT_PLATFORM_DIR = "~/workspace/your-platform-repo/server"
TAG_VALUES = ("both", "exterior", "interior")

SETTINGS = (
    SettingField("score_api_base_url", "Score API base URL", DEFAULT_SCORE_API_BASE_URL, "text",
                 "The platform server that serves the AI damage score. Each assessment calls "
                 "POST <base>/api/ai_damage_score/<uuid>?breakdown=… — that endpoint fetches everything it needs "
                 "(AICDB, car angles), scores, and stores the result in its MongoDB itself.", "Score API"),
    SettingField("breakdown", "Breakdown", False, "bool",
                 "Ask the API for the per-damage deduction rows (priority, deduction, suppressed). Response only; "
                 "the API never stores them.", "Score API"),
    SettingField("tag_value", "Scope", "both", "text",
                 "both | exterior | interior. Only 'both' is stored by the API — a single scope is a preview.",
                 "Score API"),
    SettingField("concurrency", "Assessments in parallel", 8, "int", "1-32 API calls at the same time.", "Score API"),
    SettingField("timeout_s", "Timeout per assessment (s)", 300, "int", "10-3600.", "Score API"),
    SettingField("explain", "Explain rules", True, "bool",
                 "Also run the read-only rule explainer for the same assessments (the platform's own scoring code "
                 "in its venv, with your AICDB token; it never writes anywhere): every damage gets the step + rule "
                 "that removed it, or 'kept but not deducted', plus the funnel and rule chart.", "Explain"),
    SettingField("platform_dir", "Platform server folder", DEFAULT_PLATFORM_DIR, "path",
                 "The platform's server/ folder (main.py, services/). Only read and imported by the explainer.",
                 "Explain"),
    SettingField("platform_python", "Platform python", "", "path",
                 "Empty = <platform folder>/venv/bin/python (venv\\Scripts\\python.exe on Windows).", "Explain"),
    SettingField("angle_labels_mode", "Explainer car angles", "platform", "text",
                 "platform = the same Mongo rows as the platform (read-only, never saved back); skip = none.",
                 "Explain"),
    SettingField("load_images", "Load images", True, "bool",
                 "For the image viewer: after each answer, fetch the assessment's images, car parts and raw "
                 "detections from AICDB with the same token, and download the images into this app's data folder "
                 "(git-ignored). Detections the score API did not keep show as 'removed'.", "Images"),
    SettingField("aicdb_base_url", "AICDB base URL", DEFAULT_AICDB_BASE_URL, "text",
                 "Includes the /aicdb prefix: <base>/visionplatform/assessments/<uuid>/tag-analysis and "
                 "<base>/imagesdata/<image_id>/presign_url.", "Images"),
    SettingField("image_workers", "Image downloads in parallel", 16, "int", "1-64, shared by the whole run.",
                 "Images"),
    SettingField("max_image_mb", "Max image size (MB)", 25, "int", "1-200; a larger image is skipped.", "Images"),
)
