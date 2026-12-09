import os

from anyio import Path

from updater.model import SekaiServerRegion

# Proxy for fetching restricted content
PROXY_URL = None

# Server region
REGION = SekaiServerRegion.JP

# Single entry point processing mode. CLI --mode overrides this at runtime.
UPDATER_MODE = "assets"
# Optional additional export for bundles containing 3D scene meshes.
ENABLE_MODEL3D_FBX_EXPORT = False
# Durable model3d manifest/index publication is separately opt-in. Targets may
# be fixed OpenDAL "fs" roots or explicit `model3d-rclone` targets with a human
# S3 physical-namespace attestation and a pinned binary/config digest binding.
# An rclone alias is never treated as physical identity. In this mode every
# normal legacy output, manifest and index uses the same pinned target binding;
# generic `base`/`program`/`args` rclone targets fail closed.
ENABLE_MODEL3D_PUBLICATION = False
# Operator attestations required before any model3d publication or recovery.
MODEL3D_PUBLICATION_AUTHORIZED = False
MODEL3D_SINGLE_WRITER_CONFIRMED = False
# These directories are never created by the updater. The state file's parent
# must already exist; MODEL3D_STAGING_ROOT must already exist with mode 0700,
# be owned by this user, and have its parent entry durably synced by its owner.
MODEL3D_STATE_PATH = None  # Example: Path("/absolute/private/state/model3d.json")
MODEL3D_STAGING_ROOT = None  # Example: Path("/absolute/private/staging")
# Required only when MODEL3D_STATE_PATH does not exist. Supply the complete
# operator-verified historical inventory and provenance; no empty baseline is
# inferred. Shape: {"trusted": True, "source": {...}, "inventory": {...}}.
MODEL3D_BOOTSTRAP = None
# Normally None. If the durable `.<MODEL3D_STATE_PATH.name>.rclone-dirty.json`
# sidecar exists after an interrupted rclone write, automatic recovery is
# disabled. An operator must inspect that private marker, verify every listed
# orphan rclone process has stopped and reconcile the remote state, then provide this exact
# one-run confirmation. The updater consumes it before any retry and retains an
# append-only private acknowledgement record; do not set either boolean by
# default.
MODEL3D_RCLONE_RECOVERY_CONFIRMATION = None

# Game Unity version (a released version such as 2022.3.21f1). Bundles strip their
# engine version, so extraction reads object layouts from this value.
UNITY_VERSION = "2022.3.21f1"
# User agent for requests, replace with the correct user agent if needed
USER_AGENT = None
# HTTP request timeout in seconds; set to 0 or None to disable
REQUEST_TIMEOUT = 180
# Maximum lifetime of one ffmpeg/vgmstream subprocess or upload command.
# On timeout, the process receives SIGTERM and has 2 seconds to exit before SIGKILL.
EXTERNAL_PROCESS_TIMEOUT = 300
# Number of download retry attempts on timeout or connection errors
DOWNLOAD_MAX_RETRIES = 3
# Retry delay uses capped exponential full jitter: random delay in [0, cap].
# Numeric Retry-After hints for HTTP 429/503 take precedence, are capped at the
# maximum, and are themselves used as the full-jitter upper bound.
DOWNLOAD_RETRY_BASE_DELAY = 1.0
DOWNLOAD_RETRY_MAX_DELAY = 30.0
# Minimum free bytes to keep on the download filesystem before starting a new download
MIN_FREE_DISK_BYTES = 1024 * 1024 * 1024
# How often blocked downloads recheck free disk space
DOWNLOAD_DISK_SPACE_CHECK_INTERVAL = 5

