"""Testes dos relatórios.

Cobrem os defeitos que motivaram a auditoria: comissão divergente do motor de
margem, descontos contaminados por orçamentos cancelados, ranking de produtos
que não reconciliava com o faturamento e exportação que ignorava os filtros.
"""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages.storage.cookie import CookieStorage
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import Customer, PaymentTariff, PaymentMethodType, SalesGoal
from core.views import _cycle_choices, _product_revenue, _report_period
from sales.margin import persist_quote_commission, simulate_quote
from sales.models import CommissionSource, Quote, QuoteCommissionSplit, QuoteStatus

User = get_user_model()


class ReportTestBase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="admin", password="x", role="ADMIN")
        self.seller = User.objects.create_user(username="vendedor", password="x", role="SELLER")
        self.customer = Customer.objects.create(name="Cliente Teste")
        self.today = timezone.localdate()
        self.client.login(username="admin", password="x")

    def _tariff(self, payment_type, installments, fee):
        # As migrações já semeiam tarifas padrão; aqui só fixamos o valor.
        obj, _ = PaymentTariff.objects.update_or_create(
            payment_type=payment_type, installments=installments,
            defaults={"fee_percent": Decimal(fee)},
        )
        return obj

    def _sale(self, number, *, items, sold_on=None, seller=None, **kwargs):
        quote = Quote.objects.create(
            number=number,
            customer=self.customer,
            seller=seller or self.seller,
            status=QuoteStatus.CONVERTED,
            sale_date=sold_on or self.today,
            freight_responsible=kwargs.pop("freight_responsible", "CUSTOMER"),
            **kwargs,
        )
        for name, qty, unit in items:
            quote.items.create(product_name=name, quantity=qty, unit_value=Decimal(unit))
        quote.refresh_from_db()
        return quote

    def _period_qs(self, **extra):
        params = {"date_from": self.today.isoformat(), "date_to": self.today.isoformat()}
        params.update(extra)
        return params


class ReportSalesTests(ReportTestBase):
    def test_total_is_sum_of_snapshots(self):
        self._sale("V-1", items=[("Mesa", 1, "1000.00")])
        self._sale("V-2", items=[("Cadeira", 2, "250.00")])

        resp = self.client.get(reverse("core:report_sales"), self._period_qs())

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["total"], Decimal("1500.00"))
        self.assertEqual(resp.context["count"], 2)
        self.assertEqual(resp.context["avg_value"], Decimal("750.00"))

    def test_freight_deduction_is_removed_from_internal_sales(self):
        quote = self._sale(
            "V-FRETE-LIQUIDO",
            items=[("Produtos", 1, "9715.80")],
            freight_responsible="CARRIER",
            freight_value=Decimal("1284.20"),
            freight_commission_deduction=Decimal("1284.20"),
        )

        resp = self.client.get(reverse("core:report_sales"), self._period_qs())

        self.assertEqual(quote.total_value_snapshot, Decimal("11000.00"))
        self.assertEqual(quote.net_sales_value, Decimal("9715.80"))
        self.assertEqual(resp.context["total"], Decimal("9715.80"))
        self.assertEqual(resp.context["avg_value"], Decimal("9715.80"))
        self.assertContains(resp, "Frete abatido")
        self.assertContains(resp, "9.715,80")

    def test_canceled_quote_is_not_a_sale(self):
        self._sale("V-1", items=[("Mesa", 1, "1000.00")])
        canceled = self._sale("V-2", items=[("Mesa", 1, "9999.00")])
        canceled.status = QuoteStatus.CANCELED
        canceled.save(update_fields=["status"])

        resp = self.client.get(reverse("core:report_sales"), self._period_qs())

        self.assertEqual(resp.context["count"], 1)
        self.assertEqual(resp.context["total"], Decimal("1000.00"))

    def test_sale_outside_period_is_excluded(self):
        self._sale("V-1", items=[("Mesa", 1, "1000.00")], sold_on=self.today - timedelta(days=40))

        resp = self.client.get(reverse("core:report_sales"), self._period_qs())

        self.assertEqual(resp.context["count"], 0)

    def test_inverted_dates_are_swapped_instead_of_returning_nothing(self):
        self._sale("V-1", items=[("Mesa", 1, "1000.00")], sold_on=self.today - timedelta(days=3))

        resp = self.client.get(reverse("core:report_sales"), {
            "date_from": self.today.isoformat(),
            "date_to": (self.today - timedelta(days=10)).isoformat(),
        })

        self.assertEqual(resp.context["count"], 1)


