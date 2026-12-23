# Generated for Empty-Bill reuse lifecycle & Professional Purchase module

import uuid
from decimal import Decimal
import django.db.models.deletion
from django.db import migrations, models


def populate_purchase_uuids(apps, schema_editor):
    Purchase = apps.get_model("billing", "Purchase")
    for p in Purchase.objects.all():
        if not p.purchase_uuid:
            p.purchase_uuid = uuid.uuid4()
            p.save(update_fields=["purchase_uuid"])


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0025_companysettings_locked_client_username"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="is_empty",
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text="True when bill was emptied/voided while retaining invoice number for future reuse",
            ),
        ),
        migrations.AddField(
            model_name="purchase",
            name="purchase_uuid",
            field=models.UUIDField(default=uuid.uuid4, null=True),
        ),
        migrations.RunPython(populate_purchase_uuids, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="purchase",
            name="purchase_uuid",
            field=models.UUIDField(db_index=True, default=uuid.uuid4, unique=True),
        ),
        migrations.AlterField(
            model_name="purchase",
            name="purchase_number",
            field=models.CharField(db_index=True, max_length=50, unique=True),
        ),
        migrations.AddField(
            model_name="purchase",
            name="subtotal",
            field=models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12),
        ),
        migrations.AddField(
            model_name="purchase",
            name="tax_amount",
            field=models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12),
        ),
        migrations.AddField(
            model_name="purchase",
            name="discount_amount",
            field=models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12),
        ),
        migrations.AddField(
            model_name="purchase",
            name="paid_amount",
            field=models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12),
        ),
        migrations.AddField(
            model_name="purchase",
            name="balance_amount",
            field=models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12),
        ),
        migrations.AddField(
            model_name="purchase",
            name="payment_method",
            field=models.CharField(
                choices=[
                    ("Cash", "Cash"),
                    ("Online", "Online Payment (UPI/Card)"),
                    ("Bank Transfer", "Bank Transfer"),
                    ("Credit", "Credit / Due"),
                ],
                default="Cash",
                max_length=30,
            ),
        ),
        migrations.AlterField(
            model_name="purchase",
            name="payment_status",
            field=models.CharField(
                choices=[
                    ("Paid", "Paid"),
                    ("Partial", "Partial"),
                    ("Pending", "Pending / Due"),
                ],
                default="Paid",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="purchase",
            name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),
        migrations.CreateModel(
            name="PurchaseItem",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("item_name", models.CharField(max_length=200)),
                ("item_sku", models.CharField(blank=True, default="", max_length=50)),
                ("unit", models.CharField(default="KG", max_length=20)),
                (
                    "unit_price",
                    models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12),
                ),
                (
                    "quantity",
                    models.DecimalField(decimal_places=2, default=Decimal("1.00"), max_digits=10),
                ),
                (
                    "tax_percent",
                    models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=5),
                ),
                (
                    "tax_amount",
                    models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12),
                ),
                (
                    "total_price",
                    models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12),
                ),
                (
                    "product",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="purchase_items",
                        to="billing.product",
                    ),
                ),
                (
                    "purchase",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="items",
                        to="billing.purchase",
                    ),
                ),
            ],
        ),
    ]
