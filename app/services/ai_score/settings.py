from app.core.registry import SettingField

DEFAULT_PLATFORM_DIR = "~/workspace/your-platform-repo/server"
DEFAULT_AICDB_BASE_URL = "http://127.0.0.1:8000/aicdb"
# Empty = derive from aicdb_base_url (<AICDB base>/imagesdata, exactly like the platform's downloader._presign_base).
DEFAULT_IMAGE_AICDB_BASE_URL = ""
# An earlier version shipped this as the default; a stored value equal to it is treated as "not set" (see router).
LEGACY_IMAGE_AICDB_BASE_URL = "http://127.0.0.1:8000/aicdb"

SETTINGS = (
    SettingField("platform_dir", "Platform server folder", DEFAULT_PLATFORM_DIR, "path",
                 "The platform's server/ folder (main.py, services/). The explainer runs there with its own python "
                 "and imports its scoring code read-only; nothing in it is changed.", "Platform"),
    SettingField("platform_python", "Platform python", "", "path",
                 "Empty = <platform folder>/venv/bin/python (venv\\Scripts\\python.exe on Windows).", "Platform"),
    SettingField("aicdb_base_url", "AICDB base URL", DEFAULT_AICDB_BASE_URL, "text",
                 "Includes the /aicdb prefix; the runner calls <base>/visionplatform/assessments/<uuid>/tag-analysis "
                 "with your token. Overrides AICDB_BASE_URL from the platform .env.", "AICDB"),
    SettingField("concurrency", "Assessments in parallel", 6, "int", "1-32 worker threads in the runner.", "Run"),
    SettingField("timeout_s", "Timeout per assessment (s)", 180, "int",
                 "A slower assessment is reported as 'timeout' (the others continue).", "Run"),
    SettingField("angle_labels_mode", "Car-angle labels: Mongo (read-only)", "platform", "text",
                 "platform = Mongo (read-only): the app-Mongo cache rows, else prod core.assessment_files — the same "
                 "rows as the endpoint, never saved back; any failure -> none. skip = no labels -> polygon-visibility "
                 "fallback.", "Run"),
    SettingField("load_images", "Load images", True, "bool",
                 "Download each assessment's images (presigned with your token) into this app's data folder "
                 "(git-ignored) for the image viewer. The token never reaches the browser.", "Images"),
    SettingField("image_aicdb_base_url", "Image presign AICDB base URL", DEFAULT_IMAGE_AICDB_BASE_URL, "text",
                 "Base URL used for GET <base>/imagesdata/<image_id>/presign_url with the same token. "
                 "Leave empty (recommended) to use the AICDB base URL above.", "Images"),
    SettingField("image_workers", "Image downloads in parallel", 16, "int",
                 "1-64 images at a time, one pool per run shared round-robin by every assessment (each gets its "
                 "first images early). Downloads start as soon as an assessment's image list is fetched, while it "
                 "is still being scored. Raise it when each image is slow but the line is not full.", "Images"),
    SettingField("image_chunks", "Chunks per image", 4, "int",
                 "1-16 parallel ranged requests per image (HTTP Range): a 1.3 MB image over a slow VPN arrives in "
                 "4 parts at once instead of one slow stream. 1 = one plain stream per image. Servers that ignore "
                 "Range simply send the whole image.", "Images"),
    SettingField("max_image_mb", "Max image size (MB)", 25, "int",
                 "1-200; a larger image is skipped ('too large').", "Images"),
    SettingField("image_timeout_s", "Max time per image (s)", 900, "int",
                 "30-7200. A download that stops receiving data fails after 30 s anyway; this only caps a slow "
                 "but moving transfer (large images over a VPN can take minutes).", "Images"),
    SettingField("images_wait_s", "Max time for all images (s)", 3600, "int",
                 "60-86400. After scoring, the run keeps going until every image is downloaded or this passes; "
                 "images appear in the viewer one by one meanwhile. Cancel the job to stop early.", "Images"),
)