# Concurrency settings, default to the number of CPU cores
MAX_CONCURRENCY = os.cpu_count() or 1
# Pipeline stage concurrency. Defaults preserve the previous MAX_CONCURRENCY behavior
# for download/extract while upload uses one bundle-level worker.
MAX_CONCURRENCY_DOWNLOADS = MAX_CONCURRENCY
MAX_CONCURRENCY_EXTRACTS = MAX_CONCURRENCY
# Executor for bundle extraction: "process" (default) or "thread".
# unity-rs 0.5+, cridecoder 0.3.5+ and PIL release the GIL during their heavy
# work, so "thread" matches process throughput while sharing one interpreter
# (saving one Python process per extract worker). "process" additionally
# isolates a native decoder crash to a single worker.
EXTRACT_EXECUTOR = "process"
MAX_CONCURRENCY_UPLOAD_STAGE = 1
# Maximum queued artifacts between stages.
PIPELINE_STAGE_QUEUE_SIZE = MAX_CONCURRENCY
# Maximum number of audio files processed concurrently
MAX_CONCURRENT_AUDIO_FILES = MAX_CONCURRENCY
# Maximum number of concurrent HCA decode tasks
MAX_CONCURRENCY_HCA_DECODES = MAX_CONCURRENCY
# Maximum number of concurrent audio encoder tasks (mp3/flac)
MAX_CONCURRENCY_AUDIO_ENCODERS = MAX_CONCURRENCY
# Legacy combined audio concurrency fallback used when the new knobs are unset
MAX_CONCURRENCY_AUDIO_TRANSCODES = MAX_CONCURRENCY
# HCA decoder backend: "auto" prefers cridecoder, falls back to vgmstream-cli;
# "python" is kept as a legacy alias for cridecoder.
HCA_DECODE_BACKEND = "auto"
# Maximum number of concurrent video transcodes, defaults to half the CPU cores
MAX_CONCURRENCY_VIDEO_TRANSCODES = max(1, (os.cpu_count() or 1) // 2)
# Maximum number of concurrent cridecoder USM demux tasks
MAX_CONCURRENCY_USM_DEMUXES = MAX_CONCURRENCY_VIDEO_TRANSCODES
# USMs up to this size are demuxed fully in memory during extraction (skipping
# the merged .usm intermediate on disk); larger movies stream through disk.
USM_IN_MEMORY_MAX_BYTES = 64 * 1024 * 1024
# Maximum number of concurrent uploads
MAX_CONCURRENCY_UPLOADS = 10

# Extraction profiling (extraction-worker roadmap Phase 0, see
# docs/EXTRACTION_PROFILING.md). Aggregate extraction metrics are always logged;
# EXTRACTION_PROFILING=True additionally writes a JSON-lines profile with one
# record per bundle plus a run summary. Profiling is advisory and never changes
# extraction behavior.
EXTRACTION_PROFILING = False
# Explicit output path for the JSON-lines profile. Defaults to
# extraction-profile-<pipeline_id>.jsonl next to ASSET_LOCAL_EXTRACTED_DIR, or
# in the working directory when no local extracted dir is configured.
EXTRACTION_PROFILE_PATH = None
# Optional Prometheus textfile metrics path (extraction-worker roadmap Phase 5).
# After each pipeline run, a .prom-format snapshot (extraction totals by cost
# class, failures, worker utilisation, queue depth, media saturation) is
# written here for a Prometheus textfile collector. None disables the export;
# write failures degrade to a warning and never affect extraction.
PROMETHEUS_METRICS_PATH = None

# Adaptive extraction scheduling (extraction-worker roadmap Phase 2).
# "fixed" (default) keeps the homogeneous extract stage unchanged; "adaptive"
# routes extraction through the admission scheduler in
# updater/pipeline/scheduler.py. Enablement, canary comparison, rollback, and
# tuning are documented in docs/EXTRACTION_SCHEDULER_ROLLOUT.md.
EXTRACT_SCHEDULER_MODE = "fixed"
# Upper bound on extract workers in adaptive mode (still capped by
# MAX_CONCURRENCY_EXTRACTS). None keeps the fixed-stage width.
EXTRACT_MAX_WORKERS = None
# Concurrent media-classified extraction slots in adaptive mode; light and
# unclassified bundles always keep at least one slot. None defaults to half
# the adaptive worker count (at least one).
EXTRACT_ADAPTIVE_MEDIA_SLOTS = None
# Advisory regex hints matched against bundleName to classify bundles as
# media-heavy for adaptive scheduling. Unclassified bundles stay light, so a
# burst of heavy bundles cannot consume every extraction slot. Populate these
# from extraction-profiling data (docs/EXTRACTION_PROFILING.md).
# Example: [r"^songs/", r"^movie/"]
EXTRACT_MEDIA_BUNDLE_HINTS = None

# Independent extract process-pool budgets (extraction-worker roadmap Phase 3).
# In adaptive mode, media-classified bundles extract on the media pool while
# light and unclassified bundles use the core pool, so heavy Unity extraction
# cannot evict light work and vice versa. The fixed scheduler mode and
# standalone extraction always use the core pool. None keeps each pool at the
# legacy MAX_CONCURRENCY_EXTRACTS width.
#
# Resource model when adaptive mode is enabled (all knobs sanitize to >= 1):
# - CPU: at most EXTRACT_CORE_CONCURRENCY + EXTRACT_MEDIA_CONCURRENCY extract
#   workers run at once, on top of the audio/video budgets above
#   (MAX_CONCURRENCY_HCA_DECODES, MAX_CONCURRENCY_AUDIO_ENCODERS,
#   MAX_CONCURRENCY_VIDEO_TRANSCODES, MAX_CONCURRENCY_USM_DEMUXES).
# - Memory: extract worker count x per-bundle working set; PIPELINE_STAGE_QUEUE_SIZE
#   bounds how many downloaded bundles wait for extraction.
# - Temporary disk: each pending or extracting artifact holds one bundle file
#   plus its staging directory, bounded by the scheduler queue capacity
#   (PIPELINE_STAGE_QUEUE_SIZE); downloads additionally respect
#   MIN_FREE_DISK_BYTES via the download disk-space gate.
EXTRACT_CORE_CONCURRENCY = None
EXTRACT_MEDIA_CONCURRENCY = None

# Streaming Live GLB preprocessing (GLB roadmap Phase 0, #34). All flags are
# disabled by default: the default configuration schedules no GLB work and the
# standard per-Bundle pipeline is byte-for-byte unchanged. Enabling a later
# GLB phase flag requires the earlier phases and the master flag, and fails
# fast with a configuration error otherwise (see
# docs/STREAMING_LIVE_GLB_ROADMAP.md for the phase order).
ENABLE_STREAMING_LIVE_GLB_PREPROCESSING = False
ENABLE_EXTRACTION_PLANS = False
ENABLE_MULTIBUNDLE_COLLECTIONS = False
ENABLE_STATIC_GLB_EXPORT = False
ENABLE_GLB_MATERIALS = False
ENABLE_GLB_ANIMATIONS = False
ENABLE_TIMELINE_MANIFEST = False
# Diagnostics-only escape hatch for incomplete GLB plans; incomplete output is
# marked non-publishable.
ALLOW_INCOMPLETE_EXTRACTION = False
# Optional path for the GLB plan-to-Bundle association document (Phase 2).
# Persisted separately from Bundle cache metadata so cache invalidation cannot
# destroy logical package identity; written atomically after plan validation.
# None keeps associations in memory for the run only.
STREAMING_LIVE_PLAN_CACHE_PATH = None

# Texture export formats. Use ("png",), ("webp",), or ("png", "webp").
TEXTURE_OUTPUT_FORMATS = ("png", "webp")
# libwebp effort (0-6) for lossy WebP texture output. 2 encodes ~2x faster than
# the old default (4) at nearly identical size; 0 is ~3x faster but ~35% larger.
TEXTURE_WEBP_METHOD = 2
# PNG encoder profile used by the native unity-rs encoder: "fast" (default,
# ~9x faster than PIL at ~9% larger output), "default", "best", or an explicit
# zlib level 0-9 (unity-rs 0.5+).
TEXTURE_PNG_COMPRESSION = "fast"

# Crypto settings
# Replace these with the game's AES material. AES keys must be 16, 24, or 32
# bytes and the CBC IV must be exactly 16 bytes.
AES_KEY = b"0123456789012345"
AES_IV = b"0123456789012345"

# JSON URL for fetching game version information, can be set to a specific version json manually
GAME_VERSION_JSON_URL = None
# URL for fetching game cookies
GAME_COOKIE_URL = None
# URL for fetching in-game version information
GAME_VERSION_URL = None
# URL for fetching assetver (nuverse servers)
ASSET_VER_URL = None
# Optional pin for the {appVersion} URL component (nuverse servers). Leave None so
# the newest X.Y.0 CDN stream published at or below the live appVersion is used
# (patch releases share the X.Y.0 stream); a stale pin silently freezes the region
# on an old stream.
APP_VERSION_OVERRIDE = None
# URL for fetching asset bundle info
ASSET_BUNDLE_INFO_URL = None
# URL for downloading asset bundle
ASSET_BUNDLE_URL = None

# Cache information for downloading
DL_LIST_CACHE_PATH = Path("cache", "jp", "json", "dl_list.json")
ASSET_BUNDLE_INFO_CACHE_PATH = Path("cache", "jp", "json", "asset_bundle_info.json")
GAME_VERSION_JSON_CACHE_PATH = Path("cache", "jp", "json", "version.json")

# Download filters, these are regex patterns matched against the bundle name
DL_INCLUDE_LIST = None  # Example: [r"^music/.*"]
DL_EXCLUDE_LIST = None  # Example: [r"^live_pv/.*"]
# Sorting download list by priority
DL_PRIORITY_LIST = None  # Example: [r"^music/.*", r"^character/member.*"]

# For non-JP regions, automatically keep only song IDs absent from JP master
# data, including those songs' audio versions, jackets, and scores. Shared songs
# remain excluded even when their vocal bundles or credited singers differ.
# JP and non-music assets keep their existing filter behavior. This additional
# scope still respects DL_INCLUDE_LIST/DL_EXCLUDE_LIST: replace per-song includes
# with r"^music/" once, keeping any unrelated include patterns you already use.
# Master-data errors stop the run; they never fall back to downloading all music.
# See docs/REGIONAL_MUSIC_SELECTION.md for scope, evidence, and limitations.
ENABLE_REGION_EXCLUSIVE_MUSIC = False

# Local asset directories
ASSET_LOCAL_EXTRACTED_DIR = None  # Example: Path("cache", "jp", "extracted")
ASSET_LOCAL_BUNDLE_CACHE_DIR = None  # Example: Path("cache", "jp", "bundle")
# Live2D bundles use this separate cache root. If None, they use a run-scoped
# temporary cache that lasts through Live2D post-processing and upload only.
LIVE2D_BUNDLE_CACHE_DIR = None  # Example: Path("cache", "jp", "live2d-bundle")

# Asset remote storage settings. Each target's type controls which pipeline
# uploads to it: normal assets, legacy Live2D output, associated Live2D viewer
# assets, or charts.
#
# A "live2d-associated" target publishes only the latest public viewer assets
# below the temporary standalone live2d-associated/v1/ namespace: model_list.json,
# model/, motion/, and facial/ (selected paths may be nested). Its standalone,
# new-pipeline model_list.json is legacy-shaped, adds resolved motion-set file
# paths and clip filenames, and is uploaded after the assets as the ready marker.
# Detailed association index data, evidence, rule codes, diagnostics, checksums,
# source rows, and bundle metadata are only the latest local audit data; they are
# never uploaded and are not used by the viewer. The active pipeline has no
# candidates, history, current.json, candidate.json, rollout state, pointers,
# rollback history, or remote revision history, locally or remotely.
# This namespace is renamed to live2d when legacy retires; legacy output remains
# untouched while both namespaces coexist.
#
# Two backends are supported for "normal" targets:
# - subprocess (default): spawns `program` with `args`, replacing "src"/"dst".
#   The rclone `["copy", "src", "dst"]` template is automatically batched into
#   one process per artifact via --files-from-raw.
# - opendal: uploads in-process through Apache OpenDAL (no subprocess, no
#   external binary). `scheme` names the service ("s3", "fs", "azblob", ...),
#   `options` carries its string-valued configuration, and the optional
#   `prefix` is prepended to every object key. Example:
#   {
#       "type": "normal",
#       "backend": "opendal",
#       "scheme": "s3",
#       "prefix": "",
#       "options": {
#           "bucket": "example-assets",
#           "endpoint": "https://s3.example.com",
#           "region": "auto",
#           "access_key_id": os.environ.get("STORAGE_ACCESS_KEY_ID", ""),
#           "secret_access_key": os.environ.get("STORAGE_SECRET_ACCESS_KEY", ""),
#       },
#   },
ASSET_REMOTE_STORAGE = [
    {
        "type": "normal",
        "base": "remote:example-assets/",
        "program": "rclone",
        "args": ["copy", "src", "dst"],
    },
]

# For ENABLE_MODEL3D_PUBLICATION=True with rclone, replace the generic entry
# above with this reviewed shape (use the actual owner-verified endpoint/bucket
# and local hashes; credentials stay only in the owner-only config file):
# ASSET_REMOTE_STORAGE = [
#     {
#         "type": "normal",
#         "backend": "model3d-rclone",
#         "attestation": {
#             "authority": "s3.example.invalid",
#             "container": "example-assets",
#             "prefix": "sekai-assets",
#             "backend": "s3",
#             "attested_by": "operator-name",
#             "owner_attested": True,
#         },
#         "binding": {
#             "binary": "/absolute/trusted/bin/rclone",
#             "binary_sha256": "<64 lowercase hex chars>",
#             "config": "/absolute/private/rclone.conf",
#             "config_sha256": "<64 lowercase hex chars>",
#             "temp_root": "/absolute/private/rclone-temp",
#             "remote_name": "sekai_assets",
#             "remote_base": "sekai_assets:example-assets/sekai-assets",
#             "timeout_seconds": 60,
#         },
#     },
# ]
# The config file must contain only the selected direct S3 remote and the
# reviewed static-credential option allowlist. These local checks do not verify
# provider semantics or online write permissions. Production use remains
# blocked until complete trusted history/bootstrap and bundle completeness are
# independently established.

# Optional post-processing in the default assets mode. Explicit --mode
# live2d/live2d-associated/charts always runs its corresponding post-processor.
# Deprecated: the legacy flag and live2d/model_list.json output remain available
# for compatibility. The associated pipeline generates its own model_list.json
# under live2d-associated/v1/; the legacy live2d/ output remains untouched while
# both namespaces coexist.
ENABLE_LIVE2D_POSTPROCESS = False
ENABLE_LIVE2D_ASSOCIATED_PIPELINE = False
ENABLE_CHARTS_POSTPROCESS = False
# Optional path to a pre-built, validated Live2DIndex JSON document for the
# latest local audit data. If neither this nor an explicit selection manifest
# is set, associated mode discovers selections from current Bundle metadata.
LIVE2D_ASSOCIATION_INDEX_PATH = None
# Optional path to an explicit Live2D association-selection manifest. When set,
# it is used to build the latest local audit data from the run's Live2D bundle
# metadata. It takes precedence over automatic discovery but not over an
# explicit association index or index path supplied to the dispatcher.
LIVE2D_ASSOCIATION_SELECTIONS_PATH = None
# Local directory containing the six Live2D master-data JSON tables. Required
# only when automatic association discovery is used; it takes precedence over
# the online archive URL below.
LIVE2D_ASSOCIATION_MASTER_DATA_DIR = None
# Optional GitHub repository or direct archive URL for automatic discovery. If
# the local directory above is unset, one latest branch archive is downloaded
# per automatic association run; the master data is never uploaded.
LIVE2D_ASSOCIATION_MASTER_DATA_URL = None
# Branch used for a GitHub repository URL. This is a moving branch, not a pinned
# revision; the default follows the repository's current main branch contents.
LIVE2D_ASSOCIATION_MASTER_DATA_BRANCH = "main"
# Stable local master-data version label used by automatic discovery. Online
# mode uses latest:<branch> when this remains "local".
LIVE2D_ASSOCIATION_MASTER_DB_VERSION = "local"
# Master-data server used to load chart metadata. Defaults to REGION; set this
# when its repository name differs from the asset/cache region (for example,
# TC charts use "tc" while TC assets use the TW region).
CHART_DATA_SERVER = None
# Optional base URL for chart jacket images. When unset, charts use
# https://storage.sekai.best/sekai-{region}-assets/music/jacket.
CHART_JACKET_BASE_URL = None
# Fonts for chart PNGs. pjsekai-scores-rs has no system-font fallback since 0.6.0,
# so the renderer needs font files: explicit paths (preferred; include a CJK font
# such as Noto Sans CJK JP for Japanese titles) or directories scanned recursively.
# When both are unset, the system font directories that exist are scanned
# (/usr/share/fonts, /usr/local/share/fonts, /System/Library/Fonts, /Library/Fonts,
# C:\Windows\Fonts).
CHART_FONT_PATHS = None
CHART_FONT_DIRS = None
