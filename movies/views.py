import json
import logging
from contextlib import nullcontext
from django.shortcuts import render, get_object_or_404, redirect
from django.utils.translation import get_language, gettext as _

from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Avg, F, Count, Exists, Value, Prefetch, Q, OuterRef, Subquery, Max
from django.db.models.functions import Coalesce
from django.template.loader import render_to_string
from django.http import JsonResponse
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from requests import RequestException

from rest_framework import status, serializers, generics, permissions
from rest_framework.exceptions import APIException, PermissionDenied as APIPermissionDenied
from rest_framework.views import APIView
from rest_framework.response import Response
from .permissions import IsReplyAuthorOrReadOnly
from .forms import (
    MovieFilterForm, 
    ReviewForm, 
    WikidataSearchForm,
    TmdbImportForm,
    QidImportForm,
    )
from .models import (
    Movie, Review, ReviewReply,
    ReviewVote, WatchStatus,
    GlobalSearchIndex, Playlist,
    PlaylistItem, KindChoice, SavedPlaylist,
    PLAYLISTS_PER_USER_LIMIT, PLAYLIST_NAME_MAX_LENGTH,
    )
from .serializers import (
    SearchResultSerializer, WatchStatusSerializer, 
    ReviewReplySerializer, PlaylistSerializer,
    PlaylistItemSerializer, PlaylistShortSerializer,
    PlaylistOrderSerializer, LibraryPlaylistSerializer
    )
from .services.wikidata import search_wikidata_media
from .services.title_import import StaffImportError, import_qid, import_tmdb, search_tmdb
from .services.search import search_documents, trigram_threshold, uses_trigrams
from .services.search_index import searchable_playlists
from .services.title_collections import collection_block
from .services.title_universes import universe_block
from .utils import url_template
from core.throttling import (
    ScopedRateThrottle, WriteScopedRateThrottle, retry_after, retry_message, throttle_wait, throttled_json,
)
from core.utils import get_country_code
from accounts.models import User
from .movie_models import Person, Studio
from accounts.services.achievements import award_review_or_treat
from accounts.services.frames import award_frames

logger = logging.getLogger(__name__)


def catalog(request):
    filter_form = MovieFilterForm(request.GET or None)
    
    all_movies = (
        Movie.objects.annotate(reviews_count=Count("reviews"), review_avg_rating=Avg("reviews__avg_rating"))
        .order_by("-reviews_count",  F("imdb_rating").desc(nulls_last=True), '-tmdb_popularity', F("review_avg_rating").desc(nulls_last=True), "name")
    )

    if filter_form.is_valid():
        query = filter_form.cleaned_data.get("query")
        min_rating = filter_form.cleaned_data.get("min_rating")
        year_from = filter_form.cleaned_data.get("year_from")
        year_to = filter_form.cleaned_data.get("year_to")

        if query:
            all_movies = all_movies.filter(name__icontains=query)

        if min_rating is not None:
            all_movies = all_movies.filter(review_avg_rating__gte=min_rating)

        if year_from is not None:
            all_movies = all_movies.filter(year__gte=year_from)

        if year_to is not None:
            all_movies = all_movies.filter(year__lte=year_to)
        
    page_obj = Paginator(all_movies, 25).get_page(request.GET.get("page"))
    
    next_page = (
        page_obj.next_page_number()
        if page_obj.has_next()
        else None
    )
    
    context = {
        "page_obj": page_obj,
        "filter_form": filter_form,
        "next_page": next_page,
    }

    if request.GET.get("format") == "json":
        html = render_to_string(
            "movies/_catalog_page.html",
            context,
            request=request,
        )
        return JsonResponse({
            "html": html,
            "next_page": next_page,
        })

    return render(request, "movies/catalog.html", context)