class CommissionReportTests(ReportTestBase):
    """O relatório precisa devolver EXATAMENTE o que o motor de margem apurou."""

    def setUp(self):
        super().setUp()
        self._tariff(PaymentMethodType.BOLETO, 1, "0.00")
        self._tariff(PaymentMethodType.BOLETO, 3, "4.00")
        self._tariff(PaymentMethodType.CREDIT_CARD, 4, "6.00")
        self._tariff(PaymentMethodType.CREDIT_CARD, 10, "12.00")
        self._tariff(PaymentMethodType.PIX, 1, "0.00")

    def _sold_with_commission(self, number, **kwargs):
        quote = self._sale(number, items=[("Mesa", 1, "1000.00")], **kwargs)
        persist_quote_commission(quote)
        return quote

    def test_boleto_a_vista_pays_fixed_3_percent(self):
        """Regressão: o relatório antigo agrupava boleto com crédito e pagava 3%."""
        quote = self._sold_with_commission(
            "V-BOL1", payment_type=PaymentMethodType.BOLETO, payment_installments=1,
        )
        self.assertEqual(quote.commission_pct, Decimal("3.00"))

    def test_credit_card_up_to_6x_pays_3_percent(self):
        quote = self._sold_with_commission(
            "V-CC4", payment_type=PaymentMethodType.CREDIT_CARD, payment_installments=4,
        )
        self.assertEqual(quote.commission_pct, Decimal("3.00"))

    def test_persisted_commission_matches_the_margin_engine(self):
        cases = [
            ("V-A", PaymentMethodType.BOLETO, 1, "0.0", "0.0"),
            ("V-B", PaymentMethodType.BOLETO, 3, "0.0", "0.0"),
            ("V-C", PaymentMethodType.CREDIT_CARD, 4, "0.0", "0.0"),
            ("V-D", PaymentMethodType.CREDIT_CARD, 10, "0.0", "0.0"),
            ("V-E", PaymentMethodType.PIX, 1, "8.0", "0.0"),
            ("V-F", PaymentMethodType.PIX, 1, "0.0", "10.0"),
        ]
        for number, ptype, inst, discount, markup in cases:
            with self.subTest(number=number):
                quote = self._sold_with_commission(
                    number,
                    payment_type=ptype,
                    payment_installments=inst,
                    discount_percent=Decimal(discount),
                    price_increase_percent=Decimal(markup),
                )
                engine = simulate_quote(quote)
                self.assertEqual(
                    quote.commission_pct,
                    Decimal(str(engine["seller_commission_percent"])).quantize(Decimal("0.01")),
                )
                self.assertEqual(
                    quote.commission_value,
                    Decimal(str(engine["seller_commission_value"])).quantize(Decimal("0.01")),
                )

    def test_commission_base_excludes_freight(self):
        """Frete repassado inflava a comissão: 3% incidiam sobre produtos + frete."""
        quote = self._sold_with_commission(
            "V-FRETE",
            payment_type=PaymentMethodType.CREDIT_CARD,
            payment_installments=4,
            freight_value=Decimal("5000.00"),
            freight_responsible="CARRIER",
        )
        # Base = total com juros − frete (regra da dona, 30/11): o frete em si
        # nunca entra, só os produtos e os juros que o cliente paga por dentro.
        base = quote.total_value_snapshot - Decimal("5000.00")
        self.assertEqual(
            quote.commission_value, (base * Decimal("0.03")).quantize(Decimal("0.01"))
        )
        self.assertLess(quote.commission_value, Decimal("0.03") * quote.total_value_snapshot)
        self.assertGreater(quote.total_value_snapshot, Decimal("5000.00"))

    def test_report_sums_persisted_values(self):
        self._sold_with_commission(
            "V-1", payment_type=PaymentMethodType.CREDIT_CARD, payment_installments=4,
        )
        self._sold_with_commission(
            "V-2", payment_type=PaymentMethodType.BOLETO, payment_installments=1,
        )

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())

        self.assertEqual(resp.status_code, 200)
        # V-1 (4x): 3% de (1000 com juros por dentro); V-2 (boleto): 3% de 1000
        expected = sum(q.commission_value for q in Quote.objects.filter(number__in=["V-1", "V-2"]))
        self.assertEqual(resp.context["total_commission"], expected)
        self.assertEqual(resp.context["total_commission"], Decimal("61.91"))
        self.assertEqual(resp.context["sales_count"], 2)
        self.assertEqual(resp.context["pending_count"], 0)

    def test_split_divides_commission_exactly(self):
        other = User.objects.create_user(username="parceiro", password="x", role="SELLER")
        quote = self._sold_with_commission(
            "V-SPLIT", payment_type=PaymentMethodType.CREDIT_CARD, payment_installments=4,
        )
        split = QuoteCommissionSplit.objects.create(quote=quote)
        split.users.set([self.seller, other])

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())
        rows = resp.context["commissions"]

        self.assertEqual(len(rows), 2)
        # Centavo ímpar não divide em dois: cada linha arredonda 15,955 para 15,96.
        self.assertAlmostEqual(
            sum(r["est_commission"] for r in rows), quote.commission_value,
            delta=Decimal("0.01"),
        )
        # Relatório conta venda líquida (sem frete nem juros embutidos).
        self.assertEqual(sum(r["total_sold"] for r in rows), quote.net_sales_value)
        # Cada participante conta uma participação, mas a venda é uma só.
        self.assertEqual(sum(r["count"] for r in rows), 2)
        self.assertEqual(resp.context["sales_count"], 1)

    def test_unpriced_sale_is_flagged_not_counted_as_zero(self):
        self._sale("V-SEM", items=[("Mesa", 1, "1000.00")])  # sem persist_quote_commission

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())

        self.assertEqual(resp.context["pending_count"], 1)
        self.assertEqual(resp.context["total_commission"], Decimal("0.00"))
        self.assertEqual(resp.context["commissions"], [])

    def test_backfilled_sales_are_flagged(self):
        quote = self._sale("V-OLD", items=[("Mesa", 1, "1000.00")],
                           payment_type=PaymentMethodType.PIX, payment_installments=1)
        persist_quote_commission(quote, source=CommissionSource.BACKFILL)

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())

        self.assertEqual(resp.context["estimated_count"], 1)


