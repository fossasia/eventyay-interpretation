from django.db import models
from django.utils.translation import gettext_lazy as _
from eventyay.base.models import LoggedModel

from .fields import EncryptedTextField


class RoomInterpretation(LoggedModel):
    """Per-room interpretation configuration and session state.

    Each room selects its own interpreter backend and runs sessions
    independently. Event-level settings store interpreter sign-in credentials
    and the feature toggle (see :mod:`interpretation.settings` and
    :mod:`interpretation.interpreter_credentials`).
    """

    INTERPRETER_NONE = "none"
    INTERPRETER_SUSI = "susi"
    INTERPRETER_VOXBENTO = "voxbento"
    INTERPRETER_MANUAL = "manual"
    INTERPRETER_CHOICES = (
        (INTERPRETER_NONE, _("None")),
        (INTERPRETER_SUSI, _("SUSI Translator")),
        (INTERPRETER_VOXBENTO, _("VoxBento Console")),
        (INTERPRETER_MANUAL, _("Manual / Custom Streams")),
    )

    STATUS_IDLE = "idle"
    STATUS_RUNNING = "running"
    # Legacy DB values; normalized to idle on read/write.
    STATUS_STOPPED = "stopped"
    STATUS_ERROR = "error"
    STATUS_CHOICES = (
        (STATUS_IDLE, _("Idle")),
        (STATUS_RUNNING, _("Running")),
    )

    room = models.OneToOneField(
        "base.Room",
        on_delete=models.CASCADE,
        related_name="interpretation",
    )
    interpreter = models.CharField(
        verbose_name=_("Interpreter"),
        max_length=32,
        choices=INTERPRETER_CHOICES,
        default=INTERPRETER_NONE,
    )
    room_enabled = models.BooleanField(
        verbose_name=_("Interpretation enabled for room"),
        default=False,
        help_text=_("When enabled, this room can run interpretation using the selected interpreter."),
    )
    stream_url = models.URLField(
        verbose_name=_("Stream URL"),
        blank=True,
        help_text=_(
            "Stream URL that the interpreter will ingest (YouTube, HLS, Vimeo, …). "
            "Defaults from the room configuration when empty."
        ),
    )
    source_language = models.CharField(
        verbose_name=_("Source language"),
        max_length=20,
        blank=True,
        help_text=_("Spoken language of the stream, e.g. 'en'."),
    )
    target_languages = models.JSONField(
        verbose_name=_("Target languages"),
        default=list,
        blank=True,
        help_text=_("Languages to translate into, e.g. ['de', 'fr']."),
    )
    enable_transcription = models.BooleanField(
        verbose_name=_("Enable transcription"),
        default=False,
    )
    transcription_provider = models.CharField(
        verbose_name=_("Transcription provider"),
        max_length=50,
        blank=True,
    )
    transcription_model = models.CharField(
        verbose_name=_("Transcription model"),
        max_length=50,
        blank=True,
    )
    enable_translation = models.BooleanField(
        verbose_name=_("Enable translation"),
        default=False,
    )
    translation_provider = models.CharField(
        verbose_name=_("Translation provider"),
        max_length=50,
        blank=True,
    )
    translation_model = models.CharField(
        verbose_name=_("Translation model"),
        max_length=50,
        blank=True,
    )
    backend_config = models.JSONField(
        verbose_name=_("Backend config"),
        default=dict,
        blank=True,
    )
    voxbento_state = models.JSONField(
        default=dict,
        blank=True,
        editable=False,
        help_text=_("What eventyay and VoxBento last agreed on for this room. See room_sync.py."),
    )
    backend_session_id = models.CharField(
        verbose_name=_("Backend session ID"),
        max_length=64,
        blank=True,
        help_text=_("Session/tenant ID returned by the active interpreter backend."),
    )
    status = models.CharField(
        verbose_name=_("Status"),
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_IDLE,
    )
    language_streams = models.JSONField(
        verbose_name=_("Language streams"),
        default=list,
        blank=True,
        help_text=_("Attendee audio translation channels (YouTube ID or WHEP URL per language)."),
    )

    class Meta:
        verbose_name = _("Room interpretation")
        verbose_name_plural = _("Room interpretations")

    def __str__(self):
        return f"RoomInterpretation(room={self.room_id}, interpreter={self.interpreter}, status={self.status})"


class VoxbentoOAuthGrant(LoggedModel):
    """Stores OAuth2 tokens for VoxBento integration per event."""

    event = models.OneToOneField(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="voxbento_oauth_grant",
    )
    access_token = EncryptedTextField(null=True, blank=True)
    refresh_token = EncryptedTextField(null=True, blank=True)
    scopes = models.CharField(max_length=255, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    webhook_subscription_id = models.CharField(max_length=255, null=True, blank=True)
    webhook_secret_key = EncryptedTextField(null=True, blank=True)

    openai_api_key = EncryptedTextField(null=True, blank=True)
    deepgram_api_key = EncryptedTextField(null=True, blank=True)
    nvidia_api_key = EncryptedTextField(null=True, blank=True)
    elevenlabs_api_key = EncryptedTextField(null=True, blank=True)
    translation_openai_api_key = EncryptedTextField(null=True, blank=True)
    openrouter_api_key = EncryptedTextField(null=True, blank=True)
    gemini_api_key = EncryptedTextField(null=True, blank=True)
    anthropic_api_key = EncryptedTextField(null=True, blank=True)
    groq_api_key = EncryptedTextField(null=True, blank=True)

    # Tells an event that was deleted in VoxBento and made again from the one we synced with.
    voxbento_event_id = models.CharField(max_length=64, blank=True, default="", editable=False)

    needs_reauth = models.BooleanField(default=False)
    is_disconnected = models.BooleanField(default=False)
    webhook_scope_denied = models.BooleanField(default=False)
    webhook_subscription_failed = models.BooleanField(default=False)
    event_provisioned = models.BooleanField(default=False)
    event_provisioning_failed = models.BooleanField(default=False)

    class Meta:
        verbose_name = _("VoxBento OAuth Grant")
        verbose_name_plural = _("VoxBento OAuth Grants")


class RoomSyncStatus(models.Model):
    """Whether the last VoxBento sync of one room failed, and why.

    Only rows for rooms that failed are kept: a room's own successful sync deletes its row.
    """

    room = models.OneToOneField(
        "base.Room",
        on_delete=models.CASCADE,
        related_name="voxbento_sync_status",
    )
    reason = models.CharField(max_length=255, blank=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Room sync status")
        verbose_name_plural = _("Room sync statuses")

    def __str__(self):
        return f"RoomSyncStatus(room={self.room_id}, reason={self.reason!r})"
