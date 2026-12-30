from __future__ import annotations

from decimal import Decimal

from hypothesis import given, settings, strategies as st

from engine.optimizer import optimize_offers
from models import Coupon, Offer, StoreKnowledge, UserPreferences, quantize_money

_money = st.decimals(min_value=Decimal("0.01"), max_value=Decimal("3000.00"), places=2)
_zero_money = st.decimals(min_value=Decimal("0.00"), max_value=Decimal("500.00"), places=2)
_domains = st.sampled_from(["a-shop.example", "b-shop.example", "c-shop.example"])


def _prefs() -> UserPreferences:
    return UserPreferences(
        id=1, postal_code="16121", country_code="IT", target_currency="EUR",
        require_paypal=False, blocked_couriers=[], blocked_domains=[],
        max_delivery_days=None, allow_refurbished=False, preferred_languages=[],
    )


@settings(max_examples=50, deadline=None)
@given(price=_money, ship=_zero_money, qty=st.integers(min_value=1, max_value=5), domain=_domains, seed=st.integers(min_value=1, max_value=10000))
def test_property_unverified_coupons_never_change_totals(price, ship, qty, domain, seed):
    # A spread of unverified percent, fixed and free-shipping coupons derived from seed.
    offer = Offer(
        id=1, product_id=1, url=f"https://{domain}/p", domain=domain,
        unit_price=price, converted_unit_price=price, currency="EUR",
        shipping_cost=ship, converted_shipping_cost=ship, shipping_known=True, in_stock=True,
    )
    unverified = [
        Coupon(product_id=1, domain=domain, code=f"U{i}", discount_type=dt, discount_value=val, min_order_amount=mo, verified=False, stackable=True)
        for i, (dt, val, mo) in enumerate([
            ("percent", Decimal((seed % 70) + 1), Decimal("0.00")),
            ("fixed", Decimal((seed % 90) + 5), Decimal("10.00")),
            ("free_shipping", Decimal("0.00"), Decimal("0.00")),
        ])
    ]
    r_base = optimize_offers([offer], [], {}, _prefs(), target_qty=qty, max_extra_qty=1, dest_country="IT")
    r_unv = optimize_offers([offer], unverified, {}, _prefs(), target_qty=qty, max_extra_qty=1, dest_country="IT")
    t_base = sorted((c.quantity, str(c.total_cost), tuple(c.applied_coupons)) for c in r_base.candidates)
    t_unv = sorted((c.quantity, str(c.total_cost), tuple(c.applied_coupons)) for c in r_unv.candidates)
    assert t_base == t_unv


@settings(max_examples=60, deadline=None)
@given(
    price=_money, ship=_zero_money, ship_known=st.booleans(), threshold=_zero_money | st.none(),
    qty=st.integers(min_value=1, max_value=5), domain=_domains,
    extra_val=st.decimals(min_value=Decimal("0"), max_value=Decimal("100"), places=2),
    extra_type=st.sampled_from(["fixed", "percent", "free_shipping"]),
)
def test_property_verified_nonstacking_extra_coupon_never_raises_best_total(price, ship, ship_known, threshold, qty, domain, extra_val, extra_type):
    offer = Offer(
        id=1, product_id=1, url=f"https://{domain}/p", domain=domain,
        unit_price=price, converted_unit_price=price, currency="EUR",
        shipping_cost=ship, converted_shipping_cost=ship, shipping_known=ship_known,
        free_shipping_threshold=threshold, free_shipping_threshold_currency="EUR", in_stock=True,
    )
    base_coupon = Coupon(
        product_id=1, domain=domain, code="BASE5", discount_type="percent", discount_value=Decimal("5"),
        verified=True, stackable=False,
    )
    extra = Coupon(
        product_id=1, domain=domain, code="EXTRA", discount_type=extra_type, discount_value=extra_val,
        verified=True, stackable=False, min_qty=1,
    )
    r1 = optimize_offers([offer], [base_coupon], {}, _prefs(), target_qty=qty, max_extra_qty=1, dest_country="IT")
    r2 = optimize_offers([offer], [base_coupon, extra], {}, _prefs(), target_qty=qty, max_extra_qty=1, dest_country="IT")
    assert r1.best_for_target_qty is not None and r2.best_for_target_qty is not None
    assert r2.best_for_target_qty.total_cost <= r1.best_for_target_qty.total_cost

    # Internal arithmetic consistency on every candidate.
    for c in r2.candidates:
        assert c.total_cost >= Decimal("0.00")
        assert c.shipping_cost >= Decimal("0.00")
        assert c.effective_unit_cost == quantize_money(c.total_cost / Decimal(c.quantity))
        for code in c.applied_coupons:
            assert code in {"BASE5", "EXTRA"}