class SplitEditedAfterSaleTests(ReportTestBase):
    """A divisão só era gravável no modal de conversão, que some depois da venda.

    Editá-la depois é o que os vendedores pediam ("não dá para dividir
    comissão"); o relatório tem que acompanhar sem recalcular nada.
    """

    def setUp(self):
        super().setUp()
        self._tariff(PaymentMethodType.PIX, 1, "0.00")
        self.other = User.objects.create_user(username="parceiro", password="x", role="SELLER")

    def _sold(self, number="V-SPLIT"):
        quote = self._sale(
            number, items=[("Mesa", 1, "1000.00")],
            payment_type=PaymentMethodType.PIX, payment_installments=1,
        )
        persist_quote_commission(quote)
        quote.refresh_from_db()
        return quote

    def _post_split(self, quote, ids):
        return self.client.post(
            reverse("sales:quote_commission_split", args=[quote.id]),
            {"commission_seller_ids": ids},
        )

    def test_split_edited_after_conversion_changes_the_report(self):
        quote = self._sold()
        self._post_split(quote, [self.other.pk])

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())
        rows = resp.context["commissions"]

        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["est_commission"], quote.commission_value / 2)
        self.assertEqual(resp.context["sales_count"], 1)

    def test_clearing_split_returns_full_commission_to_owner(self):
        quote = self._sold()
        self._post_split(quote, [self.other.pk])
        self._post_split(quote, [])

        # Linha apagada, não esvaziada: é o único estado canônico de "sem divisão".
        self.assertFalse(QuoteCommissionSplit.objects.filter(quote=quote).exists())

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())
        rows = resp.context["commissions"]

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["est_commission"], quote.commission_value)

    def test_split_always_keeps_the_owner(self):
        """Tirar o dono deixaria o faturamento com ele e a comissão com o outro."""
        quote = self._sold()
        self._post_split(quote, [self.other.pk, self.seller.pk])

        split = QuoteCommissionSplit.objects.get(quote=quote)
        self.assertIn(self.seller, split.get_sellers())

    def test_commission_value_is_not_recalculated(self):
        quote = self._sold()
        frozen = quote.commission_value
        self._post_split(quote, [self.other.pk])

        quote.refresh_from_db()
        self.assertEqual(quote.commission_value, frozen)

    def test_finance_share_still_evaporates_after_edit(self):
        finance = User.objects.create_user(username="financeiro", password="x", role="FINANCE")
        quote = self._sold()
        # O endpoint só aceita SELLER; o financeiro entra pela porta do admin.
        split = QuoteCommissionSplit.objects.create(quote=quote)
        split.users.set([self.seller, finance])

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())
        rows = resp.context["commissions"]

        self.assertEqual([r["seller"] for r in rows], ["vendedor"])
        self.assertEqual(rows[0]["est_commission"], quote.commission_value / 2)


