from vetagent.sip.handoff import desk_display, identity_header, introduction


def test_identity_header_is_clean():
    assert identity_header('Clawdia: Dana "D" Morales\r\nX: y', "(410) 555-0142", "pbx") == \
        '"Clawdia: Dana D MoralesX: y" <sip:4105550142@pbx>'
    assert identity_header("", "", "pbx") == "<sip:anonymous@pbx>"


def test_desk_display_and_introduction():
    assert desk_display("Clawdia", "", "4105550142", "routine") == "Clawdia: 4105550142"
    assert desk_display("Clawdia", "Priya Shah", "", "emergency") == "Clawdia: Priya Shah, emergency"
    assert introduction("Clawdia", "", "emergency", "Cat collapsed.") == (
        "Hi, it's Clawdia with a transfer: a caller who isn't on file. This is an emergency. Cat collapsed. "
        "Connecting you now.")
    assert introduction("Clawdia", "Dana Morales", "routine", "") == \
        "Hi, it's Clawdia with a transfer: Dana Morales. Connecting you now."
