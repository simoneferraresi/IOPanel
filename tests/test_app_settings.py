"""AppSettings schema-v1 defaults, future-schema guard, migrations, and cold INI string-reload tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QByteArray, QSettings

from app_settings import AppSettings
from application_icon_registry import APPLICATION_ICON_IDS, DEFAULT_APPLICATION_ICON_ID
from tests.qt_helpers import make_settings


def _set_values(settings: AppSettings, items: dict) -> None:
    for key, value in items.items():
        settings._settings.setValue(key, value)


def test_schema_v1_defaults_round_trip_and_cold_ini_string_deserialization(tmp_path: Path) -> None:
    """IOP-059 / BLIND-009: defaults, typed writes, and cold-path INI copy defeating Qt's in-process QVariant cache."""
    path = tmp_path / "settings.ini"
    settings = make_settings(path)
    assert settings.supported and settings._settings.value("_meta/schema_version") == 1
    assert settings.active_tab(3) == 0 and settings.scan_detectors() == [1]
    assert settings.scan_export_formats() == (True, True, False)
    assert settings.power_monitor_export_directory() == Path.cwd()
    assert settings.power_monitor_export_formats() == (True, True)
    assert settings.application_icon() == "optical_burst"
    assert settings.pm5020_preferences() == {"monitor_interval_ms": 1000, "interval_unit": "s", "history_seconds": 10}
    assert settings.pm5020_channel_preferences(1) == {
        "enabled": True,
        "wavelength_nm": 1550.0,
        "auto_range": True,
        "power_range_w": 1e-3,
        "range_unit": "mW",
        "display_unit": "mW",
        "input_filter_enabled": False,
    }

    pm_dir = Path.cwd()
    settings.set_geometry(QByteArray(b"geometry"))
    settings.set_splitter_sizes([400, 300])
    settings.set_active_tab(AppSettings.ACTIVE_TAB_IDS.index("shg_simulation"))
    settings.set_log_console_visible(True)
    settings.set_camera_controls_visible("CAM-1", True)
    settings.set_camera_controls_visible("CAM-2", False)
    settings.set_scan_detectors([1, 3, 4])
    settings.set_scan_export_formats(csv=False, mat=False, fig=True)
    settings.set_power_monitor_export_directory(pm_dir)
    settings.set_power_monitor_export_formats(csv=False, mat=True)
    settings.set_pm5020_trace_export_formats(csv=False, mat=True)
    settings.set_application_icon("prism_spectrum")
    settings.set_pm5020_preferences(monitor_interval_ms=500, interval_unit="ms", history_seconds=60)
    settings.set_pm5020_channel_preferences(
        1,
        {
            "enabled": False,
            "wavelength_nm": 1550.123456789,
            "auto_range": False,
            "power_range_w": 2.5e-6,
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

    # Copy raw INI bytes to a never-opened path so QSettings cannot serve typed values from QConfFile memory cache.
    cold_copy = tmp_path / "cold-copy.ini"
    cold_copy.write_bytes(path.read_bytes())
    raw = QSettings(str(cold_copy), QSettings.Format.IniFormat)
    assert isinstance(raw.value("MainWindow/log_console_visible"), str)
    assert isinstance(raw.value("PM5020/Channels/1/wavelength_nm"), str)
    assert isinstance(raw.value("PM5020/Channels/1/power_range_w"), str)

    reloaded = AppSettings(raw)
    assert reloaded.supported is True and reloaded.geometry() == QByteArray(b"geometry")
    assert reloaded.splitter_sizes(2) == [400, 300]
    assert reloaded.active_tab(6) == 5 and reloaded.active_tab(5, fallback=0) == 0
    assert reloaded.log_console_visible() is True
    assert reloaded.camera_controls_visible("CAM-1") is True
    assert reloaded.camera_controls_visible("CAM-2", fallback=True) is False
    assert reloaded.camera_controls_visible("NEW-CAM") is False
    assert reloaded.scan_detectors() == [1, 3, 4]
    assert reloaded.scan_export_formats() == (False, False, True)
    assert reloaded.power_monitor_export_directory() == pm_dir.resolve()
    assert reloaded.power_monitor_export_formats() == (False, True)
    assert reloaded.pm5020_trace_export_formats() == (False, True)
    assert reloaded.application_icon() == "prism_spectrum"
    assert reloaded.pm5020_preferences() == {"monitor_interval_ms": 500, "interval_unit": "ms", "history_seconds": 60}
    r1, r2 = reloaded.pm5020_channel_preferences(1), reloaded.pm5020_channel_preferences(2)
    assert r1 == {
        "enabled": False,
        "wavelength_nm": pytest.approx(1550.123456789),
        "auto_range": False,
        "power_range_w": pytest.approx(2.5e-6),
        "range_unit": "µW",
        "display_unit": "dBm",
        "input_filter_enabled": True,
    }
    assert r2 == {
        "enabled": False,
        "wavelength_nm": pytest.approx(532.25),
        "auto_range": False,
        "power_range_w": pytest.approx(2.5e-8),
        "range_unit": "nW",
        "display_unit": "µW",
        "input_filter_enabled": True,
    }


def test_future_schema_is_read_only_and_uses_defaults(tmp_path: Path) -> None:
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
    settings.set_pm5020_channel_preferences(1, {"wavelength_nm": 1700.0})
    settings.set_pm5020_preferences(monitor_interval_ms=2500, interval_unit="ms", history_seconds=300)
    settings.sync()

    assert not settings.supported and settings.active_tab(3) == 0
    for k, v in initial.items():
        assert backend.value(k) == v
    assert settings.scan_export_formats() == (True, True, False)
    assert settings.power_monitor_export_formats() == (True, True)
    assert settings.application_icon() == "optical_burst"
    assert settings.pm5020_channel_preferences(1)["wavelength_nm"] == 1550.0
    assert settings.pm5020_preferences()["monitor_interval_ms"] == 1000


def test_migrations_icons_directories_and_malformed_value_fallbacks(tmp_path: Path) -> None:
    # 1) Log-level legacy migration + unknown fallback.
    settings = make_settings(tmp_path / "misc.ini")
    for legacy, expected in (("DEBUG", "All"), ("INFO", "INFO+"), ("WARNING", "WARNING+"), ("ERROR", "ERROR+")):
        settings._settings.setValue("MainWindow/log_console_level", legacy)
        assert settings.log_console_level() == expected
    settings._settings.setValue("MainWindow/log_console_level", "broken")
    assert settings.log_console_level() == "All"
    settings.set_log_console_level("INFO+")
    assert settings.log_console_level() == "INFO+"

    # 2) All registered application icons round-trip & unknown/non-string values reject cleanly.
    assert (
        AppSettings.APPLICATION_ICON_IDS is APPLICATION_ICON_IDS and DEFAULT_APPLICATION_ICON_ID in APPLICATION_ICON_IDS
    )
    icon_ini = tmp_path / "icons.ini"
    icon_settings = make_settings(icon_ini)
    for icon_id in sorted(APPLICATION_ICON_IDS):
        icon_settings.set_application_icon(icon_id)
        icon_settings.sync()
        restored = AppSettings(QSettings(str(icon_ini), QSettings.Format.IniFormat))
        assert (
            restored.application_icon() == icon_id
            and restored._settings.value("Appearance/application_icon") == icon_id
        )
    for bad in ("unknown", 42):
        icon_settings._settings.setValue("Appearance/application_icon", bad)
        assert icon_settings.application_icon() == "optical_burst"
    icon_settings.set_application_icon("unknown")
    assert icon_settings.application_icon() == "optical_burst"

    # 3) Legacy active-tab migration, semantic precedence, and shg_simulation index.
    assert AppSettings.ACTIVE_TAB_IDS.index("shg_simulation") == 5
    for legacy_index, new_index in ((0, 1), (1, 0), (2, 2)):
        p = tmp_path / f"legacy-tab-{legacy_index}.ini"
        s = make_settings(p)
        s._settings.setValue("MainWindow/active_tab", legacy_index)
        assert s.active_tab(3) == new_index
        s.set_active_tab(new_index)
        s.sync()
        r = AppSettings(QSettings(str(p), QSettings.Format.IniFormat))
        assert (
            r.active_tab(3) == new_index
            and r._settings.value("MainWindow/active_tab_id") == AppSettings.ACTIVE_TAB_IDS[new_index]
        )
    _set_values(settings, {"MainWindow/active_tab": 0, "MainWindow/active_tab_id": "unrecognized_page"})
    assert settings.active_tab(3, fallback=2) == 2 and settings.active_tab(3) == 0
    settings.set_active_tab(1)
    settings._settings.setValue("MainWindow/active_tab", 0)
    assert settings.active_tab(3) == 1 and settings._settings.value("MainWindow/active_tab_id") == "wavelength_scan"

    # 4) Independent directory path validation.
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
    assert settings.plot_image_directory() == Path.cwd() and settings.scan_export_directory() == dirs["scan"].resolve()

    # 5) Malformed values fall back individually; detector normalization strips duplicates/invalid IDs.
    bad_settings = make_settings(tmp_path / "malformed.ini")
    _set_values(
        bad_settings,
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
    assert bad_settings.active_tab(3, fallback=1) == 1 and bad_settings.splitter_sizes(2) is None
    assert bad_settings.camera_controls_visible("CAM-A") is False and bad_settings.scan_detectors() == [1, 3]
    bad_settings.set_scan_detectors([4, 2, 4, 99])
    assert bad_settings.scan_detectors() == [1, 2, 4]
    assert bad_settings.scan_export_formats() == (True, False, False)
    assert bad_settings.power_monitor_export_formats() == (True, False)
    bad_settings._settings.setValue("MainWindow/splitter_sizes", [900_000, 900_000])
    assert bad_settings.splitter_sizes(2) is None
    assert bad_settings.pm5020_channel_preferences(1) == {
        "enabled": True,
        "wavelength_nm": 1550.0,
        "auto_range": False,
        "power_range_w": 1e-3,
        "range_unit": "mW",
        "display_unit": "mW",
        "input_filter_enabled": False,
    }
    assert bad_settings.pm5020_preferences() == {
        "monitor_interval_ms": 1000,
        "interval_unit": "s",
        "history_seconds": 10,
    }
    assert bad_settings.pm5020_channel_preferences(2)["wavelength_nm"] == 775.0


def test_string_serialized_bools_and_floats_parse_cleanly_and_reject_garbage(tmp_path: Path) -> None:
    ini_path = tmp_path / "string-encoded.ini"
    ini_path.write_text(
        "[_meta]\nschema_version=1\n\n"
        "[MainWindow]\nlog_console_visible=TRUE\nactive_tab_id=shg_simulation\n\n"
        "[CameraPanels]\nCAM1\\controls_visible= True \nCAM2\\controls_visible=FALSE\nCAM_BAD\\controls_visible=yes\n\n"
        "[Export]\nformats\\csv=False\nformats\\mat=FALSE\nformats\\fig=true\n"
        "power_monitor_formats\\csv=false\npower_monitor_formats\\mat=TRUE\n"
        "pm5020_trace_formats\\csv=False\npm5020_trace_formats\\mat=false\n\n"
        "[PM5020]\nmonitor_interval_ms=500\ninterval_unit=ms\nhistory_seconds=60\n"
        "Channels\\1\\enabled=false\nChannels\\1\\wavelength_nm=1064.25\nChannels\\1\\auto_range=FALSE\n"
        "Channels\\1\\power_range_w=5e-05\nChannels\\1\\range_unit=µW\nChannels\\1\\display_unit=dBm\n"
        "Channels\\1\\input_filter_enabled=true\n"
        "Channels\\2\\enabled=maybe\nChannels\\2\\wavelength_nm=nan\nChannels\\2\\auto_range=0\n"
        "Channels\\2\\power_range_w=-inf\nChannels\\2\\input_filter_enabled=1\n",
        encoding="utf-8",
    )
    settings = AppSettings(QSettings(str(ini_path), QSettings.Format.IniFormat))
    assert settings.supported is True and settings.active_tab(6) == 5 and settings.log_console_visible() is True
    assert settings.camera_controls_visible("CAM1") is True
    assert settings.camera_controls_visible("CAM2", fallback=True) is False
    assert settings.camera_controls_visible("CAM_BAD", fallback=False) is False
    assert settings.scan_export_formats() == (False, False, True)
    assert settings.power_monitor_export_formats() == (False, True)
    assert settings.pm5020_trace_export_formats() == (False, False)
    assert settings.pm5020_preferences() == {"monitor_interval_ms": 500, "interval_unit": "ms", "history_seconds": 60}
    assert settings.pm5020_channel_preferences(1) == {
        "enabled": False,
        "wavelength_nm": pytest.approx(1064.25),
        "auto_range": False,
        "power_range_w": pytest.approx(5e-5),
        "range_unit": "µW",
        "display_unit": "dBm",
        "input_filter_enabled": True,
    }
    assert settings.pm5020_channel_preferences(2) == {
        "enabled": True,
        "wavelength_nm": 775.0,
        "auto_range": True,
        "power_range_w": 1e-3,
        "range_unit": "mW",
        "display_unit": "nW",
        "input_filter_enabled": False,
    }
    for bad in ("nan", "NaN", "inf", "-inf", "+Infinity", "1e1000", "1_000", "abc", "", True, False, 10**10000):
        assert AppSettings._finite_number(bad, 1.0, 100000.0) is None
    for bad_bool in ("yes", "no", "1", "0", 1, 0, "bad", "", "nan", None):
        assert AppSettings._as_bool(bad_bool) is None


def test_scan_import_directory_typed_persistence_and_frozen_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D14: typed scan_import_directory persists independently and delegates frozen defaults to app_paths."""
    ini_path = tmp_path / "scan-import.ini"
    settings = make_settings(ini_path)
    assert settings.scan_import_directory() == Path.cwd()

    import_dir = tmp_path / "imports"
    export_dir = tmp_path / "exports"
    import_dir.mkdir()
    export_dir.mkdir()
    settings.set_scan_import_directory(import_dir)
    settings.set_scan_export_directory(export_dir)
    settings.set_scan_import_directory(tmp_path / "does-not-exist")
    settings.sync()

    cold_copy = tmp_path / "scan-import-cold.ini"
    cold_copy.write_bytes(ini_path.read_bytes())
    reloaded = AppSettings(QSettings(str(cold_copy), QSettings.Format.IniFormat))
    assert reloaded.scan_import_directory() == import_dir.resolve()
    assert reloaded.scan_export_directory() == export_dir.resolve()

    import_dir.rmdir()
    assert reloaded.scan_import_directory() == Path.cwd()

    # Frozen default delegates to logic.app_paths.frozen_output_dir across Windows and POSIX.
    monkeypatch.setattr("app_settings.sys.frozen", True, raising=False)
    monkeypatch.setattr("app_settings.sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    win_default = reloaded.scan_import_directory()
    assert win_default == tmp_path / "LocalAppData" / "IOPanel" / "output"
    assert win_default.is_dir()

    monkeypatch.setattr("app_settings.sys.platform", "linux")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "XdgState"))
    posix_default = reloaded.scan_import_directory()
    assert posix_default == tmp_path / "XdgState" / "IOPanel" / "output"
    assert posix_default.is_dir()