class PeriodFilterTests(ReportTestBase):
    """Nos primeiros dias do ciclo o relatório é magro por definição."""

    def test_prev_cycle_link_is_present_even_when_the_report_has_rows(self):
        # Dia 27: o ciclo abriu dia 26, o mês fechado saiu da tela.
        day27 = date(2026, 8, 27)
        self._sale("V-1", items=[("Mesa", 1, "1000.00")], sold_on=day27)

        with patch("core.views.timezone.localdate", return_value=day27):
            resp = self.client.get(reverse("core:report_sales"))

        self.assertEqual(resp.context["count"], 1)          # tabela NÃO está vazia
        self.assertEqual(resp.context["cycle_day_index"], 2)
        self.assertEqual(resp.context["prev_cycle_label"], "Ago/26")
        self.assertIn("ciclo=2026-07-26", resp.context["prev_cycle_qs"])

    def test_prev_cycle_qs_preserves_the_seller_filter(self):
        resp = self.client.get(reverse("core:report_sales"), {"seller": self.seller.pk})

        self.assertIn(f"seller={self.seller.pk}", resp.context["prev_cycle_qs"])
        self.assertNotIn("date_from", resp.context["prev_cycle_qs"])

    def test_day_index_is_absent_for_a_closed_cycle(self):
        resp = self.client.get(reverse("core:report_sales"), {"ciclo": "2020-01-26"})

        self.assertIsNone(resp.context["cycle_day_index"])


class FinanceExclusionTests(ReportTestBase):
    """Financeiro não recebe comissão, então não pode aparecer no relatório."""

    def setUp(self):
        super().setUp()
        self._tariff(PaymentMethodType.PIX, 1, "0.00")
        self.finance = User.objects.create_user(
            username="financeiro", password="x", role="FINANCE",
        )

    def _sold(self, number, seller):
        quote = self._sale(
            number, items=[("Mesa", 1, "1000.00")], seller=seller,
            payment_type=PaymentMethodType.PIX, payment_installments=1,
        )
        persist_quote_commission(quote)
        return quote

    def test_finance_seller_never_appears_as_a_row(self):
        self._sold("V-FIN", self.finance)
        self._sold("V-VEND", self.seller)

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())
        sellers = [r["seller"] for r in resp.context["commissions"]]

        self.assertNotIn("financeiro", sellers)
        self.assertEqual(len(sellers), 1)
        self.assertEqual(resp.context["finance_count"], 1)

    def test_finance_commission_stays_out_of_the_total(self):
        """Se somasse no topo mas não nas linhas, a tela não fecharia."""
        self._sold("V-FIN", self.finance)
        vend = self._sold("V-VEND", self.seller)

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())
        rows = resp.context["commissions"]

        self.assertEqual(resp.context["total_commission"], vend.commission_value)
        self.assertEqual(sum(r["est_commission"] for r in rows), vend.commission_value)
        self.assertEqual(resp.context["sales_count"], 2)

    def test_finance_share_evaporates_instead_of_going_to_the_seller(self):
        """A comissão do financeiro não vai para ninguém — nem para o colega."""
        quote = self._sold("V-SPLIT", self.seller)
        split = QuoteCommissionSplit.objects.create(quote=quote)
        split.users.set([self.seller, self.finance])

        resp = self.client.get(reverse("core:report_commissions"), self._period_qs())
        rows = resp.context["commissions"]

        self.assertEqual([r["seller"] for r in rows], ["vendedor"])
        # Divisão entre 2: o vendedor leva a metade dele, a outra metade some.
        self.assertEqual(rows[0]["est_commission"], quote.commission_value / 2)
        self.assertEqual(resp.context["total_commission"], quote.commission_value / 2)


