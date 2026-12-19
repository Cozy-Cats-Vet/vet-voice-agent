"""Cats-only practice: the script, prompt and tools turn away other species."""

from __future__ import annotations

import pytest

from vetagent.tools import CallState, ToolExecutor

APPT = {"patient_name": "Rex", "visit_type": "wellness exam", "urgency": "routine",
        "preferred_times": "mornings", "notes": "", "new_client": False}


async def matched(pims, phone="4105550142"):
    state = CallState(caller_number=phone)
    state.client = (await pims.find_clients_by_phone(phone))[0]
    return state


async def test_dog_appointment_request_is_refused(script, pims):
    state = await matched(pims)
    text, err = await ToolExecutor(pims, state, script).run("request_appointment", {**APPT, "species": "dog"})
    assert err and "only sees cats, not a dog" in text and "general veterinary practice" in text
    assert state.requests == []


async def test_cat_request_passes_and_record_species_wins(script, pims):
    state = await matched(pims)
    ex = ToolExecutor(pims, state, script)
    _, err = await ex.run("request_appointment", {**APPT, "patient_name": "Miso", "patient_id": "P2002", "species": "cat"})
    assert not err and len(state.requests) == 1
    # The pet record says cat, so a wrong species from the model doesn't block the request.
    state.requested_patients.clear()
    _, err = await ex.run("request_appointment", {**APPT, "patient_name": "Biscuit", "patient_id": "P2001", "species": "dog"})
    assert not err


async def test_record_of_another_species_is_refused(script, pims):
    state = await matched(pims)
    state.client.patients[0].species = "dog"  # e.g. an old record in the PIMS
    ex = ToolExecutor(pims, state, script)
    text, err = await ex.run("request_appointment", {**APPT, "patient_id": state.client.patients[0].id, "species": "cat"})
    assert err and "not a dog" in text


def test_sees_species(script):
    assert script.sees_species("cat") and script.sees_species("Cats") and script.sees_species("")
    assert not script.sees_species("dog") and not script.sees_species("rabbit")
    script.clinic.species_seen = []
    assert script.sees_species("dog")


def test_prompt_and_config_are_cats_only(script):
    prompt = script.render_system_prompt()
    assert "Species seen: cats" in prompt and "cats-only practice" in prompt
    assert "your cat today" in script.greeting.unknown_caller
    assert all(t.species == ["cat"] for t in script.booking.types)
    assert "bloat" not in {f.id for f in script.red_flags}
    assert "puppy" not in prompt.lower() and "dog flea" in prompt


@pytest.mark.parametrize("word", ["cat", "Cats", "kitten", "kittens", "kitty", "kitties", "feline"])
def test_cat_words_are_cats(script, word):
    assert script.sees_species(word)


@pytest.mark.parametrize("word", ["dog", "puppy", "rabbit", "ferret"])
def test_other_species_are_not(script, word):
    assert not script.sees_species(word)
