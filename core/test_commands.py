from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.management import get_commands, load_command_class
from django.test import SimpleTestCase


def project_commands() -> dict[str, str]:
    """Command name -> app, only for the apps in the project root (not Django or packages)."""
    own_apps = {config.name for config in apps.get_app_configs()
                if Path(config.path).parent == Path(settings.BASE_DIR)}
    return {name: app for name, app in sorted(get_commands().items()) if app in own_apps}


class CommandHelpTests(SimpleTestCase):
    def test_help_of_every_project_command_works(self):
        """argparse formats help texts with %, so a bare "%" there breaks --help and nothing else."""
        commands = project_commands()
        # Without this the loop could silently check nothing.
        self.assertLessEqual({"accounts", "core", "movies"}, set(commands.values()))
        for name, app in commands.items():
            with self.subTest(command=name):
                help_text = load_command_class(app, name).create_parser("manage.py", name).format_help()
                self.assertIn(f"manage.py {name}", help_text)
