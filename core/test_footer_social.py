"""Footer column "Find us online": links to Telegram and GitHub, their icons and translations."""

import re
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

LINKS = {
    "telegram": ("https://t.me/kislyakDev", "Telegram"),
    "github": ("https://github.com/ivanKislyak/Rafs", "GitHub"),
}
TEXTS = {
    "en": ("Find us online", "Developer channel", "Source code"),
    "ru": ("Мы в сети", "Канал разработчика", "Исходный код"),
    "uk": ("Ми в мережі", "Канал розробника", "Вихідний код"),
    "kk": ("Біз желідеміз", "Әзірлеуші арнасы", "Бастапқы код"),
    "es": ("Encuéntranos en la red", "Canal del desarrollador", "Código fuente"),
    "de": ("Wir im Netz", "Entwicklerkanal", "Quellcode"),
}


class FooterSocialLinksTests(TestCase):
    def column(self, language: str) -> str:
        """HTML of the column on the About page in the given language."""
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
        html = self.client.get(reverse("core:about")).content.decode()
        match = re.search(r'<div class="main-right-info">(.*?)</div>', html, re.DOTALL)
        self.assertIsNotNone(match, "the footer has no social column")
        return match[1]

    def test_links_open_in_a_new_tab_and_name_the_network(self):
        links = re.findall(r"<a\s.*?</a>", self.column("en"), re.DOTALL)
        self.assertEqual(len(links), len(LINKS))
        for link, (icon, (url, network)) in zip(links, LINKS.items()):
            with self.subTest(network=network):
                self.assertIn(f'href="{url}"', link)
                self.assertIn('target="_blank"', link)
                self.assertIn('rel="noopener noreferrer"', link)
                self.assertIn(f'class="social-icon social-icon--{icon}" role="img" aria-label="{network}"', link)

    def test_texts_are_translated_into_every_language(self):
        self.assertEqual(set(TEXTS), {code for code, _name in settings.LANGUAGES})
        for language, texts in TEXTS.items():
            with self.subTest(language=language):
                column = self.column(language)
                self.assertEqual(tuple(re.findall(r"<(?:p|span)[^>]*>([^<]+)</", column)), texts)


class FooterSocialIconsTests(SimpleTestCase):
    def test_css_takes_the_icons_from_our_static_files(self):
        css_path = Path(finders.find("css/components/footer.css"))
        urls = re.findall(r'--social-icon: url\("([^"]+)"\)', css_path.read_text())
        self.assertEqual([Path(url).stem for url in urls], list(LINKS))
        for url in urls:
            with self.subTest(url=url):
                self.assertTrue((css_path.parent / url).resolve().is_file(), f"{url} is not in static")
