# Standalone camera and piezo discovery utilities

## Status and scope

**Retained intentionally under `tools/discover/`.** Both operator-only
inventory commands are maintained as `tools/discover/cameras.py` and
`tools/discover/piezos.py` and exposed through the unified CLI router
(`python -m tools discover cameras` and `python -m tools discover piezos`),
retaining their no-argument inventory behavior without cluttering the
repository root.

These are **opt-in, source-checkout, hardware-facing diagnostic commands**, not
parts of the packaged executable or of the ordinary application startup.
Importing the Python modules and using `--help` are hardware independent.
**Running discovery is not hardware-independent**, even though the scripts do
not intentionally initiate image streaming, piezo motion, laser control or a
scan. Vendor SDKs may perform internal initialization and I/O.

| Tool | Discovery operation | Prerequisites | What it does *not* qualify |
| --- | --- | --- | --- |
| `python -m tools discover cameras` (`tools/discover/cameras.py`) | Enters `VmbSystem`, calls `get_all_cameras()` and prints vendor descriptions while the context is active | Installed, working VmbPy and Vimba X/transport | Camera opening, frames, SDK/firmware compatibility or streaming |
| `python -m tools discover piezos` (`tools/discover/piezos.py`) | Loads an explicitly identified MDT vendor DLL and calls its `List` entry point, parsing COM and long numeric identifiers | Matching DLL/driver/bitness, connected Thorlabs MDT hardware | Successful port opening, controller identity/side, movement or electrical safe state |

The application's separate `PiezoController.find_devices()` goes **further**
than this inventory script: it probes system COM ports using the vendor
`Open` / `Close` calls. Neither route is a substitute for an authorized
physical validation.

## Recommended workflow

Start with **static** checks, which never load the camera SDK or instrument DLL:

```powershell
python -m tools env --config config.ini
python -m tools discover cameras --help
python -m tools discover piezos --help
```

Only on an authorized lab PC, with IOPanel and conflicting vendor acquisition
applications closed, an operator may then request discovery:

```powershell
python -m tools discover cameras
python -m tools discover piezos --dll "C:\Program Files (x86)\Thorlabs\MDT69XB\Sample\Thorlabs_MDT69XB_PythonSDK\MDT_COMMAND_LIB_x64.dll"
```

The piezo command still defaults to the original lab DLL location when `--dll`
is omitted; specifying `--dll` is recommended for portability. The parser
retains the previous COM-port and long-numeric-serial recognition rules. If
the DLL is missing, cannot be loaded, its `List` call fails, or its output
cannot be parsed, the command returns a nonzero status rather than guessing
an identifier. No configuration file is modified.

VmbPy is optional in driver-free developer/CI environments, so
`tools/discover/cameras.py` imports it only when discovery is explicitly invoked.
A missing or broken SDK produces an error; the script does **not** silently
fall back to simulated cameras. The camera inventory prints raw vendor object
descriptions, not independently verified device assignments.

The piezo identifiers are **candidates** for the existing
`piezo_left_serial` and `piezo_right_serial` fields in `config.ini`.
Do not infer left/right from enumeration order. Record and independently
verify the physical controller assignment before any alignment or motion.

## Testing and acceptance

`tests/test_check_environment.py` covers SDK-free imports, `--help`,
VmbPy inventory with an injected fake system, missing SDK handling, DLL
presence, parsing, negative vendor results and the **List-only** call boundary.
The tests never load the real vendor libraries or connect to a device.

For real hardware, perform separate supervised validation using the
[laboratory hardware protocol](../qualification/laboratory-hardware-validation.md); CI success
is not physical qualification. Do not run either inventory during a live
experiment or while another process owns the same instrument. Keep serial
numbers and lab installation paths out of public logs and issues where
possible.