def movie_detail(request, movie_id):
    movie = get_object_or_404(Movie, pk=movie_id)
    replies = ReviewReply.objects.select_related("user").order_by("created_at")
    reviews = list(
        Review.objects.filter(movie=movie)
        .exclude(text="")
        .select_related("user")
        .prefetch_related(
            "votes",
            Prefetch("replies", queryset=replies, to_attr="loaded_replies"),
        )
    )
    user_already_rated_this = False
    watch_status = False

    for review in reviews:
        review_votes = list(review.votes.all())
        review.like_count = sum(
            vote.value == ReviewVote.VoteChoice.LIKE for vote in review_votes
        )
        review.dislike_count = sum(
            vote.value == ReviewVote.VoteChoice.DISLIKE for vote in review_votes
        )
        review.user_vote = next(
            (
                vote.value
                for vote in review_votes
                if request.user.is_authenticated and vote.user_id == request.user.id
            ),
            0,
        )

    reviews.sort(key=lambda r: r.like_count - r.dislike_count, reverse=True)

    if request.user.is_authenticated:
        user_already_rated_this = Review.objects.filter(movie=movie, user=request.user).first()
        watch_status = WatchStatus.objects.filter(movie=movie, user=request.user).first()

    try:
        open_replies_id = int(request.GET.get("replies", ""))
    except (TypeError, ValueError):
        open_replies_id = None

    language = (get_language() or "en").split("-")[0]
    series_block = collection_block(movie, language)
    # Titles already in "Other parts" are not repeated in "From the same universe".
    in_series = [part.movie_id for part in series_block.parts if part.movie_id] if series_block else []

    return render(request, "movies/movie_detail.html",
                  {"movie": movie, 
                   "reviews": reviews,
                   "user_already_rated_this": user_already_rated_this,
                   "watch_status_model": WatchStatus,
                   "watch_status": watch_status,
                   "open_replies_id": open_replies_id,
                   "collection_block": series_block,
                   "universe_block": universe_block(movie, language, exclude=in_series),
                   "playlist_item_url_template": url_template(
                       "movies:playlist_item_api", pl_external_id="__PL__", movie_id="__MOVIE__",
                   ),
                   "playlist_name_max_length": PLAYLIST_NAME_MAX_LENGTH})

@login_required
def make_review_form(request, movie_id):
    movie = get_object_or_404(Movie, pk=movie_id)
    review_form = ReviewForm()

    existing_review = Review.objects.filter(
        user = request.user,
        movie_id=movie_id).first()

    if request.method == "POST":
        # ModelForm validation mutates its instance, so capture this first.
        previous_text = existing_review.text if existing_review else ""
        review_form = ReviewForm(request.POST, instance=existing_review)

        wait = throttle_wait(request, "review")
        if wait is not None:
            review_form.add_error(None, retry_message(wait))
            response = render(
                request, "movies/review_form.html", {"movie": movie, "review_form": review_form}, status=429,
            )
            response["Retry-After"] = retry_after(wait)
            return response

        if review_form.is_valid():
            is_new_review = existing_review is None
            review = review_form.save(commit=False)
            review.movie = movie
            review.user = request.user

            with transaction.atomic():
                if is_new_review and not request.user.movies.filter(id=movie_id).exists():
                    request.user.movies.add(movie)
                    award_frames(request.user, 100)
                review.save()
                award, created = award_review_or_treat(review, previous_text)
                if created:
                    name = award.achievement.name
                    transaction.on_commit(lambda: messages.success(
                        request,
                        _("Achievement earned: %(name)s") % {"name": name},
                        extra_tags="halloween-award-earned review-or-treat-2026",
                    ))

            return redirect("movies:detail", movie_id=movie_id)

    if request.method == "GET":
        review_form = ReviewForm(instance=existing_review)
    
    return render(request, "movies/review_form.html", {"movie": movie, 
                       "review_form": review_form})

