from decimal import Decimal
from config import MOY_SKLAD_PRICE_TYPE_ID, MOY_SKLAD_CURRENCY_ID
from uuid import UUID

import pytest

from src.database.models import Product, Variant
from src.integrations.moysklad.client.catalog import CatalogMixin
from src.integrations.moysklad.rows import build_product_rows, build_variant_rows
from src.integrations.moysklad.schemas import (
    MoySkladCatalogSyncStats,
    MoySkladProductRow,
    MoySkladVariantRow,
)
from src.integrations.moysklad.sync import upsert_catalog_rows


OLD_PRODUCT_ID = UUID("b019df8a-5a25-11f0-9098-fa163e347889")
NEW_PRODUCT_ID = UUID("3d5c6d1c-9b81-11f0-9184-fa163eccf8af")
VARIANT_5_ID = UUID("11111111-1111-1111-1111-111111111111")
VARIANT_10_ID = UUID("22222222-2222-2222-2222-222222222222")


class _FakeScalarResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return self

    def all(self):
        return self._items


class _FakeSession:
    def __init__(self, *, products, variants):
        self._results = [products, variants]
        self.added = []
        self.flushes = 0

    async def execute(self, *_args, **_kwargs):
        return _FakeScalarResult(self._results.pop(0))

    def add(self, item):
        self.added.append(item)

    async def flush(self):
        self.flushes += 1


def test_moysklad_variant_rows_use_product_meta_id_and_stock_assortment_id():
    stats = MoySkladCatalogSyncStats()
    products = [
        {
            "id": str(NEW_PRODUCT_ID),
            "externalCode": str(OLD_PRODUCT_ID),
            "article": "P-001",
            "name": "Product",
        }
    ]
    variants = [
        {
            "id": str(VARIANT_5_ID),
            "externalCode": str(OLD_PRODUCT_ID),
            "code": "V-001",
            "name": "5 mg",
            "product": {"id": str(NEW_PRODUCT_ID), "externalCode": str(OLD_PRODUCT_ID)},
            "salePrices": [{"value": 15050, "priceType": {"id": MOY_SKLAD_PRICE_TYPE_ID}, "currency": {"id": MOY_SKLAD_CURRENCY_ID}}],
        }
    ]
    stocks = [{"assortmentId": str(VARIANT_5_ID), "quantity": 8, "stock": 8, "reserve": 0}]

    product_rows, products_by_external_code, products_by_id = build_product_rows(products, stats)
    variant_rows = build_variant_rows(
        variants,
        stocks,
        products_by_external_code,
        products_by_id,
        stats,
        reserve=3,
    )

    assert product_rows[0].system_id == NEW_PRODUCT_ID
    assert variant_rows[0].system_id == VARIANT_5_ID
    assert variant_rows[0].product_system_id == NEW_PRODUCT_ID
    assert variant_rows[0].price == Decimal("150.5")
    assert variant_rows[0].stock == 5


def test_moysklad_variant_rows_strip_parent_product_name():
    stats = MoySkladCatalogSyncStats()
    products = [
        {
            "id": str(NEW_PRODUCT_ID),
            "externalCode": str(OLD_PRODUCT_ID),
            "article": "P-001",
            "name": "Product",
        }
    ]
    variants = [
        {
            "id": str(VARIANT_5_ID),
            "externalCode": str(OLD_PRODUCT_ID),
            "code": "V-001",
            "name": "Product (5 mg)",
            "product": {"id": str(NEW_PRODUCT_ID), "externalCode": str(OLD_PRODUCT_ID)},
        },
        {
            "id": str(VARIANT_10_ID),
            "externalCode": str(OLD_PRODUCT_ID),
            "code": "V-002",
            "name": "Standalone 10 mg",
            "product": {"id": str(NEW_PRODUCT_ID), "externalCode": str(OLD_PRODUCT_ID)},
        },
    ]

    _, products_by_external_code, products_by_id = build_product_rows(products, stats)
    variant_rows = build_variant_rows(
        variants,
        [],
        products_by_external_code,
        products_by_id,
        stats,
    )

    assert [row.name for row in variant_rows] == ["5 mg", "Standalone 10 mg"]


def test_moysklad_product_rows_skip_package_product():
    stats = MoySkladCatalogSyncStats()
    product_rows, products_by_external_code, products_by_id = build_product_rows(
        [
            {
                "id": str(NEW_PRODUCT_ID),
                "externalCode": str(OLD_PRODUCT_ID),
                "code": "PKG",
                "name": "ПАКЕТ фирменный, малый",
            }
        ],
        stats,
    )

    assert product_rows == []
    assert products_by_external_code == {}
    assert products_by_id == {}
    assert stats.skipped_products_excluded_name == 1


def test_moysklad_product_rows_include_cosmetic_raw_material_product():
    stats = MoySkladCatalogSyncStats()
    product_rows, products_by_external_code, products_by_id = build_product_rows(
        [
            {
                "id": str(NEW_PRODUCT_ID),
                "externalCode": str(OLD_PRODUCT_ID),
                "article": "00-00000123",
                "name": "Capixyl 50% (Косметическое сырье)",
                "pathName": "Косметические пептиды (кожа, волосы, загар)",
            }
        ],
        stats,
    )

    assert [row.name for row in product_rows] == ["Capixyl 50% (Косметическое сырье)"]
    assert products_by_external_code[str(OLD_PRODUCT_ID)]["id"] == str(NEW_PRODUCT_ID)
    assert products_by_id[NEW_PRODUCT_ID]["id"] == str(NEW_PRODUCT_ID)
    assert stats.skipped_products_excluded_name == 0


