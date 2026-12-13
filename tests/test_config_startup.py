import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest

import app
from config_model import AppConfig


def test_loader_returns_parsed_ini_dictionary(tmp_path):
    config_path = tmp_path / "config.ini"
    config_path.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")

    assert app.load_raw_config_from_ini(config_path) == {"Instruments": {"ct400_backend": "simulation"}}


def test_qsettings_identity_is_stable_and_not_the_configured_window_title():
    capture = SimpleNamespace(
        organization=None,
        application=None,
        setOrganizationName=lambda v: setattr(capture, "organization", v),
        setApplicationName=lambda v: setattr(capture, "application", v),
        setApplicationVersion=lambda _v: None,
        setStyle=lambda _v: None,
    )
    app.configure_qt_application(capture, "Editable config title")

    assert capture.organization == "IOPLab"
    assert capture.application == "IOPanel"


@pytest.mark.parametrize(
    ("kind", "content", "exc_cause", "match"),
    [
        ("missing", None, FileNotFoundError, "File does not exist"),
        ("malformed", "[Instruments\nct400_backend = simulation\n", Exception, "INI parsing failed"),
    ],
)
def test_loader_raises_for_missing_or_malformed_ini(tmp_path, kind, content, exc_cause, match):
    config_path = tmp_path / f"{kind}.ini"
    if content is not None:
        config_path.write_text(content, encoding="utf-8")
    with pytest.raises(app.ConfigLoadError, match=match) as error:
        app.load_raw_config_from_ini(config_path)
    assert isinstance(error.value.__cause__, exc_cause) and (kind != "missing" or str(config_path) in str(error.value))


def test_loader_raises_for_read_oserror(tmp_path, monkeypatch):
    config_path = tmp_path / "unreadable.ini"
    original_read_text = Path.read_text

    def fail_read(path, *args, **kwargs):
        if path == config_path:
            raise OSError("access denied")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_read)

    with pytest.raises(app.ConfigLoadError, match="Could not read file: access denied") as error:
        app.load_raw_config_from_ini(config_path)

    assert isinstance(error.value.__cause__, OSError)


def _prepare_main(monkeypatch, config_path):
    messages = []
    constructed_windows = []

    class ExistingApplication:
        @staticmethod
        def instance():
            return object()

    monkeypatch.setattr(app, "QApplication", ExistingApplication)
    args = argparse.Namespace(config=config_path, log_level=None, log_file=None)
    monkeypatch.setattr(app, "parse_args", lambda: args)
    monkeypatch.setattr(app.QMessageBox, "critical", lambda *args: messages.append(args))
    monkeypatch.setattr(app, "MainWindow", lambda **kwargs: constructed_windows.append(kwargs))
    return messages, constructed_windows


@pytest.mark.parametrize("malformed", [False, True], ids=["missing", "malformed"])
def test_main_stops_on_config_load_failure_before_window_or_validation(tmp_path, monkeypatch, malformed):
    config_path = tmp_path / ("broken.ini" if malformed else "missing.ini")
    if malformed:
        config_path.write_text("[Instruments\nct400_backend = simulation\n", encoding="utf-8")
    messages, constructed_windows = _prepare_main(monkeypatch, config_path)
    monkeypatch.setattr(
        AppConfig,
        "from_ini_dict",
        classmethod(lambda *_args: pytest.fail("schema validation must not run after a load failure")),
    )

    assert app.main() == 1 and len(messages) == 1 and constructed_windows == []
    assert str(config_path) in messages[0][-1] and "could not be loaded" in messages[0][-1]
    assert ("INI parsing failed" if malformed else "File does not exist") in messages[0][-1]


@pytest.mark.parametrize(
    ("filename", "contents", "expected_title", "expected_msg", "unexpected_msg"),
    [
        (
            "invalid.ini",
            "[ScanDefaults]\nresolution_pm = 0\n",
            "Configuration Error",
            "is invalid",
            "could not be loaded",
        ),
        (
            "typo.ini",
            "[Instrument]\nct400_backend = simulation\n",
            "Configuration Error",
            "Instrument",
            "could not be loaded",
        ),
    ],
)
def test_main_stops_on_config_validation_or_semantic_failure_before_window(
    tmp_path, monkeypatch, filename, contents, expected_title, expected_msg, unexpected_msg
):
    config_path = tmp_path / filename
    config_path.write_text(contents, encoding="utf-8")
    messages, constructed_windows = _prepare_main(monkeypatch, config_path)
    assert app.main() == 1 and len(messages) == 1 and constructed_windows == []
    assert expected_title in messages[0][1] and str(config_path) in messages[0][-1]
    assert expected_msg in messages[0][-1] and unexpected_msg not in messages[0][-1]
