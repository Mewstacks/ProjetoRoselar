"""Juros do crédito 7x+ entram por dentro no total do cliente.

Total = (produtos + frete) ÷ (1 − taxa) sobre o que é financiado. De 1x a 6x, PIX,
dinheiro, débito e preço final digitado não mudam. Vendas fechadas antes da regra
mantêm o total antigo.
"""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase

from core.models import Customer, PaymentTariff
from sales.margin import embed_interest, simulate_quote
from sales.models import Quote, QuoteStatus

User = get_user_model()


class EmbedInterestMathTests(TestCase):
    def test_financed_part_is_grossed_up_and_down_payment_is_not(self):
        total, first, second = embed_interest(D("1000"), fee_1=D("10"), down_payment=D("200"))
        # 200 + 800 / 0,90
        self.assertEqual(total, D("1088.89"))
        self.assertEqual((first, second), (total, D("0")))

    def test_no_fee_means_no_change(self):
        self.assertEqual(embed_interest(D("1000"))[0], D("1000.00"))

    def test_split_uses_the_customer_visible_first_leg(self):
        # 1ª parte 450 com 10% cobre 405 da base; sobram 595 com 20%
        total, first, second = embed_interest(
            D("1000"), fee_1=D("10"), fee_2=D("20"), split_amount=D("450"),
        )
        self.assertEqual(first, D("450"))
        self.assertEqual(second, D("743.75"))
        self.assertEqual(total, D("1193.75"))

    def test_split_first_leg_covering_everything_is_capped(self):
        total, first, second = embed_interest(
            D("1000"), fee_1=D("10"), split_amount=D("5000"),
        )
        self.assertEqual((total, second), (D("1111.11"), D("0")))


class QuoteInterestTests(TestCase):
    def setUp(self):
        self.seller = User.objects.create_user(username="v", password="x", role="SELLER")
        self.customer = Customer.objects.create(name="Cliente")
        for installments, fee in ((6, "3.00"), (8, "10.50")):
            PaymentTariff.objects.update_or_create(
                payment_type="CREDIT_CARD", installments=installments,
                defaults={"fee_percent": D(fee)},
            )
        self.n = 0

    def quote(self, **kw):
        self.n += 1
        data = dict(
            number=f"INT-{self.n}", customer=self.customer, seller=self.seller,
            status=QuoteStatus.DRAFT, quote_date=date(2026, 11, 26),
            freight_responsible="STORE", freight_value=D("225.00"), delivery_days_min=1,
            payment_type="CREDIT_CARD", payment_installments=8, payment_fee_percent=D("10.50"),
        )
        data.update(kw)
        quote = Quote.objects.create(**data)
        quote.items.create(product_name="Sofá", quantity=1, unit_value=D("2251.20"))
        quote.refresh_from_db()
        return quote

    def test_photo_case_total_and_installments(self):
        quote = self.quote()
        # (2251,20 + 225) ÷ 0,895
        self.assertEqual(quote.total_value_snapshot, D("2766.70"))
        ctx = simulate_quote(quote)
        self.assertEqual(ctx["final_total"], D("2766.70"))
        self.assertEqual(ctx["installment_value_1"].quantize(D("0.01")), D("345.84"))
        self.assertEqual(ctx["interest_embedded_value"], D("2766.70") - D("2476.20"))

    def test_simulator_and_saved_total_agree(self):
        quote = self.quote(down_payment_value=D("500.00"))
        self.assertEqual(simulate_quote(quote)["final_total"], quote.total_value_snapshot)

    def test_interest_starts_at_the_first_installment(self):
        # Regra da dona (30/11): juros desde a 1ª parcela, não só de 7x em diante.
        # Tudo vira valor à vista (produtos + frete), tira a entrada e o financiado
        # leva ÷ (1 − taxa). Vale para 1x, 2x... 6x.
        for installments in (1, 2, 6):
            PaymentTariff.objects.update_or_create(
                payment_type="CREDIT_CARD", installments=installments,
                defaults={"fee_percent": D("3.00")},
            )
            quote = self.quote(payment_installments=installments, payment_fee_percent=D("3.00"))
            # (2251,20 + 225) ÷ 0,97
            self.assertEqual(quote.total_value_snapshot, D("2552.78"), installments)
            self.assertEqual(simulate_quote(quote)["final_total"], D("2552.78"), installments)

    def test_down_payment_is_not_financed_on_any_installment(self):
        quote = self.quote(
            payment_installments=3, payment_fee_percent=D("3.00"),
            down_payment_value=D("500.00"),
        )
        # 500 + (2476,20 − 500) ÷ 0,97
        self.assertEqual(quote.total_value_snapshot, D("2537.32"))
        self.assertEqual(simulate_quote(quote)["final_total"], D("2537.32"))

    def test_pix_and_cash_are_untouched(self):
        quote = self.quote(payment_type="PIX", payment_installments=1, payment_fee_percent=D("0"))
        self.assertEqual(quote.total_value_snapshot, D("2476.20"))

    def test_typed_final_price_is_not_touched(self):
        quote = self.quote(total_override=D("2400.00"))
        self.assertEqual(quote.calculate_rounded_total(), D("2400.00"))
        self.assertEqual(simulate_quote(quote)["final_total"], D("2400.00"))

    def test_commission_is_on_total_with_interest_minus_freight(self):
        # Regra da dona (30/11): comissão = 3% de (total com juros − frete).
        ctx = simulate_quote(self.quote())
        # (2766,70 − 225) × 3%
        self.assertEqual(ctx["seller_commission_gross_value"], D("76.25"))

    def test_commission_base_grows_with_interest_from_1x(self):
        PaymentTariff.objects.update_or_create(
            payment_type="CREDIT_CARD", installments=1, defaults={"fee_percent": D("3.00")},
        )
        ctx = simulate_quote(self.quote(payment_installments=1, payment_fee_percent=D("3.00")))
        # (2552,78 − 225) × 3%
        self.assertEqual(ctx["seller_commission_gross_value"], D("69.83"))

    def test_commission_without_interest_is_on_the_products(self):
        quote = self.quote(payment_type="PIX", payment_installments=1, payment_fee_percent=D("0"))
        # (2476,20 − 225) × 3%
        self.assertEqual(simulate_quote(quote)["seller_commission_gross_value"], D("67.54"))

    def test_typed_final_price_commission_is_unchanged(self):
        quote = self.quote(total_override=D("2400.00"))
        # Preço digitado: o frete sai com a taxa, 225 ÷ 0,895; (2400 − 251,40) × 3%
        self.assertEqual(simulate_quote(quote)["seller_commission_gross_value"], D("64.46"))

    def test_sold_quote_before_the_rule_keeps_its_total(self):
        quote = self.quote(interest_embedded=False)
        self.assertEqual(quote.total_value_snapshot, D("2476.20"))

    def test_interest_is_not_counted_as_a_price_increase(self):
        quote = self.quote()
        gap, _pct = quote.calculate_real_gap()
        self.assertEqual(gap, D("0.00"))


class NetSalesWithoutInterestTests(QuoteInterestTests):
    def test_net_sales_drops_freight_and_interest(self):
        quote = self.quote()
        self.assertEqual(quote.interest_snapshot, D("290.50"))
        self.assertEqual(quote.net_sales_value, D("2251.20"))
        self.assertEqual(simulate_quote(quote)["net_sales_value"], D("2251.20"))

    def test_6x_net_sales_drops_freight_and_interest(self):
        quote = self.quote(payment_installments=6, payment_fee_percent=D("3.00"))
        # Juros desde 1x: 6x também sai da venda líquida. (2476,20 ÷ 0,97) − 2476,20
        self.assertEqual(quote.interest_snapshot, D("76.58"))
        self.assertEqual(quote.net_sales_value, D("2251.20"))


class FreezeSoldCreditMigrationTests(QuoteInterestTests):
    """Venda fechada sob a regra antiga (1x-6x sem juros) não muda de total."""

    def _run(self):
        import importlib

        from django.apps import apps

        mod = importlib.import_module("sales.migrations.0041_freeze_sold_credit_up_to_6x")
        mod.freeze_sold_without_interest(apps, None)

    def test_sold_up_to_6x_is_frozen(self):
        quote = self.quote(
            status=QuoteStatus.CONVERTED, payment_installments=3,
            payment_fee_percent=D("3.00"),
        )
        self.assertTrue(quote.interest_embedded)
        self._run()
        quote.refresh_from_db()
        self.assertFalse(quote.interest_embedded)

    def test_sold_with_a_7x_leg_keeps_its_interest(self):
        quote = self.quote(status=QuoteStatus.CONVERTED)
        self._run()
        quote.refresh_from_db()
        self.assertTrue(quote.interest_embedded)

    def test_open_quote_is_not_frozen(self):
        quote = self.quote(payment_installments=3, payment_fee_percent=D("3.00"))
        self._run()
        quote.refresh_from_db()
        self.assertTrue(quote.interest_embedded)