class DiscountReportTests(ReportTestBase):
    def test_canceled_quote_does_not_pollute_average(self):
        self._sale("V-1", items=[("Mesa", 1, "1000.00")], discount_percent=Decimal("10.0"))
        canceled = self._sale("V-2", items=[("Mesa", 1, "1000.00")],
                              discount_percent=Decimal("30.0"))
        canceled.status = QuoteStatus.CANCELED
        canceled.save(update_fields=["status"])

        resp = self.client.get(reverse("core:report_discounts"), self._period_qs())

        self.assertEqual(resp.context["total_count"], 1)
        self.assertEqual(resp.context["avg_discount"], Decimal("10.0"))

    def test_draft_excluded_by_default_and_included_in_broad_mode(self):
        draft = Quote.objects.create(
            number="ORC-DRAFT", customer=self.customer, seller=self.seller,
            status=QuoteStatus.DRAFT, quote_date=self.today,
            discount_percent=Decimal("25.0"), freight_responsible="CUSTOMER",
        )
        # O desconto real deriva dos totais: sem item não há valor de tabela.
        draft.items.create(product_name="Mesa", quantity=1, unit_value=Decimal("1000.00"))

        default = self.client.get(reverse("core:report_discounts"), self._period_qs())
        self.assertEqual(default.context["total_count"], 0)

        broad = self.client.get(reverse("core:report_discounts"), self._period_qs(sold_only="0"))
        self.assertEqual(broad.context["total_count"], 1)
        self.assertEqual(broad.context["date_basis"], "data do orçamento")

    def test_final_price_below_items_is_listed_even_with_bar_at_zero(self):
        """Preço final menor que os itens é desconto dado, mesmo sem a barrinha."""
        self._sale(
            "V-1", items=[("Mesa", 1, "1000.00")],
            total_override=Decimal("900.00"), discount_percent=Decimal("0.0"),
        )

        resp = self.client.get(reverse("core:report_discounts"), self._period_qs())

        self.assertEqual(resp.context["total_count"], 1)
        self.assertEqual(resp.context["avg_discount"], Decimal("10.0"))
        row = resp.context["quotes"][0]
        self.assertEqual(row.real_discount_snapshot, Decimal("100.00"))
        self.assertEqual(row.real_discount_pct_snapshot, Decimal("10.0"))

    def test_final_price_above_items_is_not_a_discount_despite_the_bar(self):
        """Barrinha esquecida em 5% não vira desconto quando o preço final sobe."""
        self._sale(
            "V-1", items=[("Mesa", 1, "1000.00")],
            total_override=Decimal("1100.00"), discount_percent=Decimal("5.0"),
        )

        resp = self.client.get(reverse("core:report_discounts"), self._period_qs())

        self.assertEqual(resp.context["total_count"], 0)

    def test_csv_export_writes_the_real_discount_never_a_negative(self):
        self._sale(
            "V-1", items=[("Mesa", 1, "1000.00")],
            total_override=Decimal("900.00"), discount_percent=Decimal("0.0"),
        )
        self._sale(
            "V-2", items=[("Mesa", 1, "1000.00")],
            total_override=Decimal("1100.00"), discount_percent=Decimal("5.0"),
        )

        resp = self.client.get(reverse("core:report_csv_export"), self._period_qs())

        linhas = resp.content.decode("utf-8-sig").splitlines()
        self.assertIn("Desconto %", linhas[0])
        por_numero = {l.split(";")[0]: l.split(";") for l in linhas[1:]}
        self.assertEqual(por_numero["V-1"][4], "10.0")
        self.assertEqual(por_numero["V-2"][4], "0.0")


class ProductReportTests(ReportTestBase):
    def test_net_revenue_reconciles_with_sale_total(self):
        quote = self._sale(
            "V-1",
            items=[("Mesa", 1, "1000.00"), ("Cadeira", 4, "250.00")],
            discount_percent=Decimal("10.0"),
        )

        rows = _product_revenue(self.today, self.today)
        total = sum(r["total_value"] for r in rows)

        # Desconto de 10% sobre 2.000 => 1.800, e a soma dos itens tem que fechar.
        self.assertEqual(quote.total_value_snapshot, Decimal("1800.00"))
        self.assertEqual(total, Decimal("1800.00"))

    def test_freight_is_not_counted_as_product_revenue(self):
        quote = self._sale(
            "V-1",
            items=[("Mesa", 1, "1000.00")],
            freight_value=Decimal("400.00"),
            freight_responsible="CARRIER",
        )

        rows = _product_revenue(self.today, self.today)

        self.assertEqual(quote.total_value_snapshot, Decimal("1400.00"))
        self.assertEqual(sum(r["total_value"] for r in rows), Decimal("1000.00"))

    def test_total_override_flows_into_product_revenue(self):
        quote = self._sale("V-1", items=[("Mesa", 1, "1000.00")])
        quote.total_override = Decimal("900.00")
        quote.save()
        quote.refresh_from_db()

        rows = _product_revenue(self.today, self.today)

        self.assertEqual(quote.total_value_snapshot, Decimal("900.00"))
        self.assertEqual(rows[0]["total_value"], Decimal("900.00"))

    def test_product_names_group_case_and_space_insensitively(self):
        self._sale("V-1", items=[("Mesa", 1, "1000.00")])
        self._sale("V-2", items=[("MESA ", 1, "500.00")])
        self._sale("V-3", items=[("mesa", 1, "500.00")])

        rows = _product_revenue(self.today, self.today)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["qty"], 3)
        self.assertEqual(rows[0]["total_value"], Decimal("2000.00"))


class CsvExportTests(ReportTestBase):
    def test_export_honors_seller_filter(self):
        other = User.objects.create_user(username="outro", password="x", role="SELLER")
        self._sale("V-MINE", items=[("Mesa", 1, "1000.00")])
        self._sale("V-THEIRS", items=[("Mesa", 1, "2000.00")], seller=other)

        resp = self.client.get(
            reverse("core:report_csv_export"), self._period_qs(seller=str(self.seller.pk)),
        )
        body = resp.content.decode("utf-8-sig")

        self.assertEqual(resp["Content-Type"], "text/csv")
        self.assertIn("V-MINE", body)
        self.assertNotIn("V-THEIRS", body)

    def test_export_honors_period(self):
        self._sale("V-OLD", items=[("Mesa", 1, "1000.00")],
                   sold_on=self.today - timedelta(days=60))
        self._sale("V-NOW", items=[("Mesa", 1, "1000.00")])

        resp = self.client.get(reverse("core:report_csv_export"), self._period_qs())
        body = resp.content.decode("utf-8-sig")

        self.assertIn("V-NOW", body)
        self.assertNotIn("V-OLD", body)

    def test_export_keeps_header_and_semicolon_delimiter(self):
        self._sale("V-1", items=[("Mesa", 1, "1000.00")])

        resp = self.client.get(reverse("core:report_csv_export"), self._period_qs())
        body = resp.content.decode("utf-8-sig")

        self.assertTrue(body.startswith("Número;Data;Cliente;Vendedor;Desconto %;Total R$"))

    def test_export_uses_net_sale_after_freight(self):
        self._sale(
            "V-FRETE-CSV", items=[("Mesa", 1, "11000.00")],
            freight_commission_deduction=Decimal("1284.20"),
        )

        resp = self.client.get(reverse("core:report_csv_export"), self._period_qs())
        row = resp.content.decode("utf-8-sig").splitlines()[1].split(";")

        self.assertEqual(row[0], "V-FRETE-CSV")
        self.assertEqual(row[5], "9715.80")


