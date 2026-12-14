"""
    Word count given by the user (read_seed(word_count=...)): the detector only
    accepts a document of that many words. On the regression pages
    (tests/handwriting_regression), the right count reads what the automatic
    count reads, and a wrong count never gives a sure seed.
"""
import json
import os

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

HERE = os.path.join(os.path.dirname(__file__), "handwriting_regression")
CASES = {case["id"]: case for case in json.load(open(os.path.join(HERE, "cases.json")))["cases"]}


def read(case_id, word_count):
    """ (status, words) of the page read with `word_count`; status "not_found" when WordsNotFound is raised. """
    import seedsigner.helpers.handwriting as hw
    photo = Image.open(os.path.join(HERE, CASES[case_id]["image"])).convert("L")
    try:
        analysis = hw.read_seed(photo, word_count=word_count).analyze()
    except hw.WordsNotFound:
        return "not_found", []
    return analysis.status, list(analysis.mnemonic)


@pytest.mark.parametrize("case_id", [
    "s-c1-encre-introuvable", "s-c3-empreinte-sous-2col", "s-f5-empreinte-souple", "s-abreges-carte24",
    "s-rt-tronc", "s-pieges-mot-hex",
])
def test_right_count_reads_the_seed(case_id):
    words = CASES[case_id]["expected"]["words"]
    status, read_words = read(case_id, len(words))
    assert (status, read_words) == ("valid", words)


@pytest.mark.parametrize("case_id", ["s-securite-demi-carte", "s-securite-demi-carte-2"])
def test_half_of_a_24_word_card_is_not_read_as_12_words(case_id):
    """ The visible column of a 24-word card is a valid 12-word seed: with 24 words expected, it is refused. """
    assert read(case_id, 24) == ("not_found", [])


@pytest.mark.parametrize("case_id, word_count", [
    ("s-rt-tronc", 24), ("s-pieges-suite-12", 24), ("s-c3-empreinte-sous-2col", 12), ("s-abreges-carte24", 12),
])
def test_wrong_count_never_gives_a_sure_seed(case_id, word_count):
    status, words = read(case_id, word_count)
    assert status != "valid"
    assert status == "not_found" or len(words) == word_count


def test_count_applies_to_one_reading_only():
    from seedsigner.helpers.handwriting import page
    read("s-rt-tronc", 24)
    assert page.seed_lengths() == page.SEED_LENGTHS


def test_count_must_be_a_seed_length():
    import seedsigner.helpers.handwriting as hw
    with pytest.raises(ValueError):
        hw.read_seed(Image.new("L", (100, 100)), word_count=13)
