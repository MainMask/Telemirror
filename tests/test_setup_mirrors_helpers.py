"""Sign-off coverage for setup_mirrors pure helpers: they decide which channels
get paired / renamed / deleted, so mis-matching could mis-target a destructive op."""

from types import SimpleNamespace

from telemirror.tasks import setup_mirrors as sm


def test_has_de_sklad_variants():
    assert sm.has_de_sklad("News DÈ SKLAD 🗝")
    assert sm.has_de_sklad("News DE SKLAD")
    assert not sm.has_de_sklad("News ❇️ Polyrate")


def test_to_polyrate_replaces_trailer_and_appends_suffix():
    assert sm.to_polyrate("CRYPTO ANGEL 🏴‍☠️ DÈ SKLAD") == "CRYPTO ANGEL ❇️ Polyrate"
    assert sm.to_polyrate("VECTRUM CLUB 🏴‍☠️DÈ SKLAD") == "VECTRUM CLUB ❇️ Polyrate"
    assert sm.to_polyrate("Pentagon Pro 🏴‍☠️ DE SKLAD") == "Pentagon Pro ❇️ Polyrate"
    # no trailer → suffix is just appended (Q4: «Activity | …»)
    assert sm.to_polyrate("Activity | Начинающий дропхантер") == (
        "Activity | Начинающий дропхантер ❇️ Polyrate"
    )


def test_name_key_strips_brand_and_emoji():
    assert sm.name_key("Deals 🗝 DÈ SKLAD") == sm.name_key("Deals ❇️ Polyrate")
    assert sm.name_key("Deals Polyrate") == "Deals"


def test_classify_donor():
    assert sm.classify_donor("CRYPTO ANGEL 🏴‍☠️ DÈ SKLAD") == "live"
    assert sm.classify_donor("Maloletoff Education 2024 🏴‍☠️ DÈ SKLAD") == "course"
    assert sm.classify_donor("Activity | Курс для новичков 2024") == "course"
    assert sm.classify_donor("Some Other Channel 🏴‍☠️ DÈ SKLAD") == "unknown"
    # an already-created recipient must never be picked up as a donor
    assert sm.classify_donor("CRYPTO ANGEL ❇️ Polyrate") == "unknown"
    assert sm.classify_donor("CRYPTO ANGEL Polyrate") == "unknown"  # renamed without the ❇️


def test_a_chat_merely_named_polyrate_is_not_a_recipient():
    """Only the "❇️ Polyrate" suffix marks a recipient: the brand's own chat
    ("Polyrate Chat", name_key "Chat") must not be matched to a donor."""
    own_chat = _dialog("Polyrate Chat", megagroup=True)
    assert sm.build_recipient_index([own_chat]) == {}


def test_find_recipient_exact_then_fuzzy():
    exact = SimpleNamespace(title="Deals Polyrate")
    fuzzy = SimpleNamespace(title="Deals ❇️ Polyrate")
    recipients = {"Deals ❇️ Polyrate": [fuzzy], "Other Polyrate": [object()]}

    # exact title wins when present
    assert sm.find_recipient("Deals ❇️ Polyrate", recipients) is fuzzy
    # otherwise fall back to brand/emoji-stripped name match
    assert sm.find_recipient("Deals Polyrate", {**recipients, "Deals Polyrate": [exact]}) is exact
    assert sm.find_recipient("Deals Polyrate", recipients) is fuzzy
    assert sm.find_recipient("Nonexistent Polyrate", recipients) is None


def _dialog(title, **flags):
    return SimpleNamespace(title=title, entity=SimpleNamespace(
        broadcast=flags.get("broadcast", False), megagroup=flags.get("megagroup", False)))


def test_a_same_named_recipient_of_another_type_is_passed_over():
    """Regression: the index kept one dialog per title (the last) — a
    same-named supergroup hid the channel create-pairs had made, so build-config
    could write the direction to it and create-pairs made another channel."""
    group = _dialog("A ❇️ Polyrate", megagroup=True)
    channel = _dialog("A ❇️ Polyrate", broadcast=True)
    recipients = sm.build_recipient_index([channel, group])
    assert sm.find_recipient("A ❇️ Polyrate", recipients, "channel") is channel
    assert sm.find_recipient("A ❇️ Polyrate", recipients, "supergroup") is group
    donor = _dialog("A 🏴‍☠️ DÈ SKLAD", broadcast=True)
    assert sm._pair_status(donor, recipients)[1:3] == (channel, True)
    only_group = sm.build_recipient_index([group])
    assert sm._pair_status(donor, only_group)[2:] == (False, " (found as supergroup, not channel)")