class NewCommissionAndReportTests(ReportTestBase):
    def setUp(self):
        super().setUp()
        self._tariff(PaymentMethodType.CREDIT_CARD, 12, "13.30")

    def test_fixed_commission_is_reduced_by_freight_deduction(self):
        quote = self._sale(
            "V-FIXED", items=[("Mesa", 1, "10000.00")],
            payment_type=PaymentMethodType.CREDIT_CARD,
            payment_installments=12,
            discount_percent=Decimal("10.0"),
            freight_commission_deduction=Decimal("50.00"),
        )
        persist_quote_commission(quote)
        quote.refresh_from_db()

        self.assertEqual(quote.commission_pct, Decimal("3.00"))
        # 12x: o cliente paga juros por dentro, a base é total − frete (30/11).
        self.assertEqual(quote.commission_gross_value, Decimal("311.42"))
        self.assertEqual(quote.commission_value, Decimal("261.42"))

    def test_freight_report_lists_only_commission_deductions(self):
        quote = self._sale(
            "V-FREIGHT", items=[("Mesa", 1, "1000.00")],
            freight_commission_deduction=Decimal("75.00"),
        )
        response = self.client.get(reverse("core:report_freights"), self._period_qs())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["quotes"]), [quote])
        self.assertEqual(response.context["total_freight_deduction"], Decimal("75.00"))

    def test_commission_report_uses_net_sale_after_freight(self):
        quote = self._sale(
            "V-COMMISSAO-LIQUIDA", items=[("Mesa", 1, "11000.00")],
            freight_commission_deduction=Decimal("1284.20"),
        )
        persist_quote_commission(quote)

        response = self.client.get(reverse("core:report_commissions"), self._period_qs())

        self.assertEqual(response.context["total_sold_period"], Decimal("9715.80"))
        self.assertEqual(response.context["commissions"][0]["total_sold"], Decimal("9715.80"))

    def test_card_report_emits_one_row_for_each_card_leg(self):
        quote = self._sale(
            "V-CARD-SPLIT", items=[("Mesa", 1, "1000.00")],
            payment_type=PaymentMethodType.CREDIT_CARD,
            payment_installments=6,
            payment_fee_percent=Decimal("3.00"),
            payment_type_2=PaymentMethodType.CREDIT_CARD,
            payment_installments_2=12,
            payment_fee_percent_2=Decimal("13.30"),
            payment_split_amount=Decimal("300.00"),
        )
        response = self.client.get(reverse("core:report_card_sales"), self._period_qs())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["count"], 2)
        self.assertEqual(response.context["total_card"], quote.total_value_snapshot)

    def test_ifood_award_uses_highest_monthly_tier(self):
        self._sale("V-IFOOD", items=[("Mesa", 1, "150000.00")])
        response = self.client.get(reverse("core:goals_list"))

        award = response.context["ifood_awards"][0]
        self.assertEqual(award["prize"], Decimal("1000"))

    def test_goal_creation_accepts_brazilian_currency(self):
        response = self.client.post(
            reverse("core:goal_create"),
            {
                "goal_type": "COLLECTIVE",
                "period": "MONTHLY",
                "target_value": "100.000,50",
                "target_quantity": "0",
                "period_start": self.today.isoformat(),
                "period_end": self.today.isoformat(),
            },
        )

        self.assertRedirects(response, reverse("core:goals_list"))
        self.assertEqual(SalesGoal.objects.get().target_value, Decimal("100000.50"))


class ReportAccessTests(ReportTestBase):
    def test_seller_cannot_open_reports(self):
        self.client.logout()
        self.client.login(username="vendedor", password="x")
        for name in (
            "core:reports_hub", "core:report_sales", "core:report_commissions",
            "core:report_discounts", "core:report_products", "core:report_freights",
            "core:report_card_sales", "core:report_csv_export",
        ):
            with self.subTest(view=name):
                resp = self.client.get(reverse(name))
                self.assertEqual(resp.status_code, 302)


