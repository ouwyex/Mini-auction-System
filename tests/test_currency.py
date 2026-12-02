from currency import money


def test_amounts_are_shown_in_tenge_with_spaces_between_thousands():
    assert money(27500) == "27 500 ₸"
    assert money(1250.5) == "1 250.50 ₸"     # tiyn are shown only when there are any
    assert money(0.45) == "0.45 ₸"
    assert money(1000000) == "1 000 000 ₸"
    assert money(-55.5) == "-55.50 ₸"
    assert money(None) == "0 ₸"
