"""Le quitus doit pouvoir être émis à la date du jour OU à la date à laquelle
la cotisation a été intégralement payée (demande explicite de l'utilisateur),
plutôt que systématiquement à la date de clic sur « Émettre »."""
from datetime import date

import pytest

from app.routers.finance import _full_payment_date


class _FakePayment:
    def __init__(self, amount, payment_date):
        self.amount = amount
        self.payment_date = payment_date


class _FakeContrib:
    def __init__(self, total_amount, payments):
        self.total_amount = total_amount
        self.payments = payments


def test_full_payment_date_is_the_date_the_cumulative_total_is_reached():
    contrib = _FakeContrib(300, [
        _FakePayment(100, date(2026, 1, 10)),
        _FakePayment(150, date(2026, 2, 5)),
        _FakePayment(50, date(2026, 3, 1)),   # atteint les 300 ici
    ])
    assert _full_payment_date(contrib) == date(2026, 3, 1)


def test_full_payment_date_ignores_payment_order_in_list():
    # Les paiements ne sont pas forcément enregistrés dans l'ordre chronologique.
    contrib = _FakeContrib(300, [
        _FakePayment(50, date(2026, 3, 1)),
        _FakePayment(100, date(2026, 1, 10)),
        _FakePayment(150, date(2026, 2, 5)),
    ])
    assert _full_payment_date(contrib) == date(2026, 3, 1)


def test_full_payment_date_none_when_not_fully_paid():
    contrib = _FakeContrib(300, [_FakePayment(100, date(2026, 1, 10))])
    assert _full_payment_date(contrib) is None


def test_full_payment_date_none_when_no_payments():
    contrib = _FakeContrib(300, [])
    assert _full_payment_date(contrib) is None


def test_full_payment_date_none_when_total_due_is_zero():
    # Cotisation EXEMPT (rien dû) : pas de notion de "paiement intégral".
    contrib = _FakeContrib(0, [])
    assert _full_payment_date(contrib) is None
