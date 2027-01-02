"""Regression tests for error handling in room interpretation views."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory
from rest_framework.exceptions import ValidationError as DRFValidationError

from interpretation.models import RoomInterpretation, VoxbentoOAuthGrant
from interpretation.views import InterpretationRoomSettings, _validation_error_message


def test_validation_error_message_extracts_detail():
    assert _validation_error_message(DRFValidationError({"module_config": ["French is live"]})) == "French is live"
    assert _validation_error_message(DRFValidationError({"outer": {"inner": ["Nested error"]}})) == "Nested error"
    assert _validation_error_message(DRFValidationError(["Single error"])) == "Single error"
    assert _validation_error_message(DRFValidationError("Plain error")) == "Plain error"


@pytest.mark.django_db
def test_apply_room_configure_form_handles_drf_validation_error(event, room):
    event.settings.set("interpretation_voxbento_base_url", "https://voxbento.example")
    VoxbentoOAuthGrant.objects.create(event=event, access_token="tok", is_disconnected=False)

    request = RequestFactory().post(
        "/",
        {
            f"room-{room.pk}-interpreter": RoomInterpretation.INTERPRETER_VOXBENTO,
            f"room-{room.pk}-room_enabled": "on",
        },
    )
    request.event = event

    view = InterpretationRoomSettings()
    view.request = request

    with patch(
        "interpretation.views.update_room_interpretation",
        side_effect=DRFValidationError({"module_config": ["French booth is live"]}),
    ):
        interpretation, error = view._apply_room_configure_form(request, room, event, f"room-{room.pk}")

    assert interpretation is None
    assert error == "French booth is live"


@pytest.mark.django_db
def test_handle_room_save_marks_invalid_api_key_case_insensitively(event, room):
    request = RequestFactory().post("/", {f"room-{room.pk}-interpreter": RoomInterpretation.INTERPRETER_NONE})
    request.event = event

    view = InterpretationRoomSettings()
    view.request = request
    captured_invalid = []

    def fake_context_data():
        return {"rooms": [{"room": room, "configure_form": None, "expanded": False}]}

    def capture_form(*args, **kwargs):
        captured_invalid.append(kwargs.get("invalid_api_keys"))
        return MagicMock()

    with (
        patch.object(
            view,
            "_apply_room_configure_form",
            side_effect=[
                (None, "The API key for Openai is invalid, expired, or revoked."),
                (None, "The API key for Anthropic (Translation) is invalid, expired, or revoked."),
            ],
        ),
        patch.object(view, "get_context_data", side_effect=fake_context_data),
        patch("interpretation.views.messages.error"),
        patch("interpretation.views.RoomConfigureForm", side_effect=capture_form),
        patch("django.shortcuts.render", return_value=SimpleNamespace(status_code=200)),
    ):
        view._handle_room_save(request, room, event, f"room-{room.pk}", "/ok")
        view._handle_room_save(request, room, event, f"room-{room.pk}", "/ok")

    assert captured_invalid == [{"openai": True}, {"anthropic": True}]


@pytest.mark.django_db
def test_handle_room_save_reports_sync_booths_exception(event, room):
    from interpretation.room_sync import ActiveSessionConflict

    request = RequestFactory().post("/")
    request.event = event
    view = InterpretationRoomSettings()
    view.request = request
    interp = SimpleNamespace(interpreter=RoomInterpretation.INTERPRETER_VOXBENTO)
    backend = MagicMock()
    conflict = ActiveSessionConflict("French booth is live")
    wrapper = Exception("French booth is live")
    wrapper.__cause__ = conflict
    backend.sync_booths.side_effect = wrapper

    with (
        patch.object(view, "_apply_room_configure_form", return_value=(interp, None)),
        patch("interpretation.views.is_interpreter_configured", return_value=True),
        patch("interpretation.views.get_backend", return_value=backend),
        patch("interpretation.views.messages.error") as err_msg,
    ):
        resp = view._handle_room_save(request, room, event, f"room-{room.pk}", "/ok")

    assert resp.status_code == 302
    shown = err_msg.call_args.args[1]
    assert "Saved interpretation settings locally" in shown
    assert "French booth is live" in shown


@pytest.mark.django_db
def test_handle_room_save_logs_unexpected_sync_booths_exception(event, room):
    request = RequestFactory().post("/")
    request.event = event
    view = InterpretationRoomSettings()
    view.request = request
    interp = SimpleNamespace(interpreter=RoomInterpretation.INTERPRETER_VOXBENTO)
    backend = MagicMock()
    backend.sync_booths.side_effect = Exception("AttributeError: 'list' object has no attribute 'get'")

    with (
        patch.object(view, "_apply_room_configure_form", return_value=(interp, None)),
        patch("interpretation.views.is_interpreter_configured", return_value=True),
        patch("interpretation.views.get_backend", return_value=backend),
        patch("interpretation.views.logger.exception") as log_exc,
        patch("interpretation.views.messages.error") as err_msg,
    ):
        resp = view._handle_room_save(request, room, event, f"room-{room.pk}", "/ok")

    assert resp.status_code == 302
    log_exc.assert_called_once()
    shown = err_msg.call_args.args[1]
    assert "Saved interpretation settings locally" in shown
    assert "AttributeError" not in shown


@pytest.mark.django_db
def test_handle_room_clear_handles_drf_validation_error(event, room):
    request = RequestFactory().post("/")
    request.event = event
    view = InterpretationRoomSettings()
    view.request = request

    with (
        patch(
            "interpretation.views.clear_room_interpretation_setup",
            side_effect=DRFValidationError({"module_config": ["Booth is active"]}),
        ),
        patch("interpretation.views.messages.error") as err_msg,
    ):
        resp = view._handle_room_clear(request, room, event, "/ok")

    assert resp.status_code == 302
    err_msg.assert_called_once_with(request, "Booth is active")


@pytest.mark.django_db
def test_handle_room_clear_rolls_back_on_live_booth_conflict(event, room):
    from interpretation.room_sync import ActiveSessionConflict

    interp = RoomInterpretation.objects.create(
        room=room,
        interpreter=RoomInterpretation.INTERPRETER_VOXBENTO,
        room_enabled=True,
    )
    event.settings.set("interpretation_enabled", True)

    request = RequestFactory().post("/")
    request.event = event
    view = InterpretationRoomSettings()
    view.request = request

    with (
        patch(
            "interpretation.signals._do_sync_single_room_to_voxbento",
            side_effect=ActiveSessionConflict("Booth is currently live"),
        ),
        patch("interpretation.signals.threading.Timer"),
        patch("interpretation.views.messages.error") as err_msg,
    ):
        resp = view._handle_room_clear(request, room, event, "/ok")

    assert resp.status_code == 302
    err_msg.assert_called_once_with(request, "Booth is currently live")
    interp.refresh_from_db()
    assert interp.interpreter == RoomInterpretation.INTERPRETER_VOXBENTO
    assert interp.room_enabled is True