@login_required
@require_POST
def vote_review(request):
    wait = throttle_wait(request, "vote_burst", "vote_day")
    if wait is not None:
        return throttled_json(wait)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            return JsonResponse({"error": _("Invalid data format")}, status=400)
        review_id = data.get("review_id")
        vote_value = int(data.get("vote_value"))

        if vote_value not in [ReviewVote.VoteChoice.LIKE, ReviewVote.VoteChoice.DISLIKE]:
            return JsonResponse({"error": _("Invalid vote value")}, status=400)

        review = get_object_or_404(Review, id=review_id)
        vote, created = ReviewVote.objects.get_or_create(
            user=request.user,
            review=review,
            defaults={"value": vote_value},
        )

        if not created:
            if vote.value == vote_value:
                vote.delete()
                current_user_vote = 0
            else:
                vote.value = vote_value
                vote.save(update_fields=["value"])
                current_user_vote = vote_value
        else:
            current_user_vote = vote_value

        likes = review.votes.filter(value=ReviewVote.VoteChoice.LIKE).count()
        dislikes = review.votes.filter(value=ReviewVote.VoteChoice.DISLIKE).count()

        return JsonResponse({
            "likes": likes,
            "dislikes": dislikes,
            "user_vote": current_user_vote,
        })

    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({"error": _("Invalid data format")}, status=400)


class SearchResultsListAPIView(generics.ListAPIView):
    serializer_class = SearchResultSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "search"

    def list(self, request, *args, **kwargs):
        # The count and the page query both need the trigram threshold of the search;
        # empty and one- or two-character queries use no trigrams and skip it.
        raw_query = request.query_params.get('query', '').strip()
        with trigram_threshold() if uses_trigrams(raw_query) else nullcontext():
            return super().list(request, *args, **kwargs)

    def get_queryset(self):
        raw_query = self.request.query_params.get('query', '').strip()
        playlist_type = ContentType.objects.get_for_model(Playlist)
        search_results = (search_documents(raw_query)
                # Privacy guard independent of index freshness: a playlist row is
                # returned only while the playlist itself is searchable.
                .exclude(
                    Q(content_type=playlist_type)
                    & ~Q(object_id__in=searchable_playlists().values('pk'))
                )
                .select_related('content_type')
                .prefetch_related(GenericPrefetch('content_object', [
                    Movie.objects.select_related('type_of_work').prefetch_related(
                        'translations', 'type_of_work__translations',
                    ),
                    Person.objects.prefetch_related('translations'),
                    Studio.objects.prefetch_related('translations'),
                    Playlist.objects.select_related('owner'),
                ]))
                )

        return search_results


def search_page(request):
    return render(request, 'movies/search_results.html', {
        'query': request.GET.get('query', '').strip(),
    })


class WatchStatusAPIView(APIView):
    serializer_class = WatchStatusSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request, movie_id, *args, **kwargs):
        user = request.user
        movie = get_object_or_404(Movie, pk=movie_id)
        status_obj = WatchStatus.objects.filter(user=user, movie=movie).first()
        movie_status = getattr(status_obj, "status", None)
        return Response({"movie_id": movie_id, "status": movie_status})

    def put(self, request, movie_id: int):
        movie = get_object_or_404(Movie, pk=movie_id)
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_status = serializer.validated_data["status"]

        instance, created = WatchStatus.objects.update_or_create(
            user=request.user,
            movie=movie,
            defaults={'status':new_status}
        )
        
        status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK

        return Response(
            {"movie_id": movie_id, "status": instance.status}, 
            status=status_code)

    def delete(self, request, movie_id: int):
        user = request.user
        movie = get_object_or_404(Movie, pk=movie_id)
        WatchStatus.objects.filter(user=user, movie=movie).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def visible_playlists(user):
    if not user.is_authenticated:
        return Playlist.objects.filter(is_public=True)
    return Playlist.objects.filter(Q(is_public=True) | Q(owner=user))


def prefetched_playlist_qs(playlist):
    return playlist.select_related("owner").prefetch_related(
            Prefetch(
                "items",
                queryset=PlaylistItem.objects.select_related("movie").prefetch_related(
                    "movie__translations",
                )
            )
        )


