from pathlib import Path

import pytest
from PySide6.QtCore import QByteArray, QSettings

from app_settings import AppSettings
from application_icon_registry import APPLICATION_ICON_IDS, DEFAULT_APPLICATION_ICON_ID
from tests.qt_helpers import make_settings


def _set_values(settings: AppSettings, items: dict) -> None:
    for key, value in items.items():
        settings._settings.setValue(key, value)


def test_missing_schema_initializes_v1_and_defaults(tmp_path):
    settings = make_settings(tmp_path / "settings.ini")
    assert settings.supported and settings._settings.value("_meta/schema_version") == 1
    assert settings.active_tab(3) == 0 and settings.scan_detectors() == [1]
    assert settings.scan_export_formats() == (True, True, False)
    assert settings.power_monitor_export_directory() == Path.cwd()
    assert settings.power_monitor_export_formats() == (True, True)
    assert settings.application_icon() == "optical_burst"
    assert settings.pm5020_preferences() == {"monitor_interval_ms": 1000, "interval_unit": "s", "history_seconds": 10}


def test_schema_v1_typed_values_round_trip(tmp_path):
    settings = make_settings(tmp_path / "settings.ini")
    settings.set_geometry(QByteArray(b"geometry"))
    settings.set_splitter_sizes([400, 300])
    settings.set_active_tab(2)
    settings.set_camera_controls_visible("CAM-A", True)
    settings.set_scan_detectors([1, 3, 4])
    settings.set_scan_export_formats(csv=False, mat=True, fig=True)
    pm_dir = Path.cwd()
    settings.set_power_monitor_export_directory(pm_dir)
    settings.set_power_monitor_export_formats(csv=False, mat=True)
    settings.set_application_icon("prism_spectrum")
    settings.sync()

    assert settings.geometry() == QByteArray(b"geometry") and settings.splitter_sizes(2) == [400, 300]
    assert settings.active_tab(3) == 2 and settings.scan_detectors() == [1, 3, 4]
    assert settings.camera_controls_visible("CAM-A") is True and settings.camera_controls_visible("CAM-B") is False
    assert settings.scan_export_formats() == (False, True, True) and settings.power_monitor_export_formats() == (
        False,
        True,
    )
    assert (
        settings.power_monitor_export_directory() == pm_dir.resolve()
        and settings.application_icon() == "prism_spectrum"
    )
    reloaded = AppSettings(QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat))
    assert reloaded.application_icon() == "prism_spectrum"


def test_log_level_preferences_migrate_and_reject_unknown_values(tmp_path):
    settings = make_settings(tmp_path / "log-level.ini")
    for legacy, expected in (("DEBUG", "All"), ("INFO", "INFO+"), ("WARNING", "WARNING+"), ("ERROR", "ERROR+")):
        settings._settings.setValue("MainWindow/log_console_level", legacy)
        assert settings.log_console_level() == expected

    settings._settings.setValue("MainWindow/log_console_level", "broken")
    assert settings.log_console_level() == "All"
    settings.set_log_console_level("INFO+")
    assert settings.log_console_level() == "INFO+"


def test_future_schema_is_left_untouched_and_uses_defaults(tmp_path):
    backend = QSettings(str(tmp_path / "future.ini"), QSettings.Format.IniFormat)
    initial = {
        "_meta/schema_version": 2,
        "MainWindow/active_tab": 2,
        "Export/formats/csv": False,
        "Export/power_monitor_formats/mat": False,
        "Appearance/application_icon": "prism_spectrum",
    }
    for k, v in initial.items():
        backend.setValue(k, v)
    backend.sync()
    settings = AppSettings(backend)
    settings.set_active_tab(1)
    settings.set_scan_export_formats(csv=True, mat=False, fig=True)
    settings.set_power_monitor_export_formats(csv=False, mat=False)
    settings.sync()

    assert not settings.supported and settings.active_tab(3) == 0
    for k, v in initial.items():
        assert backend.value(k) == v
    assert settings.scan_export_formats() == (True, True, False)
    assert settings.power_monitor_export_formats() == (True, True)
    assert settings.application_icon() == "optical_burst"


