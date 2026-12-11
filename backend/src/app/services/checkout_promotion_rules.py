from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

Money = Annotated[Decimal, Field(ge=0, le=1_000_000, decimal_places=2)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class RuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PromotionTarget(RuleInput):
    kind: Literal["variant", "product", "category"]
    id: int = Field(gt=0)
    quantity: int = Field(default=1, ge=1, le=100)


class GiftRule(RuleInput):
    product_id: int | None = Field(default=None, gt=0)
    variant_id: int | None = Field(default=None, gt=0)
    quantity: int = Field(default=1, ge=1, le=30)
    per_quantity: int | None = Field(default=None, ge=1, le=100)
    limit: int = Field(default=1, ge=1, le=30)
    budget: int | None = Field(default=None, ge=1, le=100_000)

    @model_validator(mode="after")
    def quantity_fits_limit(self):
        if bool(self.product_id) == bool(self.variant_id):
            raise ValueError("Choose a gift product or an exact variant")
        if self.quantity > self.limit:
            raise ValueError("Gift quantity exceeds the per-order limit")
        return self


class DiscountRule(RuleInput):
    kind: Literal["percent", "amount", "bundle"]
    value: Money
    scope: Literal["matched", "cart"] = "matched"

    @model_validator(mode="after")
    def valid_value(self):
        if (self.kind == "percent" and not 0 < self.value <= 100) or (self.kind == "amount" and not self.value):
            raise ValueError("Invalid discount amount")
        if self.kind == "bundle" and self.scope != "matched":
            raise ValueError("The bundle price applies only to its items")
        return self


class BonusRule(RuleInput):
    kind: Literal["amount", "percent"]
    value: Money
    limit: int | None = Field(default=None, ge=1, le=100_000)

    @model_validator(mode="after")
    def valid_amount(self):
        if not self.value or (self.kind == "percent" and self.value > 100):
            raise ValueError("Invalid bonus amount")
        if self.kind == "amount" and self.value != int(self.value):
            raise ValueError("Bonus rubles must be a whole number")
        return self


class PromotionRules(RuleInput):
    targets: list[PromotionTarget] = Field(default_factory=list, max_length=25)
    match: Literal["any", "all"] = "any"
    excluded_product_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=100)
    excluded_variant_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=100)
    min_quantity: int = Field(default=1, ge=1, le=1000)
    min_cart: Money = Decimal(0)
    min_matched: Money = Decimal(0)
    countries: list[Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]] = Field(default_factory=list, max_length=30)
    cities: list[ShortText] = Field(default_factory=list, max_length=100)
    delivery_providers: list[Literal["CDEK", "YANDEX"]] = Field(default_factory=list, max_length=2)
    delivery_modes: list[Literal["pickup", "door"]] = Field(default_factory=list, max_length=2)
    audience: Literal["any", "first", "returning"] = "any"
    program: Literal[0, 1, 2] | None = None
    per_buyer_limit: int | None = Field(default=None, ge=1, le=10000)
    use_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    shipping: Literal["none", "free", "amount"] = "none"
    shipping_amount: Money | None = None
    gift: GiftRule | None = None
    discount: DiscountRule | None = None
    bonus: BonusRule | None = None
    stack: bool = False

    @model_validator(mode="after")
    def validate_effect(self):
        keys = [(t.kind, t.id) for t in self.targets]
        if len(keys) != len(set(keys)):
            raise ValueError("Do not repeat qualifying products")
        if not (self.shipping != "none" or self.gift or self.discount or self.bonus):
            raise ValueError("Choose at least one reward")
        if (self.shipping == "amount") != bool(self.shipping_amount):
            raise ValueError("A delivery cap is required only for a delivery discount")
        if self.discount and self.discount.kind == "bundle" and (
            self.match != "all" or len(keys) < 2 or any(t.kind == "category" for t in self.targets)
        ):
            raise ValueError("Choose all required products and quantities for a fixed-price bundle")
        return self


class PromotionInput(RuleInput):
    title: ShortText
    public_text: str = Field(default="", max_length=750)
    enabled: bool = False
    priority: int = Field(default=0, ge=-1000, le=1000)
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    rules: PromotionRules

    @model_validator(mode="after")
    def valid_dates(self):
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("The end must be after the start")
        return self
