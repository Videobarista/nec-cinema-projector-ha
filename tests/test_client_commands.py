"""Tests for every projector command and the edges of the connection."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.nec_cinema.client import (
    NecClient,
    NecConnectionError,
    NecError,
    NecNakError,
    NecProjector,
)
from custom_components.nec_cinema.protocol import (
    HEADER_LENGTH,
    Response,
    build_frame,
    data_length,
    parse_frame,
)

from .conftest import HOST, PORT
from .test_client import _frame, _link, _projector, _response

# --------------------------------------------------------------- commands

# Command, arguments, the request it must send.
COMMANDS: list[tuple[str, tuple[Any, ...], tuple[Any, ...]]] = [
    ("power_on", (), (0x02, 0x00)),
    ("power_off", (), (0x02, 0x01)),
    ("douser_close", (), (0x02, 0x16)),
    ("douser_open", (), (0x02, 0x17)),
    ("picture_mute_on", (), (0x02, 0x10)),
    ("picture_mute_off", (), (0x02, 0x11)),
    ("select_port", (0x3B,), (0x02, 0x03, bytes((0x05, 0x3B)))),
    ("select_title", (12,), (0x02, 0x03, bytes((0x00, 12)))),
    ("select_macro", (3,), (0x02, 0x03, bytes((0x06, 2)))),
    ("lens_control", ("focus", 0xFD), (0x02, 0x18, bytes((0x01, 0xFD)))),
]


@pytest.mark.parametrize(("method", "args", "request_args"), COMMANDS)
async def test_commands_send_their_request(
    method: str, args: tuple[Any, ...], request_args: tuple[Any, ...]
) -> None:
    """Every command goes out as the documented request."""
    projector, request = _projector(_response(0x22, request_args[1], b"\x00"))
    await getattr(projector, method)(*args)
    request.assert_awaited_once_with(*request_args)


async def test_input_switch_error() -> None:
    """INPUT SW CHANGE answering a switching error is a refusal."""
    projector, _request = _projector(_response(0x22, 0x03, b"\x01"))
    with pytest.raises(NecNakError, match="switching error"):
        await projector.select_port(0x1A)


# Method, arguments, data the projector answers with, the expected result.
QUERIES: list[tuple[str, tuple[Any, ...], bytes, Any]] = [
    ("projector_info", (), bytes((0x0C, 0x07, 0x0A)), ((0x0C, 0x07, 0x0A), None)),
    (
        "projector_info",
        (),
        bytes((0x0C, 0x0C, 0x0F)) + bytes(13) + b"\x02",
        ((0x0C, 0x0C, 0x0F), 0x02),
    ),
    ("available_ports", (), bytes((3, 0x1A, 0x1B, 0x3B)), [0x1A, 0x1B, 0x3B]),
    ("available_ports", (), b"", []),
    ("thermal_sensor_count", (), bytes((0x00, 0x03, 6)), 6),
    ("thermal_sensor_count", (), b"\x00", 0),
    ("thermal_sensor_name", (2,), bytes(16) + b"\x05DMD-B", "DMD-B"),
    ("thermal_sensor_name", (2,), bytes(16) + b"\x00\x00", "Sensor 3"),
    ("thermal_sensor_name", (2,), b"\x00", "Sensor 3"),
    ("mute_status", (), b"\x81", {"douser_closed": True, "picture_mute": False}),
    ("mute_status", (), b"\x01", {"douser_closed": False, "picture_mute": True}),
    (
        "input_status",
        (),
        bytes((0x01, 0x02, 0x04, 0x0C, 0x00, 0x01)),
        {"switching": True, "signal_number": 2, "port_key": (0x04, 0x0C), "test_pattern": True},
    ),
    (
        "current_title",
        (),
        bytes((0xE6, 10, 0, 7)) + b"2D Flat",
        {"title_number": 10, "preset_number": 1, "title_name": "2D Flat"},
    ),
    (
        "current_title",
        (),
        bytes((0xE6, 255, 255, 0)),
        {"title_number": None, "preset_number": None, "title_name": ""},
    ),
    ("error_numbers", (), bytes((0x00, 2, 0x90, 0x01, 0x2C, 0x01)), [400, 300]),
    ("error_numbers", (), b"\x00", []),
    ("error_string", (400,), bytes((0x00, 0x90, 0x01, 6)) + b"Enigma", "Enigma"),
    ("error_string", (400,), bytes((0x00, 0x90, 0x01, 0)) + b"\x00", "Error 400"),
    ("error_string", (400,), b"\x00", "Error 400"),
    ("lamp_info_modern", (), bytes((0x1E, 0xD2, 0x04)), {"hours": 1234}),
    (
        "lamp_info_modern",
        (),
        bytes((0x1E, 0xF0, 0x04, 0xC4, 0x09, 50, 0x95, 0x02))
        + bytes((0x20, 0x07, 0xC4, 0x09, 28, 0xA0, 0x03)),
        {
            "hours": 1264,
            "warning_hours": 2500,
            "remaining": 50,
            "strikes": 661,
            "lamp2_hours": 1824,
            "lamp2_warning_hours": 2500,
            "lamp2_remaining": 28,
            "lamp2_strikes": 928,
        },
    ),
    ("light_hours_legacy", (), (3600 * 1234).to_bytes(4, "little"), 1234.0),
    ("light_power", (), bytes((0x1C, 0, 0, 0)) + (987).to_bytes(2, "little"), 98.7),
    ("light_power", (), bytes((0x1C, 0, 0, 0)) + (9870).to_bytes(2, "little"), 98.7),
    ("light_power", (), b"\x1c", None),
    (
        "lamp_output",
        (),
        bytes((0x00, 0xA4, 0x06, 0x3C, 0x00, 0x1B, 0x01)),
        {"watt": 1700.0, "ampere": 60.0, "volt": 28.3},
    ),
    ("light_mode", (), bytes((0x11, 0x02)), 0x02),
    ("temperature_modern", (1,), bytes((0x20, 0x03, 0x01)) + (315).to_bytes(2, "little"), 31.5),
    ("temperature_modern", (1,), bytes((0x20, 0x03, 0x01, 0xFF, 0x7F)), None),
    ("temperature_modern", (1,), b"\x20", None),
    (
        "temperatures_legacy",
        (3,),
        bytes((0xE4,)) + (315).to_bytes(2, "little") + bytes((0xFF, 0x7F)),
        [31.5, None, None],
    ),
]


@pytest.mark.parametrize(("method", "args", "data", "expected"), QUERIES)
async def test_queries_decode_the_answer(
    method: str, args: tuple[Any, ...], data: bytes, expected: Any
) -> None:
    """Every status request decodes what the projector answered."""
    projector, _request = _projector(_response(0x20, 0x85, data))
    assert await getattr(projector, method)(*args) == expected


@pytest.mark.parametrize(
    "method",
    [
        "projector_info",
        "running_status",
        "mute_status",
        "input_status",
        "current_title",
        "lamp_info_modern",
        "light_hours_legacy",
        "lamp_output",
        "lamp_mode",
        "light_mode",
    ],
)
async def test_short_answers_are_errors(method: str) -> None:
    """An answer too short to hold the fields is not guessed at."""
    projector, _request = _projector(_response(0x20, 0x85, b""))
    with pytest.raises(NecError, match="short"):
        await getattr(projector, method)()


async def test_short_lamp_mode_set_answer() -> None:
    """LAMP MODE SET without a result byte is an error."""
    projector, _request = _projector(_response(0x23, 0xB1, b"\xd8"))
    with pytest.raises(NecError, match="short lamp mode response"):
        await projector.set_lamp_mode(0x01)


async def test_running_status_fields() -> None:
    """RUNNING STATUS REQUEST decodes the dual lamp fields too."""
    data = bytes((0x01, 0x01, 0x01, 0x00, 0x00, 0x04, 0, 0, 0, 0x03, 0x00, 0x01)) + (
        (300).to_bytes(2, "little") + (42).to_bytes(2, "little")
    )
    projector, _request = _projector(_response(0x20, 0x85, data))
    status = await projector.running_status()
    assert status["external_control"] is True
    assert status["power_on"] is True
    assert status["process_status"] == 0x04
    assert status["lamps"] == 0x03
    assert status["lamp_mode"] == 0x01
    assert status["cooling_remaining"] == 300
    assert status["lockout_remaining"] == 42


@pytest.mark.parametrize(("answer", "refused"), [(b"\x12\x00", False), (b"\x12\x01", True)])
async def test_set_light_mode(answer: bytes, refused: bool) -> None:
    """LAMP CONTROL MODE SET reports a mode the projector would not take."""
    projector, request = _projector(_response(0x23, 0x2F, answer))
    if refused:
        with pytest.raises(NecNakError, match="light control mode"):
            await projector.set_light_mode(0x01)
    else:
        await projector.set_light_mode(0x01)
    request.assert_awaited_once_with(0x03, 0x2F, bytes((0x12, 0x01)))


# ------------------------------------------------------------- connection


async def test_nak_is_raised_with_its_reason() -> None:
    """A NAK answer is raised with the decoded reason; the link stays open."""
    with _link() as (client, reader, writer):
        reader.feed_data(_frame(0xA2, 0x17, bytes((0x02, 0x03))))
        with pytest.raises(NecNakError) as raised:
            await NecProjector(client).douser_open()
        assert raised.value.code == (0x02, 0x03)
        writer.close.assert_not_called()
        assert client.connected


async def test_connection_refused() -> None:
    """A projector that refuses the connection is reported with its address."""
    with (
        patch(
            "custom_components.nec_cinema.client.asyncio.open_connection",
            AsyncMock(side_effect=ConnectionRefusedError("refused")),
        ),
        pytest.raises(NecConnectionError, match=f"cannot connect to {HOST}:{PORT}: refused"),
    ):
        await NecProjector(NecClient(HOST, PORT)).power_on()


async def test_connect_timeout_is_described() -> None:
    """A timeout carries no text of its own, so the time limit is named."""
    with (
        patch(
            "custom_components.nec_cinema.client.asyncio.open_connection",
            AsyncMock(side_effect=TimeoutError()),
        ),
        pytest.raises(NecConnectionError, match="no answer within 8 s"),
    ):
        await NecProjector(NecClient(HOST, PORT)).power_on()


async def test_unnamed_error_is_described() -> None:
    """An OS error without text is named by its type."""
    with (
        patch(
            "custom_components.nec_cinema.client.asyncio.open_connection",
            AsyncMock(side_effect=ConnectionResetError()),
        ),
        pytest.raises(NecConnectionError, match="ConnectionResetError"),
    ):
        await NecProjector(NecClient(HOST, PORT)).power_on()


async def test_send_failure_closes_the_link() -> None:
    """A send that fails drops the connection, so the next request reconnects."""
    with _link() as (client, _reader, writer):
        writer.drain.side_effect = BrokenPipeError("broken pipe")
        with pytest.raises(NecConnectionError, match="send failed: broken pipe"):
            await NecProjector(client).power_on()
        writer.close.assert_called_once()
        assert not client.connected


async def test_projector_hangs_up() -> None:
    """A connection closed halfway through an answer is a lost connection."""
    with _link() as (client, reader, _writer):
        reader.feed_data(b"\x20\x85")
        reader.feed_eof()
        with pytest.raises(NecConnectionError, match="connection closed by projector"):
            await NecProjector(client).model_name()


async def test_read_timeout() -> None:
    """No answer within the read timeout is a lost connection."""
    with _link(timeout=0.01) as (client, _reader, _writer):
        with pytest.raises(NecConnectionError, match="no response: no answer within 0.01 s"):
            await NecProjector(client).model_name()


async def test_bad_checksum() -> None:
    """A damaged frame is refused, and the link is reset."""
    frame = bytearray(_frame(0x20, 0x85, b"NC-Series\x00"))
    frame[-1] ^= 0xFF
    with _link() as (client, reader, writer):
        reader.feed_data(bytes(frame))
        with pytest.raises(NecError, match="checksum mismatch"):
            await NecProjector(client).model_name()
        writer.close.assert_called_once()


async def test_connection_is_reused() -> None:
    """Requests in a row share one connection."""
    with _link() as (client, reader, _writer):
        opened = asyncio.open_connection
        reader.feed_data(_frame(0x22, 0x00, b""))
        reader.feed_data(_frame(0x22, 0x01, b""))
        await NecProjector(client).power_on()
        await NecProjector(client).power_off()
        assert opened.await_count == 1  # type: ignore[attr-defined]


async def test_no_connection_after_connect() -> None:
    """A connect that leaves no stream behind is a lost connection, not a crash."""
    client = NecClient(HOST, PORT)
    with (
        patch.object(client, "_connect", AsyncMock()),
        pytest.raises(NecConnectionError, match="no connection available"),
    ):
        await NecProjector(client).power_on()


async def test_close_does_not_hang() -> None:
    """A socket that does not let go is aborted; an error on close is only logged."""
    with _link() as (client, reader, writer):
        reader.feed_data(_frame(0x22, 0x00, b""))
        await NecProjector(client).power_on()
        writer.wait_closed.side_effect = TimeoutError()
        await client.close()
        writer.transport.abort.assert_called_once()

    with _link() as (client, reader, writer):
        reader.feed_data(_frame(0x22, 0x00, b""))
        await NecProjector(client).power_on()
        writer.wait_closed.side_effect = OSError("gone")
        await client.close()
        assert not client.connected

    # Closing a client that never connected does nothing.
    await NecClient(HOST, PORT).close()


# ----------------------------------------------------------------- frames


def test_frame_round_trip() -> None:
    """A built frame parses back to what went in."""
    frame = build_frame(0x00, 0x85, b"\x01", projector_id=3)
    response = parse_frame(frame[:HEADER_LENGTH], frame[HEADER_LENGTH:])
    assert (response.id1, response.id2, response.projector_id, response.data) == (
        0x00,
        0x85,
        3,
        b"\x01",
    )
    assert data_length(frame[:HEADER_LENGTH]) == 1


def test_frame_too_long() -> None:
    """The protocol allows at most 4095 data bytes."""
    with pytest.raises(ValueError, match="too long"):
        build_frame(0x00, 0x85, bytes(0x1000))


@pytest.mark.parametrize(
    ("header", "tail", "message"),
    [
        (b"\x20\x85\x00", b"\x00", "bad header length"),
        (b"\x20\x85\x00\xc0\x02", b"\x00", "bad frame length"),
    ],
)
def test_malformed_frames(header: bytes, tail: bytes, message: str) -> None:
    """Frames of the wrong size are refused."""
    with pytest.raises(ValueError, match=message):
        parse_frame(header, tail)


@pytest.mark.parametrize(
    ("data", "text", "code"),
    [
        (bytes((0x02, 0x03)), "setting not possible", (0x02, 0x03)),
        (bytes((0x0F, 0x0F)), "error 0FH 0FH", (0x0F, 0x0F)),
        (b"", "unknown error", None),
    ],
)
def test_nak_reasons(data: bytes, text: str, code: tuple[int, int] | None) -> None:
    """A NAK is decoded to the documented reason, or its raw code."""
    response = Response(id1=0xA2, id2=0x17, projector_id=0, model_code=0, data=data)
    assert response.is_nak
    assert response.error_code == code
    assert text in response.error_text


def test_ack_is_not_a_nak() -> None:
    """An ordinary answer has no error code."""
    response = Response(id1=0x22, id2=0x17, projector_id=0, model_code=0, data=b"\x02\x03")
    assert not response.is_nak
    assert response.error_code is None
    assert response.error_text == "unknown error"


def test_projector_wraps_a_client() -> None:
    """The command layer keeps the client it was given."""
    client = MagicMock()
    assert NecProjector(client).client is client
