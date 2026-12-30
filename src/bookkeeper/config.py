"""配置：路径、配置档案、注册表加载。"""
from __future__ import annotations

import os
from enum import Enum
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SPEC_DIR = PROJECT_ROOT / "spec"
REGISTRY_DIR = PROJECT_ROOT / "rules" / "registry"
SAMPLES_DIR = PROJECT_ROOT / "samples"

DEFAULT_DB_DIR = Path.home() / "Library" / "Application Support" / "bookkeeper"
DEFAULT_DB_PATH = DEFAULT_DB_DIR / "bookkeeper.db"


class Profile(str, Enum):
    COURSE = "course"
    PERSONAL = "personal"


def default_db_path() -> Path:
    """数据库默认位于本机非同步目录；可用环境变量覆盖（测试用临时库）。"""
    return Path(os.environ.get("BOOKKEEPER_DB", DEFAULT_DB_PATH))


def registry_path(profile: Profile) -> Path:
    return REGISTRY_DIR / f"{profile.value}.yaml"
