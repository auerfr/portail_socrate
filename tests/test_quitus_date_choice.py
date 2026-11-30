"""Le quitus doit pouvoir être émis à la date du jour OU à la date du dernier
paiement enregistré (demande explicite de l'utilisateur), plutôt que
systématiquement à la date de clic sur « Émettre ».

_full_payment_date ne recalcule PAS un seuil "somme des paiements == montant
dû" : un frère payé à quelques centimes près (ex: 17 centimes, toléré par le
trésorier qui a lui-même mis le statut à PAID) ne doit jamais empêcher de
proposer cette date — régression trouvée après coup par l'utilisateur."""
from datetime import date

from app.routers.finance import _full_payment_date


class _FakePayment:
    def __init__(self, amount, payment_date):
        self.amount = amount
        self.payment_date = payment_date


class _FakeContrib:
    def __init__(self, total_amount, payments):
        self.total_amount = total_amount
        self.payments = payments


def test_full_payment_date_is_the_latest_payment_date():
    contrib = _FakeContrib(300, [
        _FakePayment(100, date(2026, 1, 10)),
        _FakePayment(150, date(2026, 2, 5)),
        _FakePayment(50, date(2026, 3, 1)),
    ])
    assert _full_payment_date(contrib) == date(2026, 3, 1)


def test_full_payment_date_ignores_payment_order_in_list():
    contrib = _FakeContrib(300, [
        _FakePayment(50, date(2026, 3, 1)),
        _FakePayment(100, date(2026, 1, 10)),
        _FakePayment(150, date(2026, 2, 5)),
    ])
    assert _full_payment_date(contrib) == date(2026, 3, 1)


def test_full_payment_date_tolerates_a_small_shortfall():
    # Le frère a payé 17 centimes de moins que le montant dû, le trésorier a
    # quand même marqué la cotisation PAID — la date doit rester proposée.
    contrib = _FakeContrib(300, [_FakePayment(299.83, date(2026, 3, 1))])
    assert _full_payment_date(contrib) == date(2026, 3, 1)


def test_full_payment_date_is_latest_even_if_partial():
    # En pratique jamais appelée hors PAID/EXEMPT (filtré en amont), mais la
    # fonction elle-même reste simple : dernière date de paiement, point.
    contrib = _FakeContrib(300, [_FakePayment(100, date(2026, 1, 10))])
    assert _full_payment_date(contrib) == date(2026, 1, 10)


def test_full_payment_date_none_when_no_payments():
    contrib = _FakeContrib(300, [])
    assert _full_payment_date(contrib) is None


def test_full_payment_date_none_for_exempt_without_payments():
    contrib = _FakeContrib(0, [])
    assert _full_payment_date(contrib) is None
