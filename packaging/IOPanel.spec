# Reproducible Windows x64 one-folder build. Dependencies are installed from uv.lock.
# Preserves PyInstaller --onedir dynamic .dll layout for LGPL-3.0 Qt6/PySide6 relinking.
import importlib.metadata
import re
import shutil
import tomllib
from pathlib import Path

from PyInstaller.building.datastruct import TOC
from PyInstaller.utils.hooks import collect_submodules, copy_metadata

repo_root = Path(SPECPATH).parent
icon_path = repo_root / "assets" / "icons" / "windows" / "optical_burst.ico"
if not icon_path.is_file():
    raise FileNotFoundError(f"Required Windows application icon not found: {icon_path}")

_DEP_NAME_RE = re.compile(r"^([A-Za-z0-9_.-]+)")


def _load_core_distributions(pyproject_path: Path) -> tuple[str, ...]:
    if not pyproject_path.is_file():
        raise FileNotFoundError(f"Required project manifest not found: {pyproject_path}")
    project = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    names: list[str] = []
    for raw_dep in project["project"]["dependencies"]:
        match = _DEP_NAME_RE.match(raw_dep.strip())
        if match is None:
            raise ValueError(f"Unparseable dependency entry in {pyproject_path}: {raw_dep!r}")
        names.append(match.group(1))
    if not names:
        raise ValueError(f"No [project.dependencies] entries found in {pyproject_path}")
    return tuple(names)


CORE_DISTRIBUTIONS = _load_core_distributions(repo_root / "pyproject.toml")

COMPLIANCE_FILES = (
    (repo_root / "LICENSE", "."),
    (repo_root / "THIRD_PARTY_NOTICES.md", "."),
    (repo_root / "packaging" / "licenses" / "OFL.txt", "licenses"),
    (repo_root / "packaging" / "licenses" / "LGPL-3.0.txt", "licenses"),
    (repo_root / "packaging" / "licenses" / "GPL-3.0.txt", "licenses"),
)

PRUNED_QT_BINARIES = frozenset(
    {
        "qt6network.dll",
        "qtnetwork.pyd",
        "qt6pdf.dll",
        "qtpdf.pyd",
        "qt6pdfwidgets.dll",
        "qtpdfwidgets.pyd",
        "qt6qml.dll",
        "qt6qmlmeta.dll",
        "qt6qmlmodels.dll",
        "qt6qmlworkerscript.dll",
        "qtqml.pyd",
        "qt6quick.dll",
        "qt6quickcontrols2.dll",
        "qt6quickwidgets.dll",
        "qtquick.pyd",
        "qt6sql.dll",
        "qtsql.pyd",
        "qt6test.dll",
        "qttest.pyd",
        "qt6virtualkeyboard.dll",
        "qtvirtualkeyboard.pyd",
        "qt6webchannel.dll",
        "qtwebchannel.pyd",
        "qt6webenginecore.dll",
        "qt6webenginequick.dll",
        "qt6webenginewidgets.dll",
        "qtwebenginecore.pyd",
        "qtwebenginequick.pyd",
        "qtwebenginewidgets.pyd",
    }
)

PRUNED_QT_PLUGINS = frozenset(
    {
        "qpdf.dll",
        "qtvirtualkeyboardplugin.dll",
        "qtuiotouchplugin.dll",
        "qnetworklistmanager.dll",
        "qcertonlybackend.dll",
        "qopensslbackend.dll",
        "qschannelbackend.dll",
    }
)


def _is_32bit_opengl_dll(dest_name: str) -> bool:
    basename = Path(dest_name).name.lower()
    return basename.startswith(("freeglut32.", "gle32."))


def _keep_binary(dest_name: str) -> bool:
    basename = Path(dest_name).name.lower()
    if basename.startswith("opencv_videoio_ffmpeg"):
        return False
    if basename in PRUNED_QT_BINARIES or basename in PRUNED_QT_PLUGINS:
        return False
    return not _is_32bit_opengl_dll(dest_name)


def _keep_data(dest_name: str) -> bool:
    normalized = dest_name.replace("\\", "/").lower()
    basename = Path(normalized).name
    if _is_32bit_opengl_dll(dest_name):
        return False
    if ("pyside6/translations/" in normalized) and basename.endswith(".qm"):
        return basename.endswith("_en.qm")
    return True


