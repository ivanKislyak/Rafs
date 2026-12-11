"""Movies of every country and genre: the nightly window over all TMDB movies (see README_import_all_movies.md)."""
from movies.services.catalogue_import import CatalogueCommand


class Command(CatalogueCommand):
    media_type = "movie"
    importer = "all-movies-v1"
    campaign_label = "all_movies"
    help = ("Import movies of all countries, genres and languages, including animation and anime; "
            "exact Wikidata identity as in import_series. Meant for the nightly --recent-days window; "
            "a full scan without it is possible but very long. See README_import_all_movies.md.")
