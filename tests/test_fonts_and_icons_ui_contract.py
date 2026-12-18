"""Phase 1 contract: fonts and icons are self-hosted, licensed, and within the weight budget.

DESIGN_SYSTEM.md sections 5, 10 and 12; REDESIGN_ROADMAP.md Phase 1.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
FONTS = STATIC / "fonts"
TEMPLATES = ROOT / "app" / "templates"
# Base fonts plus Instrument Sans 600 and 700 (Listening Room L1, ~188 KB total).
FONT_BUDGET_BYTES = 200 * 1024
ICON_NAMES = [
    # list-music: the Daily lists nav item (Engine 2, Phase 4 slice 4), added with its rail entry.
    "layout-dashboard", "compass", "calendar-plus", "user-round", "list-music", "library", "mic-vocal",
    "download", "settings", "log-out", "search", "chevron-left", "chevron-right", "x", "trash-2",
    "bookmark", "bookmark-check",
    # rotate-cw: shuffle, refresh and try again; skip-forward: use next source (acquisitions group).
    "rotate-cw", "skip-forward",
    # Button groups: save, plug-zap (test connection), sparkles (generate), list-plus (load), ellipsis (the More menu on an album, Star Operation S2c), plus (load more), chevrons up/down.
    "save", "plug-zap", "sparkles", "list-plus", "ellipsis", "plus", "chevron-up", "chevron-down",
    # Library display types: list and grid.
    "list", "layout-grid",
]


class SelfHostedFontTests(unittest.TestCase):
    def test_no_stylesheet_or_template_loads_a_third_party_font(self):
        for path in [STATIC / "app.css", STATIC / "login.css", STATIC / "listening-room" / "palette.css",
                     STATIC / "fonts" / "fonts.css",
                     STATIC / "listening-room" / "tokens.css",
                     TEMPLATES / "index.html", TEMPLATES / "login.html"]:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("fonts.googleapis.com", text, path.name)
            self.assertNotIn("fonts.gstatic.com", text, path.name)

    def test_both_pages_link_the_self_hosted_stylesheet_and_preload_only_the_display_faces(self):
        for name in ("index.html", "login.html"):
            text = (TEMPLATES / name).read_text(encoding="utf-8")
            self.assertIn('href="/static/fonts/fonts.css"', text, name)
            preloads = re.findall(r'<link rel="preload"[^>]*href="([^"]+)"', text)
            self.assertEqual(preloads, ["/static/fonts/peace-sans-latin-400-normal.woff2", "/static/fonts/big-shoulders-display-700.woff2"], name)
            self.assertIn("crossorigin", text.split("/static/fonts/big-shoulders-display-700.woff2")[1].split(">")[0], name)

    def test_every_face_declared_is_shipped_with_swap_and_the_total_is_within_budget(self):
        css = (FONTS / "fonts.css").read_text(encoding="utf-8")
        urls = re.findall(r'url\("([^"]+\.woff2)"\)', css)
        self.assertEqual(len(urls), 10)
        self.assertEqual(css.count("font-display: swap"), 10)
        total = 0
        for url in urls:
            path = FONTS / url
            self.assertTrue(path.is_file(), url)
            total += path.stat().st_size
        self.assertLessEqual(total, FONT_BUDGET_BYTES)

    def test_each_font_family_ships_its_ofl_licence(self):
        for family in ("big-shoulders-display", "peace-sans", "open-sans", "jetbrains-mono", "instrument-sans", "inter"):
            licence = (FONTS / f"LICENSE-{family}.txt").read_text(encoding="utf-8")
            self.assertIn("SIL OPEN FONT LICENSE VERSION 1.1", licence.upper(), family)


class IconSpriteTests(unittest.TestCase):
    def test_sprite_contains_the_initial_lucide_set_and_nothing_else(self):
        sprite = (STATIC / "icons.svg").read_text(encoding="utf-8")
        ids = re.findall(r'<symbol id="([^"]+)"', sprite)
        self.assertEqual(ids, ICON_NAMES)
        self.assertIn('stroke="currentColor"', sprite)
        self.assertNotIn("<script", sprite)

    def test_lucide_licence_is_vendored_beside_the_sprite(self):
        licence = (STATIC / "vendor" / "lucide" / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("ISC License", licence)


if __name__ == "__main__":
    unittest.main()


class CarouselTests(unittest.TestCase):
    def test_carousel_text_stays_light_on_the_dark_cover_tint(self):
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        self.assertIn("var(--slider-fade, var(--ink))", css)
        block = css.split('.dashboard-slider.has-tint > .card[data-slot="1"] > .dashboard-tile-meta, .dashboard-slider.has-tint .dashboard-slider-count {')[1].split("}")[0]
        self.assertIn("--text: #f4efe6", block)
        self.assertIn("--text-muted: #d4cdc0", block)
        self.assertIn("--accent-text: #f5d33f", block)

    def test_a_long_carousel_title_runs_over_the_first_thumbnail_and_the_bio_keeps_its_column(self):
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        wide = css.split("@media (min-width: 621px) {\n  .dashboard-slider > .card[data-slot=\"1\"] { z-index: 2; pointer-events: none; }")[1].split("\n}\n")[0]
        self.assertIn("pointer-events: auto", wide)
        self.assertIn(".dashboard-tile-meta { padding-bottom: 76px; }", wide)
        self.assertIn("margin-right: calc(-1 * min(var(--thumbs), 1) * (var(--thumb-w) + var(--thumb-gap)))", wide)
        self.assertIn("max-height: calc(3 * var(--title-leading) * 1em)", wide)

class ListeningRoomFoundationTests(unittest.TestCase):
    """Listening Room web redesign L1: fonts, tokens.css, 52-icon sprite."""

    DESIGN = ROOT / "docs" / "design" / "listening-room"
    ICON_IDS = [
        "lr-home", "lr-discover", "lr-library", "lr-saved", "lr-radio", "lr-acquisitions",
        "lr-settings", "lr-search", "lr-get", "lr-more", "lr-prev", "lr-next", "lr-chev-down",
        "lr-close", "lr-check", "lr-refresh", "lr-skip", "lr-lean-more", "lr-lean-less",
        "lr-block", "lr-tag", "lr-people", "lr-listeners", "lr-disc", "lr-calendar", "lr-layers",
        "lr-repeat", "lr-flame", "lr-compass-spread", "lr-spark", "lr-info", "lr-alert",
        "lr-external", "lr-menu", "lr-back", "lr-filter", "lr-sort", "lr-grid", "lr-list",
        "lr-trash", "lr-quote", "lr-plug", "lr-grip", "lr-clock", "lr-note", "lr-chev-up",
        "lr-key", "lr-folder", "lr-person", "lr-lock", "lr-palette", "lr-signal",
    ]

    def test_instrument_sans_fonts_and_licence_are_shipped_and_declared(self):
        for filename in ("instrument-sans-600.woff2", "instrument-sans-700.woff2", "LICENSE-instrument-sans.txt"):
            self.assertTrue((FONTS / filename).is_file(), filename)
        css = (FONTS / "fonts.css").read_text(encoding="utf-8")
        self.assertIn('font-family: "Instrument Sans"', css)
        self.assertIn('url("instrument-sans-600.woff2")', css)
        self.assertIn('url("instrument-sans-700.woff2")', css)

    def test_tokens_stylesheet_is_linked_and_matches_design_package(self):
        html = (TEMPLATES / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="/static/listening-room/tokens.css"', html)
        shipped = (STATIC / "listening-room" / "tokens.css").read_text(encoding="utf-8")
        package = (self.DESIGN / "tokens.css").read_text(encoding="utf-8")
        urls = re.findall(r"url\('([^']+\.woff2)'\)", shipped)
        self.assertEqual(len(urls), 4)
        for rel in urls:
            resolved = (STATIC / "listening-room" / rel).resolve()
            self.assertTrue(resolved.is_file(), rel)
        self.assertEqual(
            shipped[shipped.index(":root {"):],
            package[package.index(":root {"):],
        )

    def test_listening_room_icon_sprite_is_inlined_once_with_all_52_symbols(self):
        html = (TEMPLATES / "index.html").read_text(encoding="utf-8")
        self.assertIn('<svg xmlns="http://www.w3.org/2000/svg" aria-hidden="true" style="display:none">', html)
        ids = re.findall(r'<symbol id="(lr-[^"]+)"', html)
        self.assertEqual(len(ids), 52)
        self.assertEqual(ids, self.ICON_IDS)
        package_sprite = (self.DESIGN / "icons" / "icons.svg").read_text(encoding="utf-8")
        package_ids = re.findall(r'<symbol id="(lr-[^"]+)"', package_sprite)
        self.assertEqual(ids, package_ids)

    def test_only_listening_room_is_available_even_before_scripts_load(self):
        for name in ("index.html", "login.html"):
            html = (TEMPLATES / name).read_text(encoding="utf-8")
            self.assertIn('<html lang="en" data-layout="listeningroom">', html)
            self.assertIn('name="theme-color" content="#0c0d10"', html)
            self.assertIn('href="/static/listening-room/palette.css"', html)
            for obsolete in ("appearance.js", "themes.css", "layouts.css", "settingsAppearance", "tabAppearance"):
                self.assertNotIn(obsolete, html)
        self.assertNotIn("DiscairAppearance", (STATIC / "app.js").read_text(encoding="utf-8"))
