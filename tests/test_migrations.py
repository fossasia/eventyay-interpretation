"""Check that the models and the migrations agree."""

from io import StringIO

import pytest
from django.core.management import call_command


@pytest.mark.django_db
def test_models_have_no_missing_migrations():
    output = StringIO()
    try:
        call_command("makemigrations", "interpretation", "--check", "--dry-run", stdout=output)
    except SystemExit:
        pytest.fail(f"interpretation models have changes without a migration:\n{output.getvalue()}")
