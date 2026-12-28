"""Reusable queryset methods for the movies app.

Do not import movies.models here: models.py imports this module.
"""
from typing import Self

from django.db import models


class ReviewQuerySet(models.QuerySet):
    """Extra methods of Review.objects. They chain in any order."""

    def with_text(self) -> Self:
        """Reviews that have text. A bare rating is stored with text=""."""
        return self.exclude(text="")
