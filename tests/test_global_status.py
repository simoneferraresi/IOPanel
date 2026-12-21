from hardware.pm5020_types import PM5020State
from logic.ct400_state_machine import CT400OperationState, CT400Status
from logic.global_status import (
    CameraStatus,
    format_activity_status,
    format_cameras_status,
    format_ct400_status,
    format_matlab_status,
    format_pm5020_status,
)
from logic.matlab_types import MatlabEngineState


def test_ct400_status_separates_physical_simulated_and_uncertain_states():
    assert "Disconnected" in format_ct400_status(CT400Status.DISCONNECTED).text
    assert format_ct400_status(CT400Status.CONNECTED).text == "CT400: Connected"
    assert format_ct400_status(CT400Status.CONNECTED, simulated=True).text == "CT400: SIMULATED"
    assert "confirmation" in format_ct400_status(CT400Status.RECOVERY_CONFIRMATION_REQUIRED).tooltip
    assert format_ct400_status(CT400Status.SCAN_STATE_UNCERTAIN).state == "error"
    assert format_ct400_status(CT400Status.ERROR).state == "error"
    assert format_ct400_status(CT400Status.UNKNOWN).state == "initializing"
    assert format_ct400_status(CT400Status.UNAVAILABLE).state == "unavailable"


def test_camera_status_covers_disabled_initializing_failed_streaming_and_recovery():
    assert format_cameras_status([]).state == "disabled"
    assert format_cameras_status([CameraStatus.INITIALIZING]).state == "initializing"
    assert format_cameras_status([CameraStatus.UNAVAILABLE]).state == "error"
    assert format_cameras_status([CameraStatus.STREAMING]).state == "ready"
    assert format_cameras_status([CameraStatus.SIMULATED]).state == "simulated"
    assert format_cameras_status([CameraStatus.RECOVERING]).state == "busy"
    mixed = format_cameras_status([CameraStatus.STREAMING, CameraStatus.UNAVAILABLE])
    assert mixed.text == "Cameras: Mixed"
    recovering_mixed = format_cameras_status([CameraStatus.RECOVERING, CameraStatus.STREAMING])
    assert recovering_mixed.text == "Cameras: Recovering"
    assert recovering_mixed.state == "busy"
    assert "recovering" in recovering_mixed.tooltip.lower()
    assert format_cameras_status([CameraStatus.RECOVERING, CameraStatus.UNAVAILABLE]).text == "Cameras: Recovering"


def test_matlab_and_activity_status_cover_full_lifecycle():
    matlab = {
        MatlabEngineState.UNAVAILABLE: "unavailable",
        MatlabEngineState.IDLE: "idle",
        MatlabEngineState.STARTING: "busy",
        MatlabEngineState.READY: "ready",
        MatlabEngineState.FAILED: "error",
        MatlabEngineState.SHUTTING_DOWN: "busy",
        MatlabEngineState.SHUT_DOWN: "idle",
        MatlabEngineState.SHUTDOWN_FAILED: "error",
    }
    for engine_state, expected in matlab.items():
        assert format_matlab_status(engine_state).state == expected

    operations = {
        CT400OperationState.IDLE: "Activity: Idle",
        CT400OperationState.CONNECTING: "Activity: Connecting",
        CT400OperationState.DISCONNECTING: "Activity: Disconnecting",
        CT400OperationState.SCANNING: "Activity: Scanning",
        CT400OperationState.MONITORING: "Activity: Monitoring",
        CT400OperationState.ALIGNMENT: "Activity: Aligning",
    }
    for operation, expected in operations.items():
        assert format_activity_status(operation).text == expected


def test_pm5020_status_formatter_maps_errors_and_physical_states():
    physical = format_pm5020_status(
        PM5020State.IDLE, activity="Connected / idle", simulated=False, resource="USB0::SERIAL::INSTR"
    )
    assert physical.text == "PM5020: Ready"
    assert "USB0::SERIAL::INSTR" in physical.tooltip
    assert physical.state == "ready"
    error = format_pm5020_status(PM5020State.ERROR, activity="Recovery required", simulated=False, resource="")
    assert error.state == "error"
    assert error.text == "PM5020: Error"
    simulated = format_pm5020_status(PM5020State.IDLE, activity="Monitoring", simulated=True, resource="")
    assert simulated.text == "PM5020: SIMULATED"


def test_global_status_formatters_fallback_cleanly_on_unknown_values():
    unknown_ct400 = format_ct400_status("FUTURE_STATE")  # type: ignore[arg-type]
    assert unknown_ct400.text == "CT400: Future State"
    assert unknown_ct400.state == "idle"

    unknown_matlab = format_matlab_status("FUTURE_MATLAB")  # type: ignore[arg-type]
    assert unknown_matlab.text == "MATLAB: Future Matlab"
    assert unknown_matlab.state == "idle"

    unknown_activity = format_activity_status("FUTURE_OP")  # type: ignore[arg-type]
    assert unknown_activity.text == "Activity: Future Op"
    assert unknown_activity.state == "idle"
