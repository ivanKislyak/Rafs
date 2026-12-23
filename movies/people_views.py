"""/people/<id>/: a person's photo and filmography by role."""

from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import get_language, ngettext

from core.images import tmdb_poster
from core.seo import PUBLIC_ORIGIN, public_image_url
from movies.models import Movie

from movies.movie_models import Person
from movies.services.people import (
    PHOTO_SIZE, ROLES_BY_KEY, TITLES_PER_PAGE, filmography, has_photo, is_indexable, person_name, person_roles,
    person_titles, with_role_counts,
)


def photo_src(person: Person) -> str:
    """A local upload first, then the TMDB portrait through our image proxy; empty when there is none."""
    if person.photo and person.photo.storage.exists(person.photo.name):
        return person.photo.url
    return tmdb_poster(person.photo_url, PHOTO_SIZE) if person.photo_url else ""


def describe(name: str, total: int, titles: list[Movie]) -> str:
    text = ngettext(
        "%(name)s – filmography on RAFS: %(count)s title",
        "%(name)s – filmography on RAFS: %(count)s titles",
        total,
    ) % {"name": name, "count": total}
    names = [title.safe_translation_getter("wikidata_name", any_language=True) or title.name for title in titles]
    if names:
        text += ", " + ngettext("including %(titles)s", "including %(titles)s", len(names)) % {
            "titles": ", ".join(names),
        }
    return text + "."


def person_json_ld(person: Person, name: str, image: str) -> dict:
    same_as = [f"https://www.wikidata.org/wiki/{person.wikidata_id}"]
    if person.tmdb_id:
        same_as.append(f"https://www.themoviedb.org/person/{person.tmdb_id}")
    data = {
        "@context": "https://schema.org",
        "@type": "Person",
        "name": name,
        "url": PUBLIC_ORIGIN + reverse("people:detail", args=[person.pk]),
        "sameAs": same_as,
    }
    if image:
        data["image"] = public_image_url(image)
    return data


def person_detail(request: HttpRequest, person_id: int) -> HttpResponse:
    person = get_object_or_404(with_role_counts(Person.objects.prefetch_related("translations")), pk=person_id)
    language = (get_language() or "en").split("-")[0]
    name = person_name(person, language)
    roles = person_roles(person)
    # An unknown or empty role is ignored, so ?role=anything is the plain page (and its canonical).
    role = ROLES_BY_KEY.get(request.GET.get("role", ""))
    if role is not None and not getattr(person, f"{role.key}_count"):
        role = None
    page_obj = Paginator(filmography(person.pk, role), TITLES_PER_PAGE).get_page(request.GET.get("page"))
    titles_total = page_obj.paginator.count if role is None else person_titles(person.pk).count()
    photo = has_photo(person)
    image = photo_src(person) if photo else ""
    # Role tabs repeat the main list: followed, not indexed.
    indexable = role is None and is_indexable(titles_total, photo)
    # For the description: Page[...] turns the page into a list once, so page one costs nothing extra.
    top_titles = page_obj[:3] if page_obj.number == 1 and role is None else list(filmography(person.pk)[:3])
    return render(request, "movies/person_detail.html", {
        "person": person,
        "person_name": name,
        "roles": roles,
        "role": role,
        "page_obj": page_obj,
        "titles_total": titles_total,
        "photo_src": image,
        "description": describe(name, titles_total, top_titles),
        "json_ld": person_json_ld(person, name, image),
        "indexable": indexable,
        "show_title_roles": role is None and len(roles) > 1,
    })
