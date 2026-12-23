from django.core.management.base import BaseCommand
from movies.services.ranking import recalculate_rank_scores

class Command(BaseCommand):
    help = "Recalculates and assigns a score for each title"

    def handle(self, *args, **options):
        recalculated = recalculate_rank_scores()
        self.stdout.write(f"Recalculated: {recalculated} titles")