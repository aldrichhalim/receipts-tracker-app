"""Exact fields read from an e-receipt's own markup, before any OCR.

The rows mimic the cell layout `mail.structured_rows` produces for the formats
seen in practice (bank card notification, bank transfer journal, ride and food
app receipts). Every name, ID and number here is invented.
"""

from __future__ import annotations

import pytest

from receiptscanner import pipeline
from receiptscanner.mail import iter_mbox
from receiptscanner.parsing import email_warning, parse_email_rows

from helpers import build_mbox, make_message

CATS = ["Makanan & Minuman", "Transportasi", "Lainnya"]

CARD_CHARGE = [
    ["Yth. Pemegang Kartu Kredit BANK,"],
    ["Terima kasih telah bertransaksi menggunakan Kartu Kredit BANK:"],
    ["Nomor Customer", ":", "0000000011112222"],
    ["Nomor Kartu", ":", "123456XXXX9999"],
    ["Merchant / ATM", ":", "Grab* A-B7QOX0ZZWW12AV"],
    ["Pada Tanggal", ":", "03-11-2026 18:14:15 WIB"],
    ["Sejumlah", ":", "Rp58.000,00"],
]
CARD_REVERSAL = [
    ["Yth. Pemegang Kartu Kredit BANK,"],
    ["Kami informasikan adanya transaksi reversal/void:"],
    ["Merchant / ATM", ":", "Grab* A-B7QOX0ZZWW12AV"],
    ["Pada Tanggal", ":", "04-11-2026 09:00:00 WIB"],
    ["Sejumlah", ":", "Rp58.000,00"],
]
TAXI_CHARGE = [
    ["Terima kasih telah bertransaksi menggunakan Kartu Kredit BANK:"],
    ["Nomor Kartu", ":", "123456XXXX9999"],
    ["Merchant / ATM", ":", "BLUE BIRD GROUP"],
    ["Pada Tanggal", ":", "07-11-2026 09:05:30 WIB"],
    ["Sejumlah", ":", "Rp64.000,00"],
]
QRIS = [
    ["Status", ":", "Successful"],
    ["Transaction Date", ":", "02 Nov 2026 12:14:23"],
    ["Transaction Type", ":", "QRIS Payment"],
    ["Payment to", ":", "Kopi Contoh"],
    ["Merchant PAN", ":", "9360000000000000001"],
    ["Total Payment", ":", "IDR 13,500.00"],
]
GRAB_RIDE = [
    ["GrabCar"],
    ["Picked up on 28 November 2026 Booking ID: A-B7QOX0ZZWW12AV"],
    ["Total Paid", "Rp64.000"],
    ["Fare", "58.500"],
    ["Promo/ Discount", "-8.500"],
    ["Total Paid", "64.000"],
    ["9999", "64.000"],
]
TAXI_RECEIPT = [
    ["ID: 1000000001", "Saturday, 07 Nov 2026"],
    ["Fare", "Rp60.000"],
    ["Pick-up • 08:22 Somewhere"],
    ["Destination • 09:04 Elsewhere"],
    ["Subtotal", "Rp60.000"],
    ["Tip", "Rp20.000"],
    ["Total", "Rp84.000"],
    ["Payment method", "********9999"],
]


def parse(rows):
    return parse_email_rows(rows, CATS, fallback_date="2026-01-01", default_currency="IDR")


class TestExactFields:
    def test_card_charge_takes_the_charged_amount_not_the_card_number(self):
        got = parse(CARD_CHARGE)
        assert (got.amount, got.currency, got.entry_date) == ("58000", "IDR", "2026-11-03")

    def test_grab_rows_are_titled_by_the_exact_booking_id(self):
        # Ambiguous glyphs (O/0/Q) are exactly what OCR used to get wrong.
        assert parse(CARD_CHARGE).name == "Grab A-B7QOX0ZZWW12AV"
        assert parse(GRAB_RIDE).name == "Grab A-B7QOX0ZZWW12AV"

    def test_the_same_booking_from_both_sources_gets_the_same_title(self):
        assert parse(CARD_CHARGE).name == parse(GRAB_RIDE).name

    def test_grab_receipt_takes_total_paid_not_the_fare(self):
        assert parse(GRAB_RIDE).amount == "64000"

    def test_taxi_charge_is_titled_with_its_card_time(self):
        assert parse(TAXI_CHARGE).name == "Bluebird 0905"

    def test_taxi_receipt_takes_the_total_not_the_subtotal(self):
        got = parse(TAXI_RECEIPT)
        assert (got.amount, got.entry_date, got.name) == ("84000", "2026-11-07", "Bluebird 0904")

    def test_bank_journal_reads_payee_amount_and_date(self):
        got = parse(QRIS)
        assert (got.name, got.amount, got.entry_date) == ("Kopi Contoh", "13500", "2026-11-02")

    def test_unlabelled_markup_returns_none_so_ocr_takes_over(self):
        assert parse([["Thanks for shopping"], ["Item", "12.000"]]) is None


class TestWarnings:
    def test_a_reversal_is_flagged(self):
        assert "reversal" in email_warning(CARD_REVERSAL).lower()

    @pytest.mark.parametrize("rows", [GRAB_RIDE, TAXI_RECEIPT])
    def test_a_card_paid_app_receipt_is_flagged(self, rows):
        assert "card" in email_warning(rows).lower()

    @pytest.mark.parametrize("rows", [CARD_CHARGE, TAXI_CHARGE, QRIS])
    def test_a_payment_notification_is_not_flagged(self, rows):
        assert email_warning(rows) == ""

    def test_a_cash_ride_is_not_flagged(self):
        cash = [r for r in GRAB_RIDE if r[0] != "9999"] + [["Cash", "64.000"]]
        assert email_warning(cash) == ""


def test_process_email_uses_the_exact_text_without_ocr(tmp_path, config, monkeypatch):
    def no_ocr(*_):
        raise AssertionError("OCR must not run when the markup states the fields")

    monkeypatch.setattr(pipeline, "run_ocr", no_ocr)
    html = "<table>" + "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in CARD_CHARGE
    ) + "</table>"
    box = build_mbox(tmp_path / "in.mbox", [make_message(html=html)])
    (item,) = iter_mbox(box, tmp_path / "att")
    out = pipeline.process_email(item, config)
    assert (out.suggestion.name, out.suggestion.amount) == ("Grab A-B7QOX0ZZWW12AV", "58000")
    assert "Sejumlah" in out.ocr.text and out.has_image