def test_pm5020_preferences_round_trip_and_validate_each_value(tmp_path):
    path = tmp_path / "pm5020.ini"
    settings = make_settings(path)
    assert settings.pm5020_channel_preferences(1) == {
        "enabled": True,
        "wavelength_nm": 1550.0,
        "auto_range": True,
        "power_range_w": 1e-3,
        "range_unit": "mW",
        "display_unit": "mW",
        "input_filter_enabled": False,
    }
    ch1 = {
        "enabled": False,
        "wavelength_nm": 1550.123456789,
        "auto_range": False,
        "power_range_w": 2.5e-6,
        "range_unit": "µW",
        "display_unit": "dBm",
        "input_filter_enabled": True,
    }
    settings.set_pm5020_channel_preferences(1, ch1)
    settings.set_pm5020_channel_preferences(2, {"enabled": True, "wavelength_nm": 780.25})
    settings.set_pm5020_preferences(monitor_interval_ms=2500, interval_unit="ms", history_seconds=300)
    settings.sync()

    reloaded = AppSettings(QSettings(str(path), QSettings.Format.IniFormat))
    r1, r2 = reloaded.pm5020_channel_preferences(1), reloaded.pm5020_channel_preferences(2)
    assert r1["wavelength_nm"] == pytest.approx(1550.123456789) and r1["power_range_w"] == pytest.approx(2.5e-6)
    assert (r1["range_unit"], r1["display_unit"], r1["input_filter_enabled"], r1["enabled"]) == (
        "µW",
        "dBm",
        True,
        False,
    )
    assert (r2["wavelength_nm"], r2["enabled"]) == (780.25, True)
    assert reloaded.pm5020_preferences() == {"monitor_interval_ms": 2500, "interval_unit": "ms", "history_seconds": 300}


def test_pm5020_corrupt_values_fall_back_individually_and_future_schema_is_read_only(tmp_path):
    settings = make_settings(tmp_path / "pm5020-invalid.ini")
    _set_values(
        settings,
        {
            # IOP-059: Qt serializes bools as "true"/"false" strings across process restarts;
            # use an actually invalid string to test boolean fallback behavior.
            "PM5020/Channels/1/enabled": "not-a-bool",
            "PM5020/Channels/1/wavelength_nm": float("nan"),
            "PM5020/Channels/1/auto_range": False,
            "PM5020/Channels/1/power_range_w": float("inf"),
            "PM5020/Channels/1/range_unit": "mW/s",
            "PM5020/Channels/1/display_unit": "unsupported",
            "PM5020/Channels/1/input_filter_enabled": 1,
            "PM5020/monitor_interval_ms": 200,
            "PM5020/interval_unit": "minutes",
            "PM5020/history_seconds": 45,
        },
    )
    assert settings.pm5020_channel_preferences(1) == {
        "enabled": True,
        "wavelength_nm": 1550.0,
        "auto_range": False,
        "power_range_w": 1e-3,
        "range_unit": "mW",
        "display_unit": "mW",
        "input_filter_enabled": False,
    }
    assert settings.pm5020_preferences() == {"monitor_interval_ms": 1000, "interval_unit": "s", "history_seconds": 10}
    assert settings.pm5020_channel_preferences(2)["wavelength_nm"] == 775.0
    assert AppSettings._finite_number(10**10000, 1.0, 100000.0) is None

    settings._settings.setValue("_meta/schema_version", 3)
    future = AppSettings(settings._settings)
    future.set_pm5020_channel_preferences(1, {"wavelength_nm": 1700.0})
    future.set_pm5020_preferences(monitor_interval_ms=2500, interval_unit="ms", history_seconds=300)
    assert not future.supported
    assert future.pm5020_channel_preferences(1)["wavelength_nm"] == 1550.0
    assert future.pm5020_preferences()["monitor_interval_ms"] == 1000


@pytest.mark.parametrize("icon_id", sorted(APPLICATION_ICON_IDS))
def test_all_registered_application_icons_round_trip_through_qsettings(tmp_path, icon_id):
    path = tmp_path / "all-application-icons.ini"
    settings = make_settings(path)
    settings.set_application_icon(icon_id)
    settings.sync()

    restored = AppSettings(QSettings(str(path), QSettings.Format.IniFormat))
    assert restored.application_icon() == icon_id
    assert restored._settings.value("Appearance/application_icon") == icon_id
    assert AppSettings.APPLICATION_ICON_IDS is APPLICATION_ICON_IDS
    assert DEFAULT_APPLICATION_ICON_ID in APPLICATION_ICON_IDS


