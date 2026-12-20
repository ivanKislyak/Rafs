from django import forms
from django.core.validators import MaxValueValidator, RegexValidator
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import Review as ReviewModel


class RatingRangeInput(forms.NumberInput):
    input_type = "range"


RATING_RANGE_ATTRS = {
    "class": "category-range form-range",
    "min": "0.0",
    "max": "10.0",
    "step": "0.1",
}

OPTIONAL_RATING_RANGE_ATTRS = {
    **RATING_RANGE_ATTRS,
    "disabled": True,
}

LANG_CHOICES = (
        ('en', 'English'),
        ('ru', 'Русский'),
        ('uk', 'Українська'),
        ('kk', 'Қазақша'),
        ('es', 'Español'),
        ('de', 'Deutsch'),
    )

class MovieFilterForm(forms.Form):
    main_widget = forms.TextInput(
        attrs={"class": "filter-input", "placeholder": _("Enter a title...")}
    )
    year_from_widget = forms.NumberInput(attrs={"class": "filter-input", "placeholder": "1888", })
    year_to_widget = forms.NumberInput(attrs={"class": "filter-input", })
    min_rate_widget = forms.NumberInput(attrs={"class": "filter-input", "placeholder": "0-10", })

    query = forms.CharField(required=False, min_length=2, max_length=80, help_text=_("For example, Fight Club"), label=_("Movie title"), widget=main_widget)
    min_rating = forms.DecimalField(decimal_places=1, required=False, min_value=1.0, max_value=10.0, label=_("Minimum rating"), widget=min_rate_widget)
    year_from = forms.IntegerField(required=False, min_value=1888, label=_("Year from"), widget=year_from_widget)
    year_to = forms.IntegerField(required=False, min_value=1888, label=_("Year to"), widget=year_to_widget)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Counted for every form, not once at import: the nightly import brings titles up to 30 days ahead.
        current_year = timezone.localdate().year
        max_year = current_year + 1
        for name in ("year_from", "year_to"):
            field = self.fields[name]
            field.max_value = max_year
            field.validators.append(MaxValueValidator(max_year))
            field.widget.attrs["max"] = max_year
        self.fields["year_to"].widget.attrs["placeholder"] = str(current_year)

    def clean(self):
        cleaned_data = super().clean()

        year_from = cleaned_data.get("year_from")
        year_to = cleaned_data.get("year_to")

        if (
                year_from is not None
                and year_to is not None
                and year_to < year_from
        ):
            self.add_error(
                "year_to",
                _("Year to cannot be earlier than year from"),
            )

        return cleaned_data


class ReviewForm(forms.ModelForm):
    OPTIONAL_RATING_FIELDS = (
        ("idea_rating", "use_idea_rating"),
        ("execution_rating", "use_execution_rating"),
        ("characters_rating", "use_characters_rating"),
        ("sound_rating", "use_sound_rating"),
    )

    use_idea_rating = forms.BooleanField(
        required=False,
        label=_("Include"),
        widget=forms.CheckboxInput(
            attrs={
                "class": "review-rating-toggle-input",
                "aria-controls": "id_idea_rating",
            }
        ),
    )
    use_execution_rating = forms.BooleanField(
        required=False,
        label=_("Include"),
        widget=forms.CheckboxInput(
            attrs={
                "class": "review-rating-toggle-input",
                "aria-controls": "id_execution_rating",
            }
        ),
    )
    use_characters_rating = forms.BooleanField(
        required=False,
        label=_("Include"),
        widget=forms.CheckboxInput(
            attrs={
                "class": "review-rating-toggle-input",
                "aria-controls": "id_characters_rating",
            }
        ),
    )
    use_sound_rating = forms.BooleanField(
        required=False,
        label=_("Include"),
        widget=forms.CheckboxInput(
            attrs={
                "class": "review-rating-toggle-input",
                "aria-controls": "id_sound_rating",
            }
        ),
    )

    class Meta:
        model = ReviewModel
        fields = [
            "rating",
            "idea_rating",
            "execution_rating",
            "characters_rating",
            "sound_rating",
            "text",
            "contains_spoiler",
        ]
        labels = {
            "rating": _("Overall impression"),
            "idea_rating": _("Concept"),
            "execution_rating": _("Execution"),
            "characters_rating": _("Characters"),
            "sound_rating": _("Sound design"),
            "text": _("Review text"),
            "contains_spoiler": _("Contains spoilers"),
        }
        help_texts = {
            "rating": _("The overall rating is required. Other criteria are optional."),
            "text": _("Share your impressions of the movie"),
        }
        widgets = {
            "rating": RatingRangeInput(attrs=RATING_RANGE_ATTRS),
            "idea_rating": RatingRangeInput(attrs=OPTIONAL_RATING_RANGE_ATTRS),
            "execution_rating": RatingRangeInput(attrs=OPTIONAL_RATING_RANGE_ATTRS),
            "characters_rating": RatingRangeInput(attrs=OPTIONAL_RATING_RANGE_ATTRS),
            "sound_rating": RatingRangeInput(attrs=OPTIONAL_RATING_RANGE_ATTRS),
            "text": forms.Textarea(
                attrs={
                    "class": "review-input review-textarea",
                    "rows": 5,
                    "placeholder": _("Your opinion of the movie..."),
                }
            ),
            "contains_spoiler": forms.CheckboxInput(attrs={"class": "review-checkbox"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if not self.is_bound and self.instance.pk:
            for rating_name, toggle_name in self.OPTIONAL_RATING_FIELDS:
                self.fields[toggle_name].initial = (
                    getattr(self.instance, rating_name) is not None
                )

    @property
    def optional_ratings(self):
        return [
            (self[rating_name], self[toggle_name])
            for rating_name, toggle_name in self.OPTIONAL_RATING_FIELDS
        ]

    def clean(self):
        cleaned_data = super().clean()

        for rating_name, toggle_name in self.OPTIONAL_RATING_FIELDS:
            if not cleaned_data.get(toggle_name):
                cleaned_data[rating_name] = None

        return cleaned_data


SEARCH_SOURCES = (
    ("tmdb", _("TMDB")),
    ("wikidata", _("Wikidata (fallback)")),
)
QID_VALIDATOR = RegexValidator(r"^Q[1-9]\d{0,11}$", _("Enter a Wikidata ID such as Q83495."))


class WikidataSearchForm(forms.Form):
    query = forms.CharField(required=True, min_length=2, max_length=200)
    lang = forms.ChoiceField(choices=LANG_CHOICES)
    # Optional so old links without it keep working: TMDB is the default source.
    source = forms.ChoiceField(choices=SEARCH_SOURCES, required=False)

    def clean_source(self):
        return self.cleaned_data.get("source") or "tmdb"


class StaffImportForm(forms.Form):
    """POST body of the staff import buttons; next is where to return on an error."""

    next = forms.CharField(required=False, max_length=2000)


class TmdbImportForm(StaffImportForm):
    media_type = forms.ChoiceField(choices=(("movie", "movie"), ("tv", "tv")))
    tmdb_id = forms.IntegerField(min_value=1, max_value=2**31 - 1)


class QidImportForm(StaffImportForm):
    qid = forms.CharField(max_length=20)

    def clean_qid(self):
        # Normalise first ("q123 " is fine), then validate the canonical form.
        value = self.cleaned_data["qid"].strip().upper()
        QID_VALIDATOR(value)
        return value
