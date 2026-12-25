"""Temporary CI proof: intentionally fails so draft PR proves red status."""


def test_intentional_red_proof() -> None:
    assert False, "intentional failure to prove sov-workflow CI turns red"
