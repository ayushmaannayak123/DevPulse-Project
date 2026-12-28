"""Importing fakes first also points the app at a throwaway database before anything loads its settings."""
from tests.fakes import client, fresh_state  # noqa: F401
