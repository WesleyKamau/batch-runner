"""Environment-driven configuration. No machine paths live in code.

Everything local sits under WORK_DIR; everything durable lives on Google Drive,
addressed by folder/file IDs from the environment. See
docs/collection-runbook.md for the full variable list.
"""
import os
from dataclasses import dataclass, field

from . import drive


class ConfigError(RuntimeError):
    pass


def _int(name, default):
    v = os.environ.get(name)
    if v in (None, ""):
        return default
    try:
        return int(v)
    except ValueError as e:
        raise ConfigError(f"{name} must be an integer, got {v!r}") from e


@dataclass
class Config:
    work_dir: str
    roster_path: str
    manifest_path: str
    history_paths: list = field(default_factory=list)
    drive_backend: str = "google"
    drive_credentials: str = ""
    local_drive_root: str = ""
    batch_folder_id: str = ""
    control_folder_id: str = ""
    quarantine_folder_id: str = ""
    manifest_file_id: str = ""
    roster_file_id: str = ""
    history_file_ids: list = field(default_factory=list)
    status_file_id: str = ""
    routes: list = field(default_factory=lambda: ["sn", "mirror"])
    max_post_images: int = 12
    target_per_account: int = 2
    max_local_bytes: int = 5_000_000_000
    max_consecutive_cooldowns: int = 4
    max_consecutive_empties: int = 6
    empty_cooldown_seconds: int = 1800
    empty_retry_seconds: int = 7200
    max_empty_attempts: int = 2
    progress: bool = True
    cooldown_seconds: int = 3600
    page_sleep: float = 10.0
    image_sleep: float = 0.45
    batch_part_bytes: int = 22 * 1024 * 1024
    batch_prefix: str = "collector"
    full_res_only: bool = True
    wait_through_cooldown: bool = True

    @property
    def state_dir(self):
        return os.path.join(self.work_dir, "state")

    @property
    def photos_dir(self):
        return os.path.join(self.work_dir, "photos")

    @property
    def outbox_dir(self):
        return os.path.join(self.work_dir, "outbox")

    @property
    def batches_dir(self):
        return os.path.join(self.state_dir, "batches")

    @property
    def attempts_path(self):
        return os.path.join(self.state_dir, "attempts.jsonl")

    @property
    def ledger_path(self):
        return os.path.join(self.state_dir, "batched.json")

    @property
    def collect_state_path(self):
        return os.path.join(self.state_dir, "collect-state.json")

    @property
    def queue_path(self):
        return os.path.join(self.state_dir, "retry-queue.jsonl")

    @property
    def reports_dir(self):
        return os.path.join(self.work_dir, "reports")

    def ensure_dirs(self):
        for d in (self.state_dir, self.photos_dir, self.outbox_dir, self.batches_dir, self.reports_dir):
            os.makedirs(d, exist_ok=True)


def load():
    work = os.environ.get("WORK_DIR", "").strip()
    if not work:
        raise ConfigError("WORK_DIR is required (local working directory; nothing is assumed)")
    work = os.path.abspath(os.path.expanduser(work))
    state = os.path.join(work, "state")
    split = lambda v: [x for x in (v or "").replace(",", ":").split(":") if x]  # noqa: E731
    cfg = Config(
        work_dir=work,
        roster_path=os.environ.get("ROSTER_PATH") or os.path.join(state, "roster.ndjson"),
        manifest_path=os.environ.get("MANIFEST_PATH") or os.path.join(state, "merged-manifest.jsonl.gz"),
        history_paths=split(os.environ.get("HISTORY_PATHS")),
        drive_backend=os.environ.get("DRIVE_BACKEND", "google"),
        drive_credentials=os.environ.get("GOOGLE_DRIVE_CREDENTIALS", ""),
        local_drive_root=os.environ.get("LOCAL_DRIVE_ROOT", ""),
        batch_folder_id=os.environ.get("DRIVE_BATCH_FOLDER_ID", ""),
        control_folder_id=os.environ.get("DRIVE_CONTROL_FOLDER_ID", ""),
        quarantine_folder_id=os.environ.get("DRIVE_QUARANTINE_FOLDER_ID", ""),
        manifest_file_id=os.environ.get("DRIVE_MANIFEST_FILE_ID", ""),
        roster_file_id=os.environ.get("DRIVE_ROSTER_FILE_ID", ""),
        history_file_ids=split(os.environ.get("DRIVE_HISTORY_FILE_IDS")),
        status_file_id=os.environ.get("DRIVE_STATUS_FILE_ID", ""),
        routes=split(os.environ.get("COLLECT_ROUTES")) or ["sn", "mirror"],
        max_post_images=_int("COLLECT_MAX_POST_IMAGES", 12),
        target_per_account=_int("COLLECT_TARGET_PER_ACCOUNT", 2),
        max_local_bytes=_int("COLLECT_MAX_LOCAL_BYTES", 5_000_000_000),
        max_consecutive_cooldowns=_int("COLLECT_MAX_CONSECUTIVE_COOLDOWNS", 4),
        max_consecutive_empties=_int("COLLECT_MAX_CONSECUTIVE_EMPTIES", 6),
        empty_cooldown_seconds=_int("COLLECT_EMPTY_COOLDOWN_SECONDS", 1800),
        empty_retry_seconds=_int("COLLECT_EMPTY_RETRY_SECONDS", 7200),
        max_empty_attempts=_int("COLLECT_MAX_EMPTY_ATTEMPTS", 2),
        progress=os.environ.get("COLLECT_PROGRESS", "1") not in ("0", "false", "no"),
        cooldown_seconds=_int("COOLDOWN_SECONDS", 3600),
        page_sleep=float(os.environ.get("PAGE_SLEEP") or 10.0),
        image_sleep=float(os.environ.get("IMAGE_SLEEP") or 0.45),
        wait_through_cooldown=os.environ.get("WAIT_THROUGH_COOLDOWN", "1") not in ("0", "false", "no"),
        batch_part_bytes=_int("BATCH_PART_BYTES", 22 * 1024 * 1024),
        batch_prefix=os.environ.get("BATCH_PREFIX", "collector"),
        full_res_only=os.environ.get("COVERAGE_COUNT_REDUCED", "") not in ("1", "true", "yes"),
    )
    if cfg.drive_backend not in ("google", "local"):
        raise ConfigError("DRIVE_BACKEND must be 'google' or 'local'")
    if cfg.drive_backend == "local" and not cfg.local_drive_root:
        raise ConfigError("DRIVE_BACKEND=local needs LOCAL_DRIVE_ROOT")
    for name, fid in (("DRIVE_QUARANTINE_FOLDER_ID", cfg.quarantine_folder_id),
                      ("DRIVE_BATCH_FOLDER_ID", cfg.batch_folder_id),
                      ("DRIVE_CONTROL_FOLDER_ID", cfg.control_folder_id)):
        if fid in drive.PROTECTED_FOLDER_IDS:
            raise ConfigError(f"{name} points at a protected folder; "
                              "create a new quarantine folder instead")
    bad = [r for r in cfg.routes if r not in ("sn", "mirror")]
    if bad:
        raise ConfigError(f"unknown COLLECT_ROUTES entries: {bad}")
    cfg.ensure_dirs()
    return cfg


def open_store(cfg):
    """The Drive store for this config, wrapped in the protected-folder guard."""
    if cfg.drive_backend == "local":
        return drive.guarded(drive.LocalDriveStore(cfg.local_drive_root))
    return drive.guarded(drive.GoogleDriveStore.from_env(cfg.drive_credentials))

