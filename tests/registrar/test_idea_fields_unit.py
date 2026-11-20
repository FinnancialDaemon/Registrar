"""Optional content fields `interpretation` and `assumptions` (Analysts Phase 1, required there for user theses; optional here)."""
import pytest

from registrar.bundle import BundleRefused, check_frozen, parse, sha256
from s4_helpers import dumps, reseal_row, row, seal

pytestmark = pytest.mark.unit


def frozen(mutate, reseal=True):
    r = row(1)
    mutate(r["payload"]["content"])
    if reseal:
        reseal_row(r)
    return parse(dumps(seal([r]))).rows[0]


def refused(mutate, match, reseal=True):
    with pytest.raises(BundleRefused, match=match):
        check_frozen(frozen(mutate, reseal))


def test_accepted_with_both_fields_and_kept_in_content():
    def add(c):
        c["interpretation"] = "La acción subirá tras el anuncio, según entendí: ¿más allá del ruido?"
        c["assumptions"] = ["Entiendo 'subir' como retorno > 5%", "Horizonte en sesiones, no días naturales"]
    out = check_frozen(frozen(add))
    assert out["content"]["interpretation"].startswith("La acción")
    assert len(out["content"]["assumptions"]) == 2
    assert out["content_hash"] == sha256(frozen(add).payload["content"])   # the hash covers the whole content, fields included


def test_fields_stay_optional():
    out = check_frozen(frozen(lambda c: None))
    assert "interpretation" not in out["content"] and "assumptions" not in out["content"]


def test_boundary_lengths_accepted():
    def add(c):
        c["interpretation"] = "x" * 500
        c["assumptions"] = ["y" * 300] * 10
    check_frozen(frozen(add))


@pytest.mark.parametrize("value", [5, None, ["a"], {"a": 1}, "", "   ", "x" * 501, "bad\x00text", "bad\x07text"])
def test_interpretation_refused(value):
    refused(lambda c: c.update(interpretation=value), "interpretation must be text")


@pytest.mark.parametrize("value", ["text", None, 3, {}, [], ["a"] * 11, [5], [None], [""], ["  "], ["y" * 301], ["ok", "bad\x1btext"]])
def test_assumptions_refused(value):
    refused(lambda c: c.update(assumptions=value), "assumptions(\\[\\d\\])? must be")


def test_unknown_key_still_refused():
    refused(lambda c: c.update(interpretation="ok", surprise="x"), "unknown key")


def test_altering_fields_after_hashing_is_refused():
    def add(c):
        c["interpretation"] = "original"
    r = row(1)
    add(r["payload"]["content"])
    reseal_row(r)
    r["payload"]["content"]["interpretation"] = "altered"
    with pytest.raises(BundleRefused):
        check_frozen(parse(dumps(seal([r]))).rows[0])
