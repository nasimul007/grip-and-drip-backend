"""Copy the product catalogue from one database to another without touching
customer data (orders, accounts, carts, reviews, messages, subscribers).

    manage.py sync_catalog export catalog.json          on your computer
    manage.py sync_catalog import catalog.json          on the server
    manage.py sync_catalog import catalog.json --dry-run

Import rules:
- Rows from the file are added or updated, matched by id.
- Images, variants, FAQs, attribute values and slug history that no longer
  exist in the file are deleted, so the server matches your computer.
- Categories, brands, attributes, products and shipping rates are never
  deleted (that would also delete reviews or empty categories); extras are
  only reported, so you can deactivate them in the admin.
- Stock of products and variants that already exist on the server is kept,
  because orders change it there. Use --with-stock to overwrite it too.
"""
import json

from django.core import serializers
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.db import connection, transaction

from apps.categories.models import Category, CategoryFAQ
from apps.orders.models import ShippingRate
from apps.products.models import (
    Attribute,
    AttributeValue,
    Brand,
    Product,
    ProductImage,
    ProductSlugHistory,
    ProductVariant,
)

# Parents before children.
MODELS = [
    Category,
    CategoryFAQ,
    Brand,
    Attribute,
    AttributeValue,
    Product,
    ProductImage,
    ProductVariant,
    ProductSlugHistory,
    ShippingRate,
]
MIRRORED = {CategoryFAQ, AttributeValue, ProductImage, ProductVariant, ProductSlugHistory}
STOCKED = {Product, ProductVariant}


class Command(BaseCommand):
    help = "Export or import the product catalogue without touching customer data."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["export", "import"])
        parser.add_argument("path")
        parser.add_argument("--dry-run", action="store_true", help="Report the changes, then roll back.")
        parser.add_argument("--with-stock", action="store_true", help="Also overwrite existing stock levels.")

    def handle(self, action, path, **options):
        if action == "export":
            self.export(path)
        else:
            self.import_(path, options["dry_run"], options["with_stock"])

    def export(self, path):
        rows = []
        for model in MODELS:
            qs = model.objects.order_by("tree_id", "lft") if model is Category else model.objects.order_by("pk")
            rows.extend(json.loads(serializers.serialize("json", qs)))
            self.stdout.write(f"{model._meta.label}: {qs.count()}")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False)
        self.stdout.write(self.style.SUCCESS(f"Wrote {len(rows)} rows to {path}"))

    def import_(self, path, dry_run, with_stock):
        try:
            with open(path, encoding="utf-8") as fh:
                objects = list(serializers.deserialize("json", fh.read(), handle_forward_references=True))
        except (OSError, serializers.base.DeserializationError) as exc:
            raise CommandError(f"Cannot read {path}: {exc}")

        by_model = {model: [] for model in MODELS}
        for obj in objects:
            if type(obj.object) not in by_model:
                raise CommandError(f"{path} contains {obj.object._meta.label}, which is not catalogue data.")
            by_model[type(obj.object)].append(obj)

        with transaction.atomic():
            for model in reversed(MODELS):
                if model in MIRRORED:
                    stale = model.objects.exclude(pk__in=[o.object.pk for o in by_model[model]])
                    count = stale.count()
                    if count:
                        stale.delete()
                        self.stdout.write(f"{model._meta.label}: deleted {count} no longer in the file")

            for model in MODELS:
                incoming = by_model[model]
                pks = [o.object.pk for o in incoming]
                existing = set(model.objects.filter(pk__in=pks).values_list("pk", flat=True))
                if model in STOCKED and not with_stock:
                    stock = dict(model.objects.filter(pk__in=pks).values_list("pk", "stock"))
                    for o in incoming:
                        if o.object.pk in stock:
                            o.object.stock = stock[o.object.pk]
                for o in incoming:
                    o.save()
                added = len(pks) - len(existing)
                self.stdout.write(f"{model._meta.label}: {added} added, {len(existing)} updated")

            # The file carries a complete, consistent tree; only categories that
            # exist solely on this server can leave it inconsistent.
            if Category.objects.exclude(pk__in=[o.object.pk for o in by_model[Category]]).exists():
                Category.objects.rebuild()
            with connection.cursor() as cursor:
                for sql in connection.ops.sequence_reset_sql(no_style(), MODELS):
                    cursor.execute(sql)

            self.report_extras(by_model)
            self.report_missing_files()

            if dry_run:
                transaction.set_rollback(True)
                self.stdout.write(self.style.WARNING("Dry run: nothing was changed."))
            else:
                self.stdout.write(self.style.SUCCESS("Catalogue imported."))

    def report_extras(self, by_model):
        for model in (Category, Brand, Attribute, Product, ShippingRate):
            extras = model.objects.exclude(pk__in=[o.object.pk for o in by_model[model]])
            count = extras.count()
            if count:
                names = ", ".join(str(e) for e in extras[:5])
                self.stdout.write(self.style.WARNING(
                    f"{model._meta.label}: {count} only on this server, kept (deactivate in the admin if unwanted): {names}"
                ))

    def report_missing_files(self):
        names = list(ProductImage.objects.values_list("image", flat=True))
        names += list(ProductVariant.objects.exclude(image="").exclude(image=None).values_list("image", flat=True))
        missing = [n for n in names if n and not default_storage.exists(n)]
        if missing:
            self.stdout.write(self.style.WARNING(
                f"{len(missing)} image files are missing from media/ (copy the media folder), e.g. {missing[0]}"
            ))
