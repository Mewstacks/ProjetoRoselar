from django.db import migrations


def freeze_sold_without_interest(apps, schema_editor):
    """Vendas fechadas de crédito 1x-6x mantêm o total que o cliente pagou.

    Até 30/11 só o crédito 7x+ levava juros por dentro; de 1x a 6x a loja
    absorvia. A regra agora vale desde a 1ª parcela, mas uma venda já fechada
    sob a regra antiga não pode mudar de total no passado. Vendas com alguma
    perna 7x+ já tinham juros embutidos e ficam como estão.
    """
    Quote = apps.get_model("sales", "Quote")
    sold = Quote.objects.filter(
        status__in=["CONVERTED", "POS_VENDA"], interest_embedded=True,
    )
    ids = []
    for q in sold.only(
        "id", "payment_type", "payment_installments",
        "payment_type_2", "payment_installments_2",
    ):
        legs = [
            (q.payment_type, q.payment_installments or 1),
            (q.payment_type_2, q.payment_installments_2 or 1),
        ]
        credit = [n for kind, n in legs if kind == "CREDIT_CARD"]
        if credit and max(credit) < 7:
            ids.append(q.id)
    if ids:
        Quote.objects.filter(id__in=ids).update(interest_embedded=False)


class Migration(migrations.Migration):

    dependencies = [
        ("sales", "0040_quote_interest_embedded"),
    ]

    operations = [
        migrations.RunPython(freeze_sold_without_interest, migrations.RunPython.noop),
    ]