def test_application_icon_rejects_unknown_values_and_invalid_types(tmp_path):
    settings = make_settings(tmp_path / "application-icon.ini")
    for bad in ("unknown", 42):
        settings._settings.setValue("Appearance/application_icon", bad)
        assert settings.application_icon() == "optical_burst"
    settings.set_application_icon("unknown")
    assert settings.application_icon() == "optical_burst"


def test_malformed_values_fall_back_independently(tmp_path):
    settings = make_settings(tmp_path / "malformed.ini")
    _set_values(
        settings,
        {
            "MainWindow/active_tab": "bad",
            "MainWindow/splitter_sizes": [500, -1],
            "CameraPanels/CAM-A/controls_visible": "yes",
            "Scan/detectors": [3, 3, 99, "bad"],
            "Export/formats/csv": "bad",
            "Export/formats/mat": False,
            "Export/formats/fig": "yes",
            "Export/power_monitor_formats/csv": "bad",
            "Export/power_monitor_formats/mat": False,
        },
    )
    assert settings.active_tab(3, fallback=1) == 1 and settings.splitter_sizes(2) is None
    assert settings.camera_controls_visible("CAM-A") is False and settings.scan_detectors() == [1, 3]
    assert settings.scan_export_formats() == (True, False, False) and settings.power_monitor_export_formats() == (
        True,
        False,
    )
    settings._settings.setValue("MainWindow/splitter_sizes", [900_000, 900_000])
    assert settings.splitter_sizes(2) is None


def test_directory_paths_are_validated_and_independent(tmp_path):
    settings = make_settings(tmp_path / "paths.ini")
    dirs = {name: tmp_path / name for name in ("scan", "power-monitor", "plot", "camera-a", "camera-b")}
    for d in dirs.values():
        d.mkdir()
    settings.set_scan_export_directory(dirs["scan"])
    settings.set_power_monitor_export_directory(dirs["power-monitor"])
    settings.set_plot_image_directory(dirs["plot"])
    settings.set_camera_screenshot_directory("A", dirs["camera-a"])
    settings.set_camera_screenshot_directory("B", dirs["camera-b"])
    assert settings.scan_export_directory() == dirs["scan"].resolve()
    assert settings.power_monitor_export_directory() == dirs["power-monitor"].resolve()
    assert settings.plot_image_directory() == dirs["plot"].resolve()
    assert settings.camera_screenshot_directory("A") == dirs["camera-a"].resolve()
    assert settings.camera_screenshot_directory("B") == dirs["camera-b"].resolve()

    settings._settings.setValue("Paths/plot_image", str(tmp_path / "missing"))
    assert settings.plot_image_directory() == Path.cwd()
    assert settings.scan_export_directory() == dirs["scan"].resolve()
    assert settings.power_monitor_export_directory() == dirs["power-monitor"].resolve()
    assert settings.camera_screenshot_directory("A") == dirs["camera-a"].resolve()


def test_detector_normalization_and_camera_preferences_keying(tmp_path):
    settings = make_settings(tmp_path / "detectors.ini")
    settings._settings.setValue("Scan/detectors", [3, 3, 99])
    assert settings.scan_detectors() == [1, 3]
    settings.set_scan_detectors([4, 2, 4, 99])
    assert settings.scan_detectors() == [1, 2, 4]

    settings.set_camera_controls_visible("serial-A", True)
    settings.set_camera_controls_visible("serial-B", False)
    assert settings.camera_controls_visible("serial-A") is True
    assert (
        settings.camera_controls_visible("serial-B") is False
        and settings.camera_controls_visible("new-camera") is False
    )


def test_active_tab_legacy_migration_and_semantic_precedence(tmp_path):
    for legacy_index, new_index in ((0, 1), (1, 0), (2, 2)):
        path = tmp_path / f"legacy-tab-{legacy_index}.ini"
        settings = make_settings(path)
        settings._settings.setValue("MainWindow/active_tab", legacy_index)
        assert settings.active_tab(3) == new_index
        settings.set_active_tab(new_index)
        settings.sync()
        reloaded = AppSettings(QSettings(str(path), QSettings.Format.IniFormat))
        assert reloaded.active_tab(3) == new_index
        assert reloaded._settings.value("MainWindow/active_tab_id") == AppSettings.ACTIVE_TAB_IDS[new_index]

    invalid = make_settings(tmp_path / "invalid-tab-id.ini")
    _set_values(invalid, {"MainWindow/active_tab": 0, "MainWindow/active_tab_id": "unrecognized_page"})
    assert invalid.active_tab(3, fallback=2) == 2 and invalid.active_tab(3) == 0

    semantic = make_settings(tmp_path / "semantic-tab.ini")
    semantic.set_active_tab(1)
    semantic._settings.setValue("MainWindow/active_tab", 0)
    assert semantic.active_tab(3) == 1 and semantic._settings.value("MainWindow/active_tab_id") == "wavelength_scan"


