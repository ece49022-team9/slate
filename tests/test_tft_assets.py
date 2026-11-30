import unittest

from slate.screen import assets


class AssetTests(unittest.TestCase):
    def test_generated_tables_match_the_generator(self):
        self.assertEqual(assets.HEADER.read_text(), assets.render_header())
        self.assertEqual(assets.SOURCE.read_text(), assets.render_source())

    def test_fonts_and_icons_fit_the_flash_budget(self):
        self.assertLess(sum(assets.flash_bytes().values()), 128 * 1024)

    def test_every_ui_font_has_the_degree_sign_and_printable_ascii(self):
        for role in ("status", "small", "label", "body", "title", "big"):
            glyphs = assets.fonts()[role].glyphs
            self.assertEqual(set(glyphs), set(assets.UI_CHARS), role)

    def test_masks_round_trip_through_the_packed_tables(self):
        for icon in assets.icons().values():
            for mask, _ in icon.layers:
                h, w = mask.shape
                packed = assets.pack(mask, 4)
                self.assertTrue(
                    (assets.unpack(packed, w, h, 4) == mask).all(), icon.name
                )


if __name__ == "__main__":
    unittest.main()