class ReportPeriodTests(ReportTestBase):
    """Janela padrão dos relatórios.

    O mês de vendas da loja começa no dia 26 e fecha na meia-noite do dia 25.
    Dois defeitos se somavam: o período fechava em `hoje` em vez do fim do
    ciclo, e a âncora estava um dia adiantada (25→24). No dia 25 — o dia em
    que o financeiro fecha o mês — o relatório abria uma janela de um dia só
    do ciclo errado, apagando da tela o mês inteiro que estava fechando.
    """

    CLOSING_DAY = date(2026, 8, 25)   # último dia do ciclo Ago/26
    OPENING_DAY = date(2026, 8, 26)   # primeiro dia do ciclo Set/26

    AGO_26 = (date(2026, 7, 26), date(2026, 8, 25))
    SET_26 = (date(2026, 8, 26), date(2026, 9, 25))

    def _period(self, today, **params):
        request = RequestFactory().get("/relatorios/vendas/", params)
        request._messages = CookieStorage(request)
        with patch("core.views.timezone.localdate", return_value=today):
            return _report_period(request)

    def test_closing_day_still_belongs_to_the_cycle_it_closes(self):
        """Dia 25 é o último dia do mês corrente, não o primeiro do seguinte."""
        self.assertEqual(self._period(self.CLOSING_DAY), self.AGO_26)

    def test_new_cycle_starts_on_the_26th(self):
        self.assertEqual(self._period(self.OPENING_DAY), self.SET_26)

    def test_default_period_runs_to_the_end_of_the_cycle(self):
        """Fim do período é o dia 25, não `hoje`."""
        self.assertEqual(self._period(date(2026, 8, 1)), self.AGO_26)

    def test_cycle_param_selects_the_closed_cycle(self):
        self.assertEqual(self._period(self.OPENING_DAY, ciclo="2026-07-26"), self.AGO_26)

    def test_cycle_param_accepts_any_day_inside_the_cycle(self):
        self.assertEqual(self._period(self.OPENING_DAY, ciclo="2026-08-10"), self.AGO_26)

    def test_cycle_param_wins_over_loose_dates(self):
        period = self._period(
            self.OPENING_DAY, ciclo="2026-07-26", date_from="2026-01-01", date_to="2026-01-31",
        )
        self.assertEqual(period, self.AGO_26)

    def test_empty_cycle_param_falls_back_to_loose_dates(self):
        period = self._period(
            self.OPENING_DAY, ciclo="", date_from="2026-01-01", date_to="2026-01-31",
        )
        self.assertEqual(period, (date(2026, 1, 1), date(2026, 1, 31)))

    def test_inverted_dates_are_swapped(self):
        period = self._period(self.OPENING_DAY, date_from="2026-01-31", date_to="2026-01-01")
        self.assertEqual(period, (date(2026, 1, 1), date(2026, 1, 31)))

    def test_sale_on_the_closing_day_counts_in_the_cycle_it_closes(self):
        self._sale("V-25", items=[("Mesa", 1, "1000.00")], sold_on=self.CLOSING_DAY)

        with patch("core.views.timezone.localdate", return_value=self.CLOSING_DAY):
            resp = self.client.get(reverse("core:report_sales"))

        self.assertEqual(resp.context["cycle_label"], "Ago/26")
        self.assertEqual(resp.context["count"], 1)
        self.assertEqual(resp.context["total"], Decimal("1000.00"))

    def test_closed_cycle_stays_reachable_after_the_turn(self):
        """No dia 26 o mês que fechou está a um clique, pelo seletor de ciclo."""
        self._sale("V-CICLO", items=[("Mesa", 1, "1000.00")], sold_on=date(2026, 8, 20))

        with patch("core.views.timezone.localdate", return_value=self.OPENING_DAY):
            current = self.client.get(reverse("core:report_sales"))
            closed = self.client.get(reverse("core:report_sales"), {"ciclo": "2026-07-26"})

        self.assertEqual(current.context["count"], 0)
        self.assertEqual(current.context["prev_cycle_value"], "2026-07-26")
        self.assertEqual(current.context["prev_cycle_label"], "Ago/26")
        self.assertEqual(closed.context["count"], 1)
        self.assertEqual(closed.context["cycle_label"], "Ago/26")

    def test_cycle_choices_are_labelled_by_closing_month_in_pt_br(self):
        cycles = _cycle_choices(self.OPENING_DAY, n=2)

        self.assertEqual([c["label"] for c in cycles], ["Set/26", "Ago/26"])
        self.assertEqual((cycles[0]["start"], cycles[0]["end"]), self.SET_26)
        self.assertEqual((cycles[1]["start"], cycles[1]["end"]), self.AGO_26)

    def test_february_cycle_ends_on_the_25th(self):
        """Fevereiro é curto, mas a âncora é o dia, não a contagem de dias."""
        self.assertEqual(
            self._period(date(2026, 2, 10)),
            (date(2026, 1, 26), date(2026, 2, 25)),
        )