def playlist_page(request, pl_external_id):
    playlist_qs = prefetched_playlist_qs(visible_playlists(request.user))
    playlist_instance = get_object_or_404(playlist_qs, external_id=pl_external_id)
    is_owner = (request.user == playlist_instance.owner)
    is_saved = (
        request.user.is_authenticated
        and not is_owner
        and SavedPlaylist.objects.filter(user=request.user, playlist=playlist_instance).exists()
    )
    return render(request, 'movies/playlist.html', {
        'playlist': playlist_instance,
        'is_owner': is_owner,
        'items': playlist_instance.items.all(),
        'is_saved': is_saved,
    })

@login_required
def library_page(request):
    saved = library_queryset(request.user).select_related("playlist__owner").prefetch_related(
        Prefetch(
            "playlist__items",
            queryset=PlaylistItem.objects.select_related("movie").order_by("position", "pk")[:1],
            to_attr="cover_items",
        )
    )
    return render(request, "movies/library.html", {"saved": saved})

class PlaylistLimitExceeded(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "playlist_limit"


class PlaylistListAPIView(generics.ListCreateAPIView):
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = None  

    def get_serializer_class(self):
        if self.request.method == 'GET':
            return PlaylistShortSerializer
        return PlaylistSerializer

    def get_queryset(self):
        queryset = Playlist.objects.filter(owner=self.request.user).annotate(
            movies_count=Count('items')
        )
        movie_id = self.request.query_params.get('movie_id')
        if movie_id is not None:
            try:
                movie_id = int(movie_id)
            except (TypeError, ValueError):
                raise serializers.ValidationError(
                    {"movie_id": _("A valid integer is required.")}
                )
            queryset = queryset.annotate(
                contains_movie=Exists(
                    PlaylistItem.objects.filter(playlist=OuterRef('pk'), movie_id=movie_id)
                )
            )
        return queryset

    def perform_create(self, serializer):
        user = self.request.user
        with transaction.atomic():
            User.objects.select_for_update().only("pk").get(pk=user.pk)
            if Playlist.objects.filter(owner=user).count() >= PLAYLISTS_PER_USER_LIMIT:
                raise PlaylistLimitExceeded(
                    _("You can have at most %(limit)d playlists.")
                    % {"limit": PLAYLISTS_PER_USER_LIMIT}
                )
            serializer.save(owner=user)


class PlaylistAPIView(APIView):
    serializer_class = PlaylistSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get(self, request, pl_external_id, *args, **kwargs):
        playlist_qs = visible_playlists(request.user)
        playlist_qs = prefetched_playlist_qs(playlist_qs)
        playlist_instance = get_object_or_404(playlist_qs, external_id=pl_external_id)
        serializer = self.serializer_class(
            playlist_instance, context={"request": request}
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def _update(self, request, pl_external_id, partial):
        playlist = get_object_or_404(
            prefetched_playlist_qs(Playlist.objects.filter(owner=request.user)), external_id=pl_external_id,
        )
        serializer = self.serializer_class(
            playlist, data=request.data, partial=partial, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)

        new_name = serializer.validated_data.get("name")
        if (
            playlist.kind == KindChoice.FAVOURITE
            and new_name is not None
            and new_name != playlist.name
        ):
            raise APIPermissionDenied(_("The Favourite playlist cannot be renamed."))
        if playlist.kind == KindChoice.FAVOURITE and serializer.validated_data.get("is_public"):
            raise APIPermissionDenied(_("The Liked Titles playlist is always private"))

        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pl_external_id: str):
        return self._update(request, pl_external_id, partial=False)

    def patch(self, request, pl_external_id: str):
        return self._update(request, pl_external_id, partial=True)

    def delete(self, request, pl_external_id: str):
        playlist = get_object_or_404(Playlist, external_id=pl_external_id, owner=request.user)
        if playlist.kind == KindChoice.FAVOURITE:
            raise APIPermissionDenied(_("The Favourite playlist cannot be deleted."))
        playlist.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PlaylistItemAPIView(APIView):
    """
        Endpoint for working with a specific title(movie) within a specific playlist:
    GET, PUT, DELETE
    """

    serializer_class = PlaylistItemSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get(self, request, pl_external_id, movie_id):
        playlist_qs = visible_playlists(request.user)
        playlist_instance = get_object_or_404(playlist_qs, external_id=pl_external_id)
        item_qs = PlaylistItem.objects.filter(playlist=playlist_instance, movie_id=movie_id).select_related("movie")
        item = get_object_or_404(item_qs)
        serializer = self.serializer_class(
            item, context={"request": request}
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pl_external_id, movie_id):
        movie = get_object_or_404(Movie, pk=movie_id)
        playlist = get_object_or_404(Playlist, external_id=pl_external_id, owner=request.user)
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        max_position = PlaylistItem.objects.filter(
            playlist=playlist).aggregate(
                max_position=Max('position', default=0)).get('max_position')

        defaults = {}
        position = serializer.validated_data.get("position")
        if position is not None:
            if position > max_position+1:
                raise serializers.ValidationError(
                    {"position": _("The position exceeds the permissible limit")}
                )
            defaults['position'] = position

        instance, created = PlaylistItem.objects.update_or_create(
            movie=movie,
            playlist=playlist,
            defaults=defaults,
            create_defaults={
                'position': max_position+1
            } if position is None else defaults
        )
        
        status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        instance_data = self.serializer_class(instance, context={"request": request}).data
        return Response(instance_data, status=status_code)
        
    def delete(self, request, pl_external_id, movie_id):
        playlist_instance = get_object_or_404(Playlist, external_id=pl_external_id, owner=request.user)
        PlaylistItem.objects.filter(playlist=playlist_instance, movie_id=movie_id).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def library_queryset(user):
    return SavedPlaylist.objects.select_related('playlist').filter(
                playlist__is_public=True, 
                user=user).annotate(
                movies_count=Count('playlist__items'),
                owner_username=F('playlist__owner__username'),
                name=F('playlist__name')).order_by('-saved_at', '-pk')

class PlaylistSaveAPIView(APIView):
    serializer_class = LibraryPlaylistSerializer
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [WriteScopedRateThrottle]
    throttle_scope = "playlist_save"

    def put(self, request, pl_external_id):
        playlist = get_object_or_404(
            Playlist, 
            external_id=pl_external_id,
            is_public=True)
        
        if playlist.owner_id == request.user.pk:
            return Response(status=status.HTTP_400_BAD_REQUEST)

        instance, created = SavedPlaylist.objects.get_or_create(
            user=request.user,
            playlist=playlist
        )
        saved_item = library_queryset(request.user).get(pk=instance.pk)
        instance_data = self.serializer_class(saved_item, context={"request": request}).data
        status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(data=instance_data, status=status_code)

    def delete(self, request, pl_external_id):
        SavedPlaylist.objects.filter(
            playlist__external_id=pl_external_id, 
            user=request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class LibraryAPIView(generics.ListAPIView):
    serializer_class = LibraryPlaylistSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return library_queryset(self.request.user)


class PlaylistOrderAPIView(APIView):
    serializer_class = PlaylistOrderSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def put(self, request, pl_external_id):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            playlist_obj = get_object_or_404(Playlist.objects.select_for_update(), external_id=pl_external_id, owner=request.user)
            playlist_items = list(PlaylistItem.objects.filter(playlist=playlist_obj))
            playlist_items_by_id = {item.movie_id: item for item in playlist_items}
            validated_movie_ids = serializer.validated_data.get("movie_ids")
            if set(validated_movie_ids) != set(playlist_items_by_id.keys()):
                raise serializers.ValidationError({"movie_ids": [_("The movies don't match the playlist")]})
            for pos, validated_movie_id in enumerate(validated_movie_ids, start=1):
                playlist_items_by_id[validated_movie_id].position = pos
            PlaylistItem.objects.bulk_update(playlist_items, ["position"])
            return Response(data=serializer.validated_data, status=status.HTTP_200_OK)


class EditReplyAPIView(generics.RetrieveUpdateAPIView):
    serializer_class = ReviewReplySerializer
    permission_classes = [
        IsReplyAuthorOrReadOnly, 
        permissions.IsAuthenticatedOrReadOnly,
    ]
    queryset = ReviewReply.objects.all()
    lookup_url_kwarg = 'reply_id'
    http_method_names = ["get", "patch", "head", "options"]
    throttle_classes = [WriteScopedRateThrottle]
    throttle_scope = "reply"

def show_popular_results(request):
    country_code = get_country_code(request)
    if country_code and not request.user.country_code:
        request.user.country_code = country_code
        request.user.save(update_fields=["country_code"])


@login_required
@require_POST
def set_movie_status(request):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            return JsonResponse({"error": _("Invalid data format")}, status=400)

        movie_id = data.get("movie_id")
        status = data.get("status")

        if status not in WatchStatus.StatusChoice.values:
            return JsonResponse({"error": _("Invalid data format")}, status=400)

        movie = get_object_or_404(Movie, id=movie_id)
        user_status, created = WatchStatus.objects.get_or_create(
            user=request.user,
            movie=movie,
            defaults={"status": status},
        )

        if not created:
            if user_status.status == status:
                user_status.delete()
                current_user_status = None
            else:
                user_status.status = status
                user_status.save(update_fields=["status"])
                current_user_status = status
        else:
            current_user_status = status

        return JsonResponse({
            "movie_id": movie_id,
            "status": current_user_status or None,
        })

    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({"error": _("Invalid data format")}, status=400)

@login_required
@require_POST
def delete_review(request, review_id):
    review = get_object_or_404(Review, id=review_id)
    if review.user_id != request.user.id and not request.user.is_superuser:
        raise PermissionDenied

    movie_id = review.movie_id

    review.delete()
    if request.POST.get("source") == "reviews":
        return redirect(_review_feed_return_url(request))
    return redirect("movies:detail", movie_id=movie_id)


@login_required
@require_POST
def delete_reply(request, reply_id):
    reply = get_object_or_404(
        ReviewReply.objects.select_related("review"),
        id=reply_id,
    )
    if reply.user_id != request.user.id and not request.user.is_superuser:
        raise PermissionDenied

    review_id = reply.review_id
    movie_id = reply.review.movie_id
    reply.delete()

    if request.POST.get("source") == "reviews":
        return redirect(_review_feed_return_url(request, review_id))

    detail_url = reverse("movies:detail", kwargs={"movie_id": movie_id})
    return redirect(f"{detail_url}?replies={review_id}#review-{review_id}")

class ReviewReplyListCreateAPIView(generics.ListCreateAPIView):
    serializer_class = ReviewReplySerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    throttle_classes = [WriteScopedRateThrottle]
    throttle_scope = "reply"

    def get_queryset(self):
        review = get_object_or_404(Review, id=self.kwargs['review_id'])
        results = ReviewReply.objects.filter(review=review).order_by('created_at', 'id')
        return results

    def perform_create(self, serializer):
        review = get_object_or_404(Review, id=self.kwargs['review_id'])
        serializer.save(user=self.request.user, review=review)

@staff_member_required
def wikidata_search(request):
    """Staff search: TMDB by default (posters, original titles), Wikidata as a fallback."""
    wd_search_form = WikidataSearchForm(request.GET or None)
    search_result = []
    search_error = ""
    source = "tmdb"

    if wd_search_form.is_valid():
        query = wd_search_form.cleaned_data["query"]
        lang = wd_search_form.cleaned_data["lang"]
        source = wd_search_form.cleaned_data["source"]
        try:
            if source == "wikidata":
                search_result = search_wikidata_media(query=query, lang=lang, limit=10)
                in_catalogue = Movie.objects.in_bulk(
                    [row["id"] for row in search_result if row.get("id")], field_name="wikidata_id",
                )
                for row in search_result:
                    row["movie"] = in_catalogue.get(row.get("id"))
            else:
                search_result = search_tmdb(query, lang)
        except StaffImportError as error:
            search_error = error.code
        except (RequestException, ValueError):
            search_error = "source_unavailable"

    context = {
        "wd_search_form": wd_search_form,
        "search_result": search_result,
        "search_error": search_error,
        "search_source": source,
        "qid_form": QidImportForm(),
    }

    return render(request, "movies/wd_search_form.html", context=context)


def _staff_import_return_url(request, form):
    """Back to the search the button came from, never to another site."""
    target = form.data.get("next", "")
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()},
                                                  require_https=request.is_secure()):
        return target
    return reverse("movies:wikidata_search")