def test_shg_simulation_tab_identity_round_trips_and_respects_tab_count(tmp_path):
    assert "shg_simulation" in AppSettings.ACTIVE_TAB_IDS
    shg_index = AppSettings.ACTIVE_TAB_IDS.index("shg_simulation")
    assert shg_index == 5
    path = tmp_path / "shg-tab.ini"
    settings = make_settings(path)
    settings.set_active_tab(shg_index)
    settings.sync()

    reloaded = AppSettings(QSettings(str(path), QSettings.Format.IniFormat))
    assert reloaded._settings.value("MainWindow/active_tab_id") == "shg_simulation"
    assert reloaded.active_tab(6) == shg_index
    assert reloaded.active_tab(5, fallback=0) == 0


def test_string_serialized_bools_and_floats_parse_cleanly_and_reject_garbage(tmp_path):
    ini_path = tmp_path / "string-encoded.ini"
    ini_path.write_text(
        "[_meta]\nschema_version=1\n\n"
        "[MainWindow]\n"
        "log_console_visible=TRUE\n"
        "active_tab_id=shg_simulation\n\n"
        "[CameraPanels]\n"
        "CAM1\\controls_visible= True \n"
        "CAM2\\controls_visible=FALSE\n"
        "CAM_BAD\\controls_visible=yes\n\n"
        "[Export]\n"
        "formats\\csv=False\n"
        "formats\\mat=FALSE\n"
        "formats\\fig=true\n"
        "power_monitor_formats\\csv=false\n"
        "power_monitor_formats\\mat=TRUE\n"
        "pm5020_trace_formats\\csv=False\n"
        "pm5020_trace_formats\\mat=false\n\n"
        "[PM5020]\n"
        "monitor_interval_ms=500\n"
        "interval_unit=ms\n"
        "history_seconds=60\n"
        "Channels\\1\\enabled=false\n"
        "Channels\\1\\wavelength_nm=1064.25\n"
        "Channels\\1\\auto_range=FALSE\n"
        "Channels\\1\\power_range_w=5e-05\n"
        "Channels\\1\\range_unit=µW\n"
        "Channels\\1\\display_unit=dBm\n"
        "Channels\\1\\input_filter_enabled=true\n"
        "Channels\\2\\enabled=maybe\n"
        "Channels\\2\\wavelength_nm=nan\n"
        "Channels\\2\\auto_range=0\n"
        "Channels\\2\\power_range_w=-inf\n"
        "Channels\\2\\input_filter_enabled=1\n",
        encoding="utf-8",
    )

    settings = AppSettings(QSettings(str(ini_path), QSettings.Format.IniFormat))

    assert settings.supported is True
    assert settings.active_tab(6) == 5
    assert settings.log_console_visible() is True
    assert settings.camera_controls_visible("CAM1") is True
    assert settings.camera_controls_visible("CAM2", fallback=True) is False
    assert settings.camera_controls_visible("CAM_BAD", fallback=False) is False
    assert settings.scan_export_formats() == (False, False, True)
    assert settings.power_monitor_export_formats() == (False, True)
    assert settings.pm5020_trace_export_formats() == (False, False)
    assert settings.pm5020_preferences() == {
        "monitor_interval_ms": 500,
        "interval_unit": "ms",
        "history_seconds": 60,
    }
    ch1 = settings.pm5020_channel_preferences(1)
    assert ch1 == {
        "enabled": False,
        "wavelength_nm": pytest.approx(1064.25),
        "auto_range": False,
        "power_range_w": pytest.approx(5e-5),
        "range_unit": "µW",
        "display_unit": "dBm",
        "input_filter_enabled": True,
    }
    ch2 = settings.pm5020_channel_preferences(2)
    assert ch2 == {
        "enabled": True,
        "wavelength_nm": 775.0,
        "auto_range": True,
        "power_range_w": 1e-3,
        "range_unit": "mW",
        "display_unit": "nW",
        "input_filter_enabled": False,
    }
    for bad in ("nan", "NaN", "inf", "-inf", "+Infinity", "1e1000", "1_000", "abc", "", True, False):
        assert AppSettings._finite_number(bad, 1.0, 100000.0) is None
    for bad_bool in ("yes", "no", "1", "0", 1, 0, "bad", "", "nan", None):
        assert AppSettings._as_bool(bad_bool) is None


