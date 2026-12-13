from services.normalizer.shuddho_normalizer.normalizer import BanglaNormalizer


def test_empty_span_stays_empty_across_collapsed_and_expanded_text():
    for text, position, expected in (("a  b", 2, 3), ("ক…খ", 2, 1), ("Hi\r\nবাংলা", 3, 4)):
        result = BanglaNormalizer().normalize(text)
        assert result.to_original_span(position, position) == (expected, expected)


def test_mixed_language_newline_covers_the_whole_original_separator():
    for separator in ("\r\n", "\r", "\n"):
        text = "আমি" + separator + "write"
        result = BanglaNormalizer().normalize(text)
        newline = result.text.index("\n")
        assert text[slice(*result.to_original_span(newline, newline + 1))] == separator
        assert text[slice(*result.to_original_span(0, newline + 1))] == "আমি" + separator
        assert text[slice(*result.to_original_span(newline + 1, len(result.text)))] == "write"