def _run_staff_import(request, form, run):
    """Import and go back to the same search; the result then shows "Already in the catalogue"."""
    back = _staff_import_return_url(request, form)
    if not form.is_valid():
        messages.error(request, StaffImportError.MESSAGES["invalid"])
        return redirect(back)
    try:
        result = run(form.cleaned_data)
    except StaffImportError as error:
        logger.info("Staff import refused: %s", error.code)
        text = str(error.message)
        if error.detail:
            text = _("%(message)s Details: %(detail)s") % {"message": text, "detail": error.detail}
        messages.error(request, text)
        return redirect(back)
    title = result.movie.name or result.movie.wikidata_id
    if result.created:
        messages.success(request, _("“%(title)s” was added to the catalogue.") % {"title": title})
    else:
        messages.success(request, _("“%(title)s” is already in the catalogue; missing data was filled in.") % {"title": title})
    for warning in result.warnings:
        messages.warning(request, warning)
    return redirect(back)


@staff_member_required
@require_POST
def tmdb_import_item(request):
    form = TmdbImportForm(request.POST)
    return _run_staff_import(request, form, lambda data: import_tmdb(data["media_type"], data["tmdb_id"]))


@staff_member_required
@require_POST
def wikidata_save_item(request, qid):
    """Add by a QID from the Wikidata results: TMDB path when the item has a TMDB ID."""
    form = QidImportForm({"qid": qid, "next": request.POST.get("next", "")})
    return _run_staff_import(request, form, lambda data: import_qid(data["qid"]))


