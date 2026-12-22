from __future__ import annotations

from django.templatetags.static import static
from django.utils.translation import gettext_lazy as _

from ..models import RoomInterpretation
from .base import InterpreterBackend


class ManualBackend(InterpreterBackend):
    id = RoomInterpretation.INTERPRETER_MANUAL
    label = _("Manual / Custom Streams")

    def logo_url(self) -> str:
        return static("interpretation/img/manual-mark.svg")

    def badge(self) -> str:
        return self.id

    def is_configured(self, event) -> bool:
        return True

    def start(self, event, interpretation, *, stream_url: str) -> str:
        raise ValueError("Cannot start an automated session for manual streams.")

    def stop(self, event, interpretation) -> None:
        return None
