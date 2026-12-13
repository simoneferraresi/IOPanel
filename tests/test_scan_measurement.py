from datetime import datetime

import numpy as np
import pytest

from hardware.ct400_types import Detector
from tests.pure_helpers import make_scan_acquisition_settings, make_scan_measurement


def _settings(detectors=(Detector.DE_1,)):
    return make_scan_acquisition_settings(
        detectors,
        start_wavelength_nm=1500.0,
        end_wavelength_nm=1501.0,
        resolution_pm=100,
        speed_nm_s="5",
        laser_power_mw=1.995,
    )


def _measurement(settings, wavelengths, detector_data, detectors=None, completed_at_utc=None):
    return make_scan_measurement(
        wavelengths, detector_data, detectors, settings=settings, completed_at_utc=completed_at_utc
    )


def test_ordered_noncontiguous_detector_rows_are_preserved():
    settings = _settings((Detector.DE_3, Detector.DE_1))
    measurement = _measurement(settings, np.array([1500.0, 1501.0]), np.array([[-30.0, -31.0], [-10.0, -11.0]]))
    assert measurement.detectors == (Detector.DE_3, Detector.DE_1)
    assert measurement.detectors[0] is Detector.DE_3 and measurement.detectors[1] is Detector.DE_1
    assert measurement.detector_data.shape == (2, 2)
    np.testing.assert_array_equal(measurement.detector_data[0], [-30.0, -31.0])
    np.testing.assert_array_equal(measurement.detector_data[1], [-10.0, -11.0])


def test_detector_iterables_are_normalized_to_immutable_ordered_tuples():
    detector_list = [Detector.DE_3, Detector.DE_1]
    settings = _settings(detector_list)
    assert settings.detectors == (Detector.DE_3, Detector.DE_1) and isinstance(settings.detectors, tuple)
    measurement = _measurement(settings, np.array([1500.0]), np.array([[-30.0], [-10.0]]), detectors=detector_list)
    detector_list.reverse()
    assert measurement.detectors == (Detector.DE_3, Detector.DE_1) and isinstance(measurement.detectors, tuple)


@pytest.mark.parametrize("detectors", [(Detector.DE_1, Detector.DE_1), [Detector.DE_2, Detector.DE_2]])
def test_duplicate_detectors_are_rejected(detectors):
    with pytest.raises(ValueError, match="duplicates"):
        _settings(detectors)


@pytest.mark.parametrize("invalid", [1, "DE_1", None])
def test_non_detector_values_are_rejected(invalid):
    with pytest.raises(TypeError, match="Detector"):
        _settings((Detector.DE_1, invalid))


def test_pout_cannot_be_used_as_a_wavelength_resolved_detector():
    with pytest.raises(ValueError, match="final_pout"):
        _settings((Detector.POUT,))


def test_detector_five_is_not_filtered_by_a_fixed_channel_mask():
    settings = _settings((Detector.DE_5,))
    measurement = _measurement(settings, np.array([1500.0]), np.array([[-5.0]]))
    assert measurement.detectors == (Detector.DE_5,)


@pytest.mark.parametrize("wavelengths", [np.array(1.0), np.array([[1.0, 2.0]])])
def test_wavelengths_must_be_one_dimensional(wavelengths):
    settings = _settings()
    with pytest.raises(ValueError, match="wavelengths_nm must be 1D"):
        _measurement(settings, wavelengths, np.array([[-1.0, -2.0]]))


@pytest.mark.parametrize("detector_data", [np.array(-1.0), np.array([-1.0, -2.0]), np.zeros((1, 1, 2))])
def test_detector_data_must_be_two_dimensional(detector_data):
    settings = _settings()
    with pytest.raises(ValueError, match="detector_data must be 2D"):
        _measurement(settings, np.array([1.0, 2.0]), detector_data)


@pytest.mark.parametrize("detector_data", [np.zeros((1, 2)), np.zeros((3, 2))])
def test_detector_row_count_must_match_detector_tuple(detector_data):
    with pytest.raises(ValueError, match=r"shape \(2, 2\)"):
        _measurement(_settings((Detector.DE_3, Detector.DE_1)), np.array([1.0, 2.0]), detector_data)


@pytest.mark.parametrize("detector_data", [np.empty((0, 3)), np.zeros((1, 2)), np.zeros((1, 4))])
def test_detector_column_and_nonempty_row_count_must_match_wavelength_count(detector_data):
    with pytest.raises(ValueError, match=r"shape \(1, 3\)"):
        _measurement(_settings((Detector.DE_1,)), np.array([1.0, 2.0, 3.0]), detector_data)


@pytest.mark.parametrize(
    "measurement_detectors",
    [(Detector.DE_2,), (Detector.DE_2, Detector.DE_1)],
)
def test_measurement_detectors_must_match_settings_identity_and_order(measurement_detectors):
    settings = _settings((Detector.DE_1, Detector.DE_2))
    with pytest.raises(ValueError, match="identity and order"):
        _measurement(
            settings, np.array([1.0]), np.zeros((len(measurement_detectors), 1)), detectors=measurement_detectors
        )


def test_measurement_owns_defensive_read_only_array_copies():
    settings = _settings((Detector.DE_3, Detector.DE_1))
    wavelengths, detector_data = np.array([1500.0, 1501.0]), np.array([[-30.0, -31.0], [-10.0, -11.0]])
    measurement = _measurement(settings, wavelengths, detector_data)
    wavelengths[0] = 999.0
    detector_data[0, 0] = 999.0
    np.testing.assert_array_equal(measurement.wavelengths_nm, [1500.0, 1501.0])
    np.testing.assert_array_equal(measurement.detector_data, [[-30.0, -31.0], [-10.0, -11.0]])
    with pytest.raises(ValueError):
        measurement.wavelengths_nm[0] = 0
    with pytest.raises(ValueError):
        measurement.detector_data[0, 0] = 0


def test_empty_wavelength_scan_and_naive_timestamp_rejected():
    measurement = _measurement(_settings((Detector.DE_3, Detector.DE_1)), np.array([]), np.empty((2, 0)))
    assert measurement.wavelengths_nm.shape == (0,) and measurement.detector_data.shape == (2, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        _measurement(_settings(), np.array([1.0]), np.array([[-1.0]]), completed_at_utc=datetime(2026, 1, 1))
