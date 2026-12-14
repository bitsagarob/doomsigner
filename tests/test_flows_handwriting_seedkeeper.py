"""
End to end: a photo of handwritten words, read by the real Haller-1 engine, becomes
the loaded seed, and Backup Seed > "To SeedKeeper" writes that seed to the card.

The page is a synthetic regression page of the fork (tests/handwriting_regression,
case s-rt-tronc: 12 words and the fingerprint 96e60f80 written under them). Only the
Screens and the card are stand-ins; the photo goes through Camera.decode_frame and
the reading engine (needs the C library: make -C src/seedsigner/helpers/handwriting/native).
"""
import hashlib
import io
import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

# Must import test base before the Controller
from base import FlowTest, FlowStep

from embit.bip39 import WORDLIST
from seedsigner.controller import Controller
from seedsigner.gui.screens import seed_screens
from seedsigner.helpers import seedkeeper_utils
from seedsigner.helpers.handwriting import native
from seedsigner.models.settings_definition import SettingsConstants
from seedsigner.views import handwritten_views, seed_views
from seedsigner.views.view import MainMenuView

REGRESSION = os.path.join(os.path.dirname(__file__), "handwriting_regression")
CASE = next(case for case in json.load(open(os.path.join(REGRESSION, "cases.json")))["cases"]
            if case["id"] == "s-rt-tronc")
WORDS = CASE["expected"].get("words") or CASE["truth"]


def bip39_entropy(words: list[str]) -> bytes:
    """ The entropy a BIP39 mnemonic encodes: 11 bits per word, without the checksum bits. """
    bits = "".join(format(WORDLIST.index(word), "011b") for word in words)
    entropy_bits = len(bits) * 32 // 33
    return int(bits[:entropy_bits], 2).to_bytes(entropy_bits // 8, "big")


def sensor_jpeg(page: Image.Image, camera_rotation: int) -> bytes:
    """ The page as the camera delivers it: Camera.decode_frame turns it upright again. """
    stream = io.BytesIO()
    page.rotate(-(90 + camera_rotation), expand=True).save(stream, format="JPEG", quality=95)
    return stream.getvalue()


class FakeSeedKeeper:
    """ The card connector calls SaveToSeedkeeperView makes, recording what it writes. """
    def __init__(self):
        self.headers = []
        self.imported = []

    def card_get_status(self):
        return None, 0x90, 0x00, {"protocol_minor_version": 2}

    def seedkeeper_get_status(self):
        return None, 0x90, 0x00, {"free_memory": 4096}

    def make_header(self, secret_type, export_rights, label, subtype=0):
        self.headers.append(secret_type)
        return "00" * 20

    def seedkeeper_import_secret(self, secret_dic):
        self.imported.append(secret_dic)
        return 1, "00000000"


class TestHandwrittenSeedToSeedKeeper(FlowTest):

    def test_written_seed_saved_to_seedkeeper(self, monkeypatch):
        try:
            native.load()
        except native.LibraryNotBuilt:
            pytest.skip("C library not built (make -C src/seedsigner/helpers/handwriting/native)")

        self.settings.set_value(SettingsConstants.SETTING__HANDWRITTEN_SEEDS, SettingsConstants.OPTION__ENABLED)
        self.settings.set_value(SettingsConstants.SETTING__SMARTCARD_SUPPORT, SettingsConstants.OPTION__ENABLED)
        camera_rotation = int(self.settings.get_value(SettingsConstants.SETTING__CAMERA_ROTATION))
        photo = sensor_jpeg(Image.open(os.path.join(REGRESSION, CASE["image"])), camera_rotation)

        card = FakeSeedKeeper()
        monkeypatch.setattr(seedkeeper_utils, "init_satochip", lambda *a, **k: card)
        monkeypatch.setattr(seed_screens, "SeedAddPassphraseScreen",
                            lambda **kwargs: SimpleNamespace(display=lambda: {"passphrase": kwargs["passphrase"]}))
        monkeypatch.setattr("seedsigner.gui.screens.screen.LoadingScreenThread", MagicMock)
        # pysatochip is mocked in the test environment: its real wordlist table and helper
        monkeypatch.setattr(seed_views, "BIP39_WORDLIST_DIC", {0x00: "english"})
        monkeypatch.setattr(seed_views, "dict_swap_keys_values", lambda d: {v: k for k, v in d.items()})

        def read_with_engine(view):
            """ Runs the reading the Screen would run, with the real engine. """
            run_screen = view.run_screen
            def run_reading(Screen, **kwargs):
                run_screen(Screen, **kwargs)
                silent = lambda *args, **kwargs: None
                return kwargs["read_function"](SimpleNamespace(
                    show_photo=silent, report_progress=silent, show_word=silent, show_stage=silent))
            view.run_screen = run_reading

        self.run_sequence([
            FlowStep(MainMenuView, button_data_selection=MainMenuView.SEEDS),
            FlowStep(seed_views.SeedsMenuView, is_redirect=True),
            FlowStep(seed_views.LoadSeedView, button_data_selection=seed_views.LoadSeedView.SCAN_HANDWRITTEN),
            FlowStep(handwritten_views.HandwrittenWordCountView, screen_return_value=0),  # 12 words
            FlowStep(handwritten_views.HandwrittenScanView, screen_return_value=photo),
            FlowStep(handwritten_views.HandwrittenReadView, before_run=read_with_engine),
            FlowStep(handwritten_views.HandwrittenStatusView, button_data_selection=handwritten_views.HandwrittenStatusView.REVIEW),
            FlowStep(handwritten_views.HandwrittenReviewView, button_data_selection=handwritten_views.HandwrittenReviewView.DONE),
            FlowStep(seed_views.SeedFinalizeView, button_data_selection=seed_views.SeedFinalizeView.FINALIZE),
            FlowStep(seed_views.SeedOptionsView, button_data_selection=seed_views.SeedOptionsView.BACKUP),
            FlowStep(seed_views.SeedBackupView, button_data_selection=seed_views.SeedBackupView.TO_SEEDKEEPER),
            FlowStep(seed_views.SaveToSeedkeeperView, screen_return_value=0),
            FlowStep(seed_views.SeedOptionsView),
        ])

        # The seed loaded is the one written on the page, with the fingerprint written under it
        seeds = Controller.get_instance().storage.seeds
        assert [seed.mnemonic_list for seed in seeds] == [WORDS]
        assert seeds[0].get_fingerprint() == CASE["expected"]["fingerprint"]

        # The card received that seed: BIP39 master seed, wordlist, entropy, empty passphrase
        assert card.headers == ["Masterseed"]
        assert len(card.imported) == 1
        secret = card.imported[0]["secret_list"]
        master_seed = hashlib.pbkdf2_hmac("sha512", " ".join(WORDS).encode(), b"mnemonic", 2048)
        entropy = bip39_entropy(WORDS)
        assert secret == [len(master_seed), *master_seed, 0x00, len(entropy), *entropy, 0]
