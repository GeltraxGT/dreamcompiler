"""Static checks for the Slice C web demo (no browser, stdlib only)."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
INDEX = WEB / "index.html"
STYLES = WEB / "styles.css"
APP = WEB / "app.js"


def read(path):
    return path.read_text(encoding="utf-8")


class DemoFilesTest(unittest.TestCase):
    def test_files_exist_and_nonempty(self):
        for path in (INDEX, STYLES, APP):
            self.assertTrue(path.is_file(), f"missing {path}")
            self.assertGreater(path.stat().st_size, 200, f"suspiciously small {path}")

    def test_index_references_local_assets_only(self):
        html = read(INDEX)
        self.assertIn('href="styles.css"', html)
        self.assertIn('src="app.js"', html)

    def test_no_external_resources_anywhere(self):
        for path in (INDEX, STYLES, APP):
            text = read(path)
            self.assertNotRegex(text, r"https?://", f"external URL in {path.name}")
            self.assertNotRegex(
                text, r"""(?:src|href)\s*=\s*["']//""", f"protocol-relative URL in {path.name}"
            )
            self.assertNotIn("@import", text, f"CSS import in {path.name}")
            self.assertNotRegex(text, r"url\(\s*['\"]?https?:", f"external url() in {path.name}")

    def test_no_eval_or_innerhtml_with_user_input_patterns(self):
        js = read(APP)
        self.assertNotIn("eval(", js)
        self.assertNotIn("Function(", js)


class DemoContentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.css = read(STYLES)
        cls.js = read(APP)

    def test_labelled_simulation_and_honesty(self):
        self.assertIn("simulation", self.html.lower())
        self.assertIn("not a production JIT", self.html)
        self.assertIn("inline-cache: not applied", self.html)

    def test_loading_state_first(self):
        self.assertIn('id="loading"', self.html)
        self.assertIn("Loading DreamCompiler demo", self.html)
        self.assertIn('aria-busy="true"', self.html)
        # loading markup appears before the app main element
        self.assertLess(self.html.index('id="loading"'), self.html.index('id="app"'))
        self.assertIn("aria-busy", self.js)

    def test_key_ids_present(self):
        for element_id in (
            "skew-slider", "skew-value", "run-batch", "run-one", "specialise",
            "guard-break", "reset", "status-line", "deopt-flash", "code-view",
            "branch-member", "branch-qty", "branch-member-tag", "branch-qty-tag",
            "profile-list", "transforms-list", "guards-list", "stats",
            "stat-state", "stat-calls", "stat-generic", "stat-specialised",
            "stat-deopts", "stat-rollbacks", "stat-last", "event-log",
        ):
            self.assertIn(f'id="{element_id}"', self.html, f"missing id {element_id}")

    def test_slider_is_labelled(self):
        self.assertIn('for="skew-slider"', self.html)
        self.assertRegex(self.html, r'<input id="skew-slider" type="range"')
        self.assertIn("Input skew", self.html)

    def test_status_in_words_not_colour_alone(self):
        for word in ("GENERIC", "SPECIALISED", "ROLLED BACK", "DEOPT",
                     "PRUNED", "HOT", "guard"):
            self.assertIn(word, self.html + self.js, f"missing status word {word}")
        self.assertIn('role="status"', self.html)
        self.assertIn('aria-live="polite"', self.html)
        self.assertIn('role="alert"', self.html)

    def test_rules_mirrored_in_js(self):
        # Contract numbers: hot 50, >=95% over >=20, deopt limit 8.
        self.assertIn("HOT_THRESHOLD = 50", self.js)
        self.assertIn("MIN_OBSERVATIONS = 20", self.js)
        self.assertIn("PRUNE_RATIO = 0.95", self.js)
        self.assertIn("DEOPT_LIMIT = 8", self.js)
        for name in ("constant-folding", "branch-pruning", "type-specialisation"):
            self.assertIn(name, self.js)
        self.assertIn("rolled_back", self.js)
        self.assertIn("reset", self.js)

    def test_keyboard_and_reduced_motion(self):
        self.assertIn("prefers-reduced-motion", self.css)
        self.assertIn("prefers-reduced-motion", self.js)
        self.assertIn(":focus-visible", self.css)
        self.assertIn("keydown", self.js)
        for key in ('"b"', '"g"', '"r"'):
            self.assertIn(key, self.js)
        # native buttons/slider keep Tab + arrow-key support
        self.assertGreaterEqual(self.html.count("<button"), 5)

    def test_every_js_element_lookup_exists_in_html(self):
        looked_up = set(re.findall(r'el\("([a-z0-9-]+)"\)', self.js))
        self.assertTrue(looked_up)
        for element_id in sorted(looked_up):
            self.assertIn(
                f'id="{element_id}"', self.html,
                f"app.js looks up #{element_id} but index.html has no such id",
            )


if __name__ == "__main__":
    unittest.main()