def _collect_core_metadata() -> list[tuple[str, str]]:
    collected: list[tuple[str, str]] = []
    seen: set[str] = set()
    for dist_name in CORE_DISTRIBUTIONS:
        if dist_name.lower() not in seen:
            collected.extend(copy_metadata(dist_name))
            seen.add(dist_name.lower())
    for extra_qt_meta in ("shiboken6",):
        if extra_qt_meta.lower() not in seen:
            try:
                importlib.metadata.distribution(extra_qt_meta)
            except importlib.metadata.PackageNotFoundError:
                continue
            collected.extend(copy_metadata(extra_qt_meta))
            seen.add(extra_qt_meta.lower())
    return collected


def _collect_runtime_assets(root: Path) -> list[tuple[str, str]]:
    resources_root = root / "resources"
    icons_dir = resources_root / "icons"
    app_icons_dir = icons_dir / "app"
    fonts_dir = resources_root / "fonts"

    svg_files = sorted(path for path in icons_dir.glob("*.svg") if path.is_file())
    if not svg_files:
        raise FileNotFoundError(f"No runtime SVG icons found under: {icons_dir}")

    png_files = sorted(path for path in app_icons_dir.rglob("*.png") if path.is_file())
    if not png_files:
        raise FileNotFoundError(f"No runtime application PNG icons found under: {app_icons_dir}")

    font_files = sorted(path for path in fonts_dir.glob("*.ttf") if path.is_file())
    expected_fonts = {"Geist-Variable.ttf", "GeistMono-Variable.ttf"}
    found_fonts = {path.name for path in font_files}
    if not expected_fonts <= found_fonts:
        missing = sorted(expected_fonts - found_fonts)
        raise FileNotFoundError(f"Required runtime font(s) missing under {fonts_dir}: {missing}")

    collected: list[tuple[str, str]] = [(str(path), "resources/icons") for path in svg_files]
    for png_path in png_files:
        rel_parent = png_path.parent.relative_to(app_icons_dir).as_posix()
        dest_dir = f"resources/icons/app/{rel_parent}" if rel_parent != "." else "resources/icons/app"
        collected.append((str(png_path), dest_dir))
    collected.extend((str(path), "resources/fonts") for path in font_files)
    return collected


datas: list[tuple[str, str]] = _collect_core_metadata()
datas.extend(_collect_runtime_assets(repo_root))
for src_path, dest_dir in COMPLIANCE_FILES:
    if not src_path.is_file():
        raise FileNotFoundError(f"Required license/notice file not found: {src_path}")
    datas.append((str(src_path), dest_dir))

# Lazy physical GPIB import (pyvisa + submodules) and static diagnostics must survive freezing.
hiddenimports = [
    "logic.environment_diagnostics",
    *collect_submodules("pyvisa", filter=lambda name: not name.startswith("pyvisa.testsuite")),
]

excludes = [
    "matlab",
    "matlabengine",
    "vmbpy",
    "pyvisa.testsuite",
    "PySide6.QtNetwork",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
    "PySide6.QtSql",
    "PySide6.QtTest",
    "PySide6.QtVirtualKeyboard",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebSockets",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtCharts",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.QtPositioning",
    "PySide6.QtBluetooth",
]

a = Analysis(
    [str(repo_root / "app.py")],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
# IOPanel obtains frames from camera backends and uses OpenCV for array transforms only
# (no video file I/O). Also prune unused Qt6 modules/plugins, non-English Qt .qm
# translations, and 32-bit OpenGL DLLs while preserving QtSvg, QtOpenGLWidgets,
# opengl32sw.dll, and the --onedir dynamic Qt6 .dll layout (LGPL-3.0).
a.binaries = TOC(entry for entry in a.binaries if _keep_binary(entry[0]))
a.datas = TOC(entry for entry in a.datas if _keep_data(entry[0]))

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="IOPanel",
    icon=str(icon_path),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="IOPanel",
)

# Copy license and third-party notice files to top-level dist/IOPanel/ alongside IOPanel.exe
# so recipients can inspect them directly in the distributed one-folder archive.
dist_root = Path(DISTPATH) / "IOPanel"
for src_path, dest_dir in COMPLIANCE_FILES:
    target_dir = dist_root if dest_dir == "." else dist_root / dest_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, target_dir / src_path.name)
