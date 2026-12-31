"""Application settings and test profile management."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC
from typing import TYPE_CHECKING

from corecycler.engine.backends.base import FFTPreset, StressMode

from .paths import atomic_write, read_stored, user_home

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

CONFIG_DIR = user_home() / ".config" / "corecycler"
DEFAULT_PROFILE = CONFIG_DIR / "default.json"


@dataclass(slots=True)
class TestProfile:
    __test__ = False
    name: str = "Default"
    backend: str = "mprime"
    stress_mode: str = "SSE"
    fft_preset: str = "SMALL"
    fft_min: int | None = None
    fft_max: int | None = None
    threads: int = 1
    tests: list[str] | None = None
    seconds_per_core: int = 600
    iterations_per_core: int = 0
    cycle_count: int = 1
    stop_on_error: bool = False
    test_smt: bool = False
    cores_to_test: list[int] | None = None
    max_temperature: float = 95.0
    test_mode: str = "STANDARD"
    variable_load: bool = False
    idle_stability_test: float = 0.0
    idle_between_cores: float = 0.0

    def get_stress_mode(self) -> StressMode:
        return StressMode[self.stress_mode]

    def get_fft_preset(self) -> FFTPreset:
        return FFTPreset[self.fft_preset]


@dataclass(slots=True)
class AppSettings:
    work_dir: str = ""
    theme: str = "system"
    poll_interval: float = 1.0
    show_smt_threads: bool = False
    profiles: list[TestProfile] = field(default_factory=lambda: [TestProfile()])
    active_profile_idx: int = 0
    window_width: int = 1200
    window_height: int = 800
    record_history: bool = True
    record_telemetry: bool = True
    history_retention_days: int = 90
    notify_on_completion: bool = True

    @property
    def active_profile(self) -> TestProfile:
        if 0 <= self.active_profile_idx < len(self.profiles):
            return self.profiles[self.active_profile_idx]
        return self.profiles[0] if self.profiles else TestProfile()


PLAIN_TYPES = {"str": (str,), "int": (int,), "float": (int, float), "bool": (bool,)}
TIMER_SECONDS = (0.001, 2147483.0)


def _settings_from_json(data: dict) -> AppSettings:
    if not isinstance(data, dict):
        raise TypeError("it is no JSON object")
    raw_profiles = data.pop("profiles", None)
    profiles = [TestProfile(**p) for p in raw_profiles] if raw_profiles is not None else [TestProfile()]
    if data.get("work_dir") == "/tmp/corecycler":
        data["work_dir"] = ""
    settings = AppSettings(**data, profiles=profiles)
    wrong = [
        f.name
        for f in fields(settings)
        if f.type in PLAIN_TYPES and type(getattr(settings, f.name)) not in PLAIN_TYPES[f.type]
    ]
    if wrong:
        raise TypeError(f"wrong types for {', '.join(wrong)}")
    shortest, longest = TIMER_SECONDS
    if not shortest <= settings.poll_interval <= longest:
        raise ValueError(f"poll_interval {settings.poll_interval} is outside {shortest}..{longest}")
    return settings


def read_settings() -> tuple[AppSettings, str | None]:
    """The settings on disk, or the defaults and why the file there cannot be used. That file stays as it is."""
    settings_file = CONFIG_DIR / "settings.json"
    try:
        stored = read_stored(settings_file)
        return AppSettings() if stored is None else _settings_from_json(json.loads(stored)), None
    except (OSError, TypeError, ValueError) as e:
        problem = f"{settings_file}: {e}"
        log.warning("Settings not read, defaults in use: %s", problem)
        return AppSettings(), problem


def load_settings() -> AppSettings:
    return read_settings()[0]


def save_settings(settings: AppSettings) -> None:
    """Save settings to disk."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    settings_file = CONFIG_DIR / "settings.json"

    data = asdict(settings)
    atomic_write(settings_file, json.dumps(data, indent=2))


def load_profile(path: Path) -> TestProfile:
    """Load a test profile from a JSON file."""
    data = json.loads(path.read_text())
    return TestProfile(**data)


def save_profile(profile: TestProfile, path: Path) -> None:
    """Save a test profile to a JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(asdict(profile), indent=2))


def save_co_profile(
    offsets: dict[int, int],
    path: Path,
    cpu_model: str = "",
    source: str = "manual",
) -> None:
    """Save a CO offset profile to a JSON file."""
    from datetime import datetime

    data = {
        "format": "corecycler-co-profile",
        "version": 1,
        "cpu_model": cpu_model,
        "created_at": datetime.now(UTC).isoformat(),
        "source": source,
        "offsets": {str(k): v for k, v in sorted(offsets.items())},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(data, indent=2))


def load_co_profile(path: Path) -> dict[int, int]:
    """Load a CO offset profile from a JSON file.

    Returns {core_id: offset}. Ignores unknown fields for forward compatibility.
    """
    data = json.loads(path.read_text())
    raw = data.get("offsets", data)
    return {int(k): int(v) for k, v in raw.items() if k.lstrip("-").isdigit()}
