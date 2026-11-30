#  Copyright (c) 2026 by Lukas Behammer
#  University of Augsburg
#  Department of Computer Science
#  Chair of Informatics for Medical Technology
#
#  SPDX-License-Identifier: BSD-3-Clause

import sounddevice
from click.testing import CliRunner

import pytermite.cli as pytermite_cli

DEVICES = [
    {
        "index": 0,
        "name": "Mic",
        "max_input_channels": 2,
        "max_output_channels": 0,
        "default_samplerate": 44100.0,
    },
    {
        "index": 1,
        "name": "Speakers",
        "max_input_channels": 0,
        "max_output_channels": 2,
        "default_samplerate": 48000.0,
    },
]


def _patch(monkeypatch, devices=DEVICES):
    monkeypatch.setattr(sounddevice, "query_devices", lambda: devices)
    monkeypatch.setattr(sounddevice.default, "device", (0, 1), raising=False)


def test_list_audio_devices_all(monkeypatch):
    _patch(monkeypatch)
    result = CliRunner().invoke(pytermite_cli.cli, ["list-audio-devices"])
    assert result.exit_code == 0
    assert "Mic" in result.output
    assert "Speakers" in result.output


def test_list_audio_devices_output_only(monkeypatch):
    _patch(monkeypatch)
    result = CliRunner().invoke(
        pytermite_cli.cli, ["list-audio-devices", "--kind", "output"]
    )
    assert result.exit_code == 0
    assert "Speakers" in result.output
    assert "Mic" not in result.output


def test_list_audio_devices_none(monkeypatch):
    _patch(monkeypatch, devices=[])
    result = CliRunner().invoke(pytermite_cli.cli, ["list-audio-devices"])
    assert result.exit_code == 0
    assert "No audio devices found." in result.output
