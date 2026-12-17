import pytest

from config_store import DEFAULT_CONFIG, ProductConfig, design_price


def _pc(**kw):
    base = DEFAULT_CONFIG.products["tee"].model_dump()
    base.update(kw)
    return ProductConfig(**base)


def test_defaults_to_no_extra():
    pc = DEFAULT_CONFIG.products["tee"]
    assert pc.back_prices["INR"] == 0
    assert design_price(pc, {"front": [1], "back": [1]}, "INR") == pc.prices["INR"]


def test_extra_only_when_both_sides_printed():
    pc = _pc(back_prices={"INR": 150})
    assert design_price(pc, {"front": [1], "back": []}, "INR") == 799
    assert design_price(pc, {"front": [], "back": [1]}, "INR") == 799
    assert design_price(pc, {"front": [1], "back": [1]}, "INR") == 949
    assert pc.back_prices["USD"] == 0  # missing currencies fill with 0


def test_negative_extra_rejected():
    with pytest.raises(ValueError):
        _pc(back_prices={"INR": -5})