@staff_member_required
@require_POST
def wikidata_add_by_qid(request):
    form = QidImportForm(request.POST)
    return _run_staff_import(request, form, lambda data: import_qid(data["qid"]))

def _review_feed_return_url(request, review_id=None):
    try:
        page = max(1, int(request.POST.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    url = f'{reverse("movies:show_reviews")}?page={page}'
    if review_id is not None:
        url += f"&replies={review_id}#review-{review_id}"
    return url


def show_reviews(request):
    # Slice in SQL before fetching authors, movies and replies.
    reviews = (
        Review.objects.select_related("user", "movie")
        .annotate(
            like_count=Count("votes", filter=Q(votes__value=1)),
            dislike_count=Count("votes", filter=Q(votes__value=-1)),
        )
        .exclude(text="")
        .order_by("-created_at", "-pk")
        .prefetch_related(Prefetch(
            "replies",
            queryset=ReviewReply.objects.select_related("user").order_by("created_at", "pk"),
            to_attr="loaded_replies",
        ))
    )
    if request.user.is_authenticated:
        user_vote = ReviewVote.objects.filter(
            review_id=OuterRef("pk"), user=request.user,
        ).values("value")[:1]
        reviews = reviews.annotate(user_vote=Coalesce(Subquery(user_vote), Value(0)))
    else:
        reviews = reviews.annotate(user_vote=Value(0))

    page_obj = Paginator(reviews, 10).get_page(request.GET.get("page"))
    try:
        open_replies_id = int(request.GET.get("replies", ""))
    except (TypeError, ValueError):
        open_replies_id = None
    context = {
        "reviews": page_obj.object_list,
        "page_obj": page_obj,
        "open_replies_id": open_replies_id,
    }
    if request.GET.get("format") == "json":
        return JsonResponse({
            "html": render_to_string("movies/_review_feed_page.html", context, request=request),
            "next_url": (
                f'{reverse("movies:show_reviews")}?page={page_obj.next_page_number()}'
                if page_obj.has_next() else None
            ),
        })
    return render(request, "movies/reviews.html", context)