def test_cross_process_ini_round_trip_preserves_all_bool_float_and_tab_preferences(tmp_path):
    """IOP-059 / BLIND-009: fresh subprocess defeats Qt's in-process QVariant cache."""
    import os
    import subprocess
    import sys

    ini_path = tmp_path / "cross-process-roundtrip.ini"
    settings = make_settings(ini_path)
    settings.set_active_tab(AppSettings.ACTIVE_TAB_IDS.index("shg_simulation"))
    settings.set_log_console_visible(True)
    settings.set_camera_controls_visible("CAM-1", True)
    settings.set_camera_controls_visible("CAM-2", False)
    settings.set_scan_export_formats(csv=False, mat=False, fig=True)
    settings.set_power_monitor_export_formats(csv=False, mat=False)
    settings.set_pm5020_trace_export_formats(csv=False, mat=True)
    settings.set_pm5020_preferences(monitor_interval_ms=500, interval_unit="ms", history_seconds=60)
    settings.set_pm5020_channel_preferences(
        1,
        {
            "enabled": False,
            "wavelength_nm": 1064.5,
            "auto_range": False,
            "power_range_w": 5e-5,
            "range_unit": "µW",
            "display_unit": "dBm",
            "input_filter_enabled": True,
        },
    )
    settings.set_pm5020_channel_preferences(
        2,
        {
            "enabled": False,
            "wavelength_nm": 532.25,
            "auto_range": False,
            "power_range_w": 2.5e-8,
            "range_unit": "nW",
            "display_unit": "µW",
            "input_filter_enabled": True,
        },
    )
    settings.sync()

    child_code = """
import math
import sys
from PySide6.QtCore import QSettings
from app_settings import AppSettings

path = sys.argv[1]
raw = QSettings(path, QSettings.Format.IniFormat)
# Verify Qt really returns strings in a fresh process without in-memory cache.
assert isinstance(raw.value("MainWindow/log_console_visible"), str)
assert isinstance(raw.value("PM5020/Channels/1/wavelength_nm"), str)
assert isinstance(raw.value("PM5020/Channels/1/power_range_w"), str)

reloaded = AppSettings(QSettings(path, QSettings.Format.IniFormat))
assert reloaded.supported is True
assert reloaded.active_tab(6) == 5
assert reloaded.log_console_visible() is True
assert reloaded.camera_controls_visible("CAM-1") is True
assert reloaded.camera_controls_visible("CAM-2", fallback=True) is False
assert reloaded.scan_export_formats() == (False, False, True)
assert reloaded.power_monitor_export_formats() == (False, False)
assert reloaded.pm5020_trace_export_formats() == (False, True)
assert reloaded.pm5020_preferences() == {
    "monitor_interval_ms": 500,
    "interval_unit": "ms",
    "history_seconds": 60,
}
ch1 = reloaded.pm5020_channel_preferences(1)
assert ch1["enabled"] is False
assert math.isclose(ch1["wavelength_nm"], 1064.5)
assert ch1["auto_range"] is False
assert math.isclose(ch1["power_range_w"], 5e-5)
assert ch1["range_unit"] == "µW"
assert ch1["display_unit"] == "dBm"
assert ch1["input_filter_enabled"] is True

ch2 = reloaded.pm5020_channel_preferences(2)
assert ch2["enabled"] is False
assert math.isclose(ch2["wavelength_nm"], 532.25)
assert ch2["auto_range"] is False
assert math.isclose(ch2["power_range_w"], 2.5e-8)
assert ch2["range_unit"] == "nW"
assert ch2["display_unit"] == "µW"
assert ch2["input_filter_enabled"] is True
"""
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [sys.executable, "-c", child_code, str(ini_path)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
