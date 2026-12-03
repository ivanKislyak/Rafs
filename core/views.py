from django.db.models import Prefetch
from django.views.generic import TemplateView
from movies.models import Movie
from movies.services.cache import top_movies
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
