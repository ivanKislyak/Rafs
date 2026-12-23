from django.db.models import Prefetch
from django.shortcuts import render
from django.views.generic import TemplateView

from accounts.models import User
from movies.models import Movie
from movies.services.cache import top_movies
from .leaderboard import place_of, top_users
from .models import HomepageCollection, HomepageCollectionItem

class HomePageView(TemplateView):
    template_name = "core/home.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['homepage_collections'] = (
            HomepageCollection.objects
            .filter(is_published=True)
            .order_by('position', 'pk')
            .prefetch_related(
                'translations',
                Prefetch(
                    'items',
                    queryset=(
                        HomepageCollectionItem.objects
                        .order_by('position', 'pk')
                        .select_related('movie')
                        .prefetch_related('movie__translations')
                    ),
                ),
            )
        )
        context["top_movies"] = self.get_top_movies()

        return context

    @staticmethod
    def get_top_movies(limit=10):
        """Movie objects for the cached top, in the top's order.
        One query for the movies (+ one for translations); the cached average is set as
        review_avg_rating, so Movie.avg_rating does not query per card.
        A movie deleted since the top was cached is skipped."""
        top = top_movies(limit)
        movies = Movie.objects.prefetch_related("translations").in_bulk([record["id"] for record in top])
        result = []
        for record in top:
            movie = movies.get(record["id"])
            if movie is None:
                continue
            movie.review_avg_rating = record["avg_rating"]
            result.append(movie)
        return result


def leaderboard(request):
    """Top users by frames; a signed-in user outside the top sees their own place under it."""
    storage = User._meta.get_field("avatar_image").storage

    def with_avatar(row):
        return {**row, "avatar_url": storage.url(row["avatar_image"]) if row["avatar_image"] else ""}

    rows = [with_avatar(row) for row in top_users()]
    viewer = request.user
    viewer_row = None
    viewer_in_top = viewer.is_authenticated and any(row["pk"] == viewer.pk for row in rows)
    if viewer.is_authenticated and not viewer_in_top:
        place = place_of(viewer)
        if place is not None:
            viewer_row = with_avatar({
                "pk": viewer.pk, "username": viewer.username, "avatar_image": viewer.avatar_image.name,
                "user_lvl": viewer.user_lvl, "user_frames": viewer.user_frames, "place": place,
            })
    return render(request, "core/leaderboard.html", {
        "rows": rows,
        "viewer_row": viewer_row,
        "viewer_in_top": viewer_in_top,
        "viewer_without_place": viewer.is_authenticated and not viewer_in_top and viewer_row is None,
    })
