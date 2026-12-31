"""Comprehensive tests for settings and profile management."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from corecycler.config.settings import (
    AppSettings,
    TestProfile,
    load_profile,
    load_settings,
    read_settings,
    save_profile,
    save_settings,
)
from corecycler.engine.backends.base import FFTPreset, StressMode


class TestTestProfile:
    def test_defaults(self):
        p = TestProfile()
        assert p.name == "Default"
        assert p.backend == "mprime"
        assert p.stress_mode == "SSE"
        assert p.fft_preset == "SMALL"
        assert p.fft_min is None
        assert p.fft_max is None
        assert p.threads == 1
        assert p.seconds_per_core == 600
        assert p.iterations_per_core == 0
        assert p.cycle_count == 1
        assert p.stop_on_error is False
        assert p.test_smt is False
        assert p.cores_to_test is None

    def test_get_stress_mode(self):
        p = TestProfile(stress_mode="AVX2")
        assert p.get_stress_mode() == StressMode.AVX2

    def test_get_stress_mode_all_values(self):
        for mode in StressMode:
            p = TestProfile(stress_mode=mode.name)
            assert p.get_stress_mode() == mode

    def test_get_stress_mode_invalid(self):
        p = TestProfile(stress_mode="INVALID")
        with pytest.raises(KeyError):
            p.get_stress_mode()

    def test_get_fft_preset(self):
        p = TestProfile(fft_preset="LARGE")
        assert p.get_fft_preset() == FFTPreset.LARGE

    def test_get_fft_preset_all_values(self):
        for preset in FFTPreset:
            p = TestProfile(fft_preset=preset.name)
            assert p.get_fft_preset() == preset

    def test_get_fft_preset_invalid(self):
        p = TestProfile(fft_preset="INVALID")
        with pytest.raises(KeyError):
            p.get_fft_preset()

    def test_custom_values(self):
        p = TestProfile(
            name="Custom",
            backend="stress-ng",
            stress_mode="AVX512",
            fft_preset="CUSTOM",
            fft_min=100,
            fft_max=500,
            threads=4,
            seconds_per_core=120,
            iterations_per_core=10,
            cycle_count=3,
            stop_on_error=True,
            test_smt=True,
            cores_to_test=[0, 2, 4],
        )
        assert p.name == "Custom"
        assert p.cores_to_test == [0, 2, 4]
        assert p.threads == 4


class TestAppSettings:
    def test_defaults(self):
        s = AppSettings()
        assert s.work_dir == ""
        assert s.theme == "system"
        assert s.poll_interval == 1.0
        assert s.show_smt_threads is False
        assert len(s.profiles) == 1
        assert s.active_profile_idx == 0
        assert s.window_width == 1200
        assert s.window_height == 800

    def test_active_profile(self):
        s = AppSettings()
        assert s.active_profile.name == "Default"

    def test_active_profile_valid_index(self):
        profiles = [
            TestProfile(name="First"),
            TestProfile(name="Second"),
        ]
        s = AppSettings(profiles=profiles, active_profile_idx=1)
        assert s.active_profile.name == "Second"

    def test_active_profile_out_of_range(self):
        s = AppSettings(active_profile_idx=99)
        assert s.active_profile is s.profiles[0]

    def test_active_profile_negative_index(self):
        s = AppSettings(active_profile_idx=-1)
        assert s.active_profile.name == "Default"

    def test_active_profile_empty_profiles(self):
        s = AppSettings(profiles=[], active_profile_idx=0)
        p = s.active_profile
        assert p.name == "Default"


class TestSaveLoadSettings:
    def test_round_trip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)

        original = AppSettings(
            work_dir="/tmp/test",
            theme="dark",
            poll_interval=0.5,
            show_smt_threads=True,
            window_width=1600,
            window_height=900,
            active_profile_idx=0,
            profiles=[
                TestProfile(
                    name="Test",
                    backend="stress-ng",
                    stress_mode="AVX",
                    seconds_per_core=120,
                )
            ],
        )

        save_settings(original)
        loaded = load_settings()

        assert loaded.work_dir == "/tmp/test"
        assert loaded.theme == "dark"
        assert loaded.poll_interval == 0.5
        assert loaded.show_smt_threads is True
        assert loaded.window_width == 1600
        assert loaded.window_height == 900
        assert len(loaded.profiles) == 1
        assert loaded.profiles[0].name == "Test"
        assert loaded.profiles[0].backend == "stress-ng"
        assert loaded.profiles[0].stress_mode == "AVX"
        assert loaded.profiles[0].seconds_per_core == 120

    def test_load_default_when_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        s = load_settings()
        assert s.work_dir == ""
        assert len(s.profiles) == 1

    def test_load_corrupted_json(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        (tmp_path / "settings.json").write_text("not valid json{{{")
        s = load_settings()
        assert isinstance(s, AppSettings)
        assert s.work_dir == ""

    def test_load_wrong_types(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        (tmp_path / "settings.json").write_text('{"work_dir": 42, "profiles": "bad"}')
        assert load_settings() == AppSettings()

    @pytest.mark.req("UI5.settings_unread")
    def test_a_file_with_an_unknown_key_stays_as_it_is_and_the_defaults_load(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        data = {
            "work_dir": "/tmp/test",
            "theme": "system",
            "poll_interval": 1.0,
            "show_smt_threads": False,
            "active_profile_idx": 0,
            "window_width": 1200,
            "window_height": 800,
            "unknown_field": "should be ignored",
            "profiles": [{"name": "Default"}],
        }
        (tmp_path / "settings.json").write_text(json.dumps(data))
        read, problem = read_settings()
        assert read == AppSettings()
        assert problem.startswith(f"{tmp_path / 'settings.json'}: ") and "unknown_field" in problem
        assert json.loads((tmp_path / "settings.json").read_text()) == data
        assert [path.name for path in tmp_path.iterdir()] == ["settings.json"]

    def test_save_creates_dir(self, tmp_path, monkeypatch):
        config_dir = tmp_path / "deep" / "nested"
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", config_dir)
        save_settings(AppSettings())
        assert (config_dir / "settings.json").exists()

    def test_save_produces_valid_json(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        save_settings(AppSettings())

        content = (tmp_path / "settings.json").read_text()
        data = json.loads(content)
        assert isinstance(data, dict)
        assert "profiles" in data
        assert "work_dir" in data

    def test_multiple_profiles_round_trip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)

        profiles = [
            TestProfile(name="Quick", seconds_per_core=60),
            TestProfile(name="Long", seconds_per_core=3600),
            TestProfile(name="Custom", fft_preset="CUSTOM", fft_min=10, fft_max=100),
        ]
        original = AppSettings(profiles=profiles, active_profile_idx=2)
        save_settings(original)
        loaded = load_settings()

        assert len(loaded.profiles) == 3
        assert loaded.profiles[0].name == "Quick"
        assert loaded.profiles[1].seconds_per_core == 3600
        assert loaded.profiles[2].fft_min == 10
        assert loaded.active_profile_idx == 2

    def test_cores_to_test_round_trip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        p = TestProfile(cores_to_test=[0, 3, 7, 15])
        save_settings(AppSettings(profiles=[p]))
        loaded = load_settings()
        assert loaded.profiles[0].cores_to_test == [0, 3, 7, 15]

    def test_cores_to_test_none_round_trip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        p = TestProfile(cores_to_test=None)
        save_settings(AppSettings(profiles=[p]))
        loaded = load_settings()
        assert loaded.profiles[0].cores_to_test is None


class TestSaveLoadProfile:
    def test_round_trip(self, tmp_path):
        profile = TestProfile(
            name="PBO Test",
            backend="mprime",
            stress_mode="AVX2",
            fft_preset="HEAVY",
            seconds_per_core=600,
            cycle_count=5,
            stop_on_error=True,
        )

        path = tmp_path / "profile.json"
        save_profile(profile, path)
        loaded = load_profile(path)

        assert loaded.name == "PBO Test"
        assert loaded.backend == "mprime"
        assert loaded.stress_mode == "AVX2"
        assert loaded.fft_preset == "HEAVY"
        assert loaded.seconds_per_core == 600
        assert loaded.cycle_count == 5
        assert loaded.stop_on_error is True

    def test_save_creates_parent_dirs(self, tmp_path):
        path = tmp_path / "sub" / "dir" / "profile.json"
        save_profile(TestProfile(), path)
        assert path.exists()

    def test_save_produces_valid_json(self, tmp_path):
        path = tmp_path / "profile.json"
        save_profile(TestProfile(), path)
        data = json.loads(path.read_text())
        assert "name" in data
        assert "backend" in data

    def test_load_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_profile(tmp_path / "nonexistent.json")

    def test_load_corrupted_json_raises(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("not json")
        with pytest.raises(json.JSONDecodeError):
            load_profile(path)

    def test_profile_with_all_fields(self, tmp_path):
        profile = TestProfile(
            name="Full",
            backend="y-cruncher",
            stress_mode="AVX512",
            fft_preset="CUSTOM",
            fft_min=50,
            fft_max=999,
            threads=8,
            seconds_per_core=1800,
            iterations_per_core=100,
            cycle_count=10,
            stop_on_error=True,
            test_smt=True,
            cores_to_test=[0, 1, 2, 3],
        )
        path = tmp_path / "full.json"
        save_profile(profile, path)
        loaded = load_profile(path)

        assert loaded.fft_min == 50
        assert loaded.fft_max == 999
        assert loaded.threads == 8
        assert loaded.test_smt is True
        assert loaded.cores_to_test == [0, 1, 2, 3]


class TestJSONEdgeCases:
    def test_empty_profiles_list(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        s = AppSettings(profiles=[])
        save_settings(s)
        loaded = load_settings()
        assert loaded.profiles == []

    def test_unicode_profile_name(self, tmp_path):
        profile = TestProfile(name="Stress-Test Uberprufen")
        path = tmp_path / "unicode.json"
        save_profile(profile, path)
        loaded = load_profile(path)
        assert loaded.name == "Stress-Test Uberprufen"

    def test_large_values(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        s = AppSettings(
            window_width=99999,
            window_height=99999,
            profiles=[TestProfile(seconds_per_core=999999, cycle_count=9999)],
        )
        save_settings(s)
        loaded = load_settings()
        assert loaded.window_width == 99999
        assert loaded.profiles[0].seconds_per_core == 999999


class TestSettingsThatCannotBeUsed:
    @pytest.mark.req("UI5.settings_unread")
    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            (b"{not valid json", "Expecting property name enclosed in double quotes"),
            (b"", "Expecting value"),
            (b"\xff\xfe", "can't decode byte 0xff"),
            (b"null", "it is no JSON object"),
            (b"[]", "it is no JSON object"),
            (b'{"window_width": "wide", "record_history": 1}', "wrong types for window_width, record_history"),
            (b'{"window_height": true}', "wrong types for window_height"),
            (b'{"profiles": 5}', "'int' object is not iterable"),
            (b'{"poll_interval": 0}', "poll_interval 0 is outside 0.001..2147483.0"),
            (b'{"poll_interval": NaN}', "poll_interval nan is outside 0.001..2147483.0"),
            (b'{"poll_interval": 1e9}', "poll_interval 1000000000.0 is outside 0.001..2147483.0"),
        ],
    )
    def test_the_defaults_load_the_file_stays_as_it_is_and_the_reason_is_told_and_logged(
        self, tmp_path, monkeypatch, caplog, content, reason
    ):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        file = tmp_path / "settings.json"
        file.write_bytes(content)
        read, problem = read_settings()
        assert read == AppSettings()
        assert problem.startswith(f"{file}: ") and reason in problem
        assert problem in caplog.text
        assert [(path.name, path.read_bytes()) for path in tmp_path.iterdir()] == [("settings.json", content)]

    @pytest.mark.req("UI5.settings_unread")
    def test_a_file_that_may_not_be_opened_is_told_like_any_other(self, tmp_path, monkeypatch):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        (tmp_path / "settings.json").mkdir()
        read, problem = read_settings()
        assert read == AppSettings() and "Is a directory" in problem

    @pytest.mark.req("UI5.settings_unread")
    @pytest.mark.parametrize("link", ["the file", "its folder"])
    def test_a_link_that_leads_nowhere_is_told_and_never_read_as_no_settings(self, tmp_path, monkeypatch, link):
        folder, away = tmp_path / "corecycler", tmp_path / "not mounted" / "corecycler"
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", folder)
        if link == "its folder":
            folder.symlink_to(away)
        else:
            folder.mkdir()
            (folder / "settings.json").symlink_to(away / "settings.json")
        read, problem = read_settings()
        assert read == AppSettings()
        assert problem.startswith(f"{folder / 'settings.json'}: ") and "No such file" in problem

    @pytest.mark.req("UI5.settings_unread")
    def test_a_folder_that_may_not_be_searched_is_told_and_never_read_as_no_settings(self, tmp_path, monkeypatch):
        folder = tmp_path / "corecycler"
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", folder)
        folder.mkdir()
        (folder / "settings.json").write_text("{}")
        folder.chmod(0)
        try:
            read, problem = read_settings()
        finally:
            folder.chmod(0o700)
        assert read == AppSettings() and "Permission denied" in problem

    @pytest.mark.req("UI5.settings_unread")
    @pytest.mark.parametrize("seconds", [0.001, 1, 2147483.0])
    def test_settings_that_can_be_used_have_no_problem_to_tell(self, tmp_path, monkeypatch, seconds):
        monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
        assert read_settings() == (AppSettings(), None)
        save_settings(AppSettings(poll_interval=seconds, history_retention_days=0))
        assert read_settings() == (AppSettings(poll_interval=seconds, history_retention_days=0), None)
