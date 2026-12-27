"""Reject reverse plans before Django executes any migration operations."""

from django.core.management.base import CommandError


def reject_backward_plan(sender, *, plan, **kwargs):
    if any(backwards for migration, backwards in plan):
        raise CommandError("Forward-only migration policy: backward plans are prohibited")