def test_moysklad_product_row_unarchives_fetched_products():
    stats = MoySkladCatalogSyncStats()
    product_rows, _, _ = build_product_rows(
        [
            {
                "id": str(NEW_PRODUCT_ID),
                "externalCode": str(OLD_PRODUCT_ID),
                "code": "P-001",
                "name": "Product",
                "archived": True,
            }
        ],
        stats,
    )

    assert product_rows[0].archived is False


@pytest.mark.anyio
async def test_catalog_keeps_hash_code_product_only_with_a_verified_parent_link():
    parent = {"id": str(NEW_PRODUCT_ID), "name": "KPV", "article": "00-00000150", "externalCode": "catalog#150"}
    variant = {
        "id": str(VARIANT_5_ID),
        "name": "KPV (5мг)",
        "code": "НФ-00000317",
        "product": {"id": str(NEW_PRODUCT_ID), "externalCode": parent["externalCode"]},
        "salePrices": [{"value": 179000, "priceType": {"id": MOY_SKLAD_PRICE_TYPE_ID},
                        "currency": {"id": MOY_SKLAD_CURRENCY_ID}}],
    }
    unrelated = {
        "id": str(VARIANT_10_ID), "name": "Wrong variant",
        "product": {"id": str(OLD_PRODUCT_ID), "externalCode": parent["externalCode"]},
    }
    shadow_product = {**parent, "id": str(OLD_PRODUCT_ID), "name": "Export shadow", "pathName": "Сырье и материалы"}

    class Catalog(CatalogMixin):
        _included_product_ids = set()

        async def get_all(self, path, **kwargs):
            return {"/entity/product": [parent, shadow_product], "/entity/variant": [variant, unrelated],
                    "/report/stock/all": []}[path]

    products, variants, stats = await Catalog().fetch_catalog_rows()

    assert [(p.system_id, p.name, p.archived) for p in products] == [(NEW_PRODUCT_ID, "KPV", False)]
    assert [(v.system_id, v.product_system_id, v.price) for v in variants] == [
        (VARIANT_5_ID, NEW_PRODUCT_ID, Decimal("1790.00")),
    ]
    assert stats.skipped_variants_missing_product == 1


@pytest.mark.parametrize("archived_parent,variant_patch", [
    (False, {"product": {"id": str(OLD_PRODUCT_ID)}}),
    (False, {"id": "invalid"}),
    (False, {"archived": True}),
    (True, {}),
])
def test_variant_style_product_stays_excluded_without_an_active_parent_child_pair(archived_parent, variant_patch):
    parent = {"id": str(NEW_PRODUCT_ID), "name": "Export shadow", "externalCode": "product#variant",
              "variantsCount": 1, "archived": archived_parent}
    variant = {"id": str(VARIANT_5_ID), "product": {"id": str(NEW_PRODUCT_ID)}, **variant_patch}
    stats = MoySkladCatalogSyncStats()

    products, by_code, by_id = build_product_rows([parent], stats, variants=[variant])

    assert not (products or by_code or by_id)
    assert stats.skipped_products_variant_external_code == 1


@pytest.mark.anyio
async def test_moysklad_upsert_unarchives_existing_rows_when_they_return():
    product = Product(
        id=1,
        system_id=NEW_PRODUCT_ID,
        sku="P-001",
        name="Product",
        description="<p>Описание из Bitrix</p>",
        usage="<p>Применение из Bitrix</p>",
        expiration="<p>Хранение из Bitrix</p>",
        archived=True,
        in_stock=True,
    )
    variant = Variant(
        id=10,
        system_id=VARIANT_5_ID,
        product_id=1,
        sku="V-001",
        name="5 mg",
        stock=0,
        archived=True,
        price=Decimal("10"),
    )
    session = _FakeSession(products=[product], variants=[variant])

    stats = await upsert_catalog_rows(
        session,
        products=[
            MoySkladProductRow(
                system_id=NEW_PRODUCT_ID,
                sku="P-001",
                name="Product",
                description="Описание из МойСклад не является источником контента",
                archived=False,
            )
        ],
        variants=[
            MoySkladVariantRow(
                system_id=VARIANT_5_ID,
                product_system_id=NEW_PRODUCT_ID,
                sku="V-001",
                name="5 mg",
                stock=8,
                price=Decimal("10"),
            )
        ],
    )

    assert product.archived is False
    assert product.in_stock is True
    assert product.description == "<p>Описание из Bitrix</p>"
    assert product.usage == "<p>Применение из Bitrix</p>"
    assert product.expiration == "<p>Хранение из Bitrix</p>"
    assert variant.archived is False
    assert variant.stock == 8
    assert stats.unarchived_products == 1
    assert stats.unarchived_variants == 1


@pytest.mark.anyio
async def test_moysklad_upsert_creates_variant_with_parent_archive_state():
    product = Product(
        id=1,
        system_id=NEW_PRODUCT_ID,
        sku="P-001",
        name="Product",
        description=None,
        usage=None,
        expiration=None,
        archived=True,
        in_stock=False,
    )
    session = _FakeSession(products=[product], variants=[])

    stats = await upsert_catalog_rows(
        session,
        products=[
            MoySkladProductRow(
                system_id=NEW_PRODUCT_ID,
                sku="P-001",
                name="Product",
                description=None,
                archived=True,
            )
        ],
        variants=[
            MoySkladVariantRow(
                system_id=VARIANT_5_ID,
                product_system_id=NEW_PRODUCT_ID,
                sku="V-001",
                name="5 mg",
                stock=0,
                price=Decimal("10"),
            )
        ],
    )

    created_variant = next(item for item in session.added if isinstance(item, Variant))
    assert created_variant.archived is True
    assert stats.created_variants == 1
