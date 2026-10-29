"""Immutable input values and central limits for the read-only AP audit."""

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_serializer,
    field_validator,
)
from typing import Annotated, Any, Literal


class FrozenModel(BaseModel):
    """A closed immutable value; children must also use immutable containers."""

    model_config = ConfigDict(frozen=True, extra='forbid', allow_inf_nan=False)


def utc_datetime(value: datetime) -> datetime:
    """Require an explicit timezone and normalize a timestamp to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('timestamp must include a timezone')
    return value.astimezone(timezone.utc)


UTCDateTime = Annotated[datetime, AfterValidator(utc_datetime)]


def normalized_mac(value: str) -> str:
    """Normalize a complete MAC address, rejecting partial or malformed selectors."""
    if not isinstance(value, str):
        raise ValueError('MAC address must be a string')
    compact = re.sub(r'[:.-]', '', value.strip())
    if not re.fullmatch(r'[0-9a-fA-F]{12}', compact):
        raise ValueError('MAC address must contain exactly twelve hexadecimal digits')
    return ':'.join(compact[index : index + 2] for index in range(0, 12, 2)).lower()


class Money(FrozenModel):
    """An exact nonnegative amount in a caller-specified currency."""

    amount: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    currency: str

    @field_validator('amount', mode='before')
    @classmethod
    def exact_amount(cls, value: Any) -> Decimal:
        """Accept decimal text, Decimal or integers without a float conversion."""
        if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
            raise ValueError('amount must be decimal text, Decimal or an integer')
        try:
            result = Decimal(value)
        except ArithmeticError as error:
            raise ValueError('amount must be a finite decimal') from error
        if not result.is_finite():
            raise ValueError('amount must be finite')
        # Bound expansion before fixed-point formatting can allocate huge strings.
        exponent = result.as_tuple().exponent
        if not isinstance(exponent, int) or exponent < -6 or result.adjusted() > 17:
            raise ValueError('amount supports at most eighteen digits and six decimal places')
        return result

    @field_validator('currency')
    @classmethod
    def currency_code(cls, value: str) -> str:
        """Require a three-letter currency without implying an exchange rate."""
        if not re.fullmatch(r'[A-Za-z]{3}', value):
            raise ValueError('currency must contain exactly three letters')
        return value.upper()

    @field_serializer('amount')
    def decimal_text(self, value: Decimal) -> str:
        """Serialize money as decimal text on every output surface."""
        return format(value, 'f')


class PriceQuote(Money):
    """A quote with explicit unknown date, tax and delivery metadata."""

    quoted_at: date | None = None
    supplied_at: UTCDateTime | None = None
    includes_tax: StrictBool | None = None
    includes_delivery: StrictBool | None = None


class InstallationIntent(FrozenModel):
    """Caller assertions, kept distinct from observed controller facts."""

    replacement_mac: str | None = None
    candidate_firmware: str | None = Field(default=None, min_length=1, max_length=128)
    lan_destination: str | None = None
    mounting: Literal['ceiling', 'wall'] | None = None
    environment: Literal['indoor', 'outdoor'] | None = None

    @field_validator('replacement_mac', 'lan_destination')
    @classmethod
    def exact_identity(cls, value: str | None) -> str | None:
        """Validate supplied installation identities."""
        return None if value is None else normalized_mac(value)


class AuditRequest(FrozenModel):
    """Validated audit arguments; construction performs no I/O."""

    ap: str = Field(min_length=1, max_length=128)
    history_hours: StrictInt = Field(default=24, ge=1, le=168)
    sample_seconds: StrictInt = 0
    compare_model: str | None = Field(default=None, min_length=1, max_length=64)
    include_clients: tuple[str, ...] = ()
    price_quote: PriceQuote | None = None
    budget: Money | None = None
    installation: InstallationIntent | None = None

    @field_validator('ap', 'compare_model')
    @classmethod
    def nonblank_text(cls, value: str | None) -> str | None:
        """Reject blank names while preserving exact nonblank selectors."""
        if value is not None and not value.strip():
            raise ValueError('selector must not be blank')
        return value

    @field_validator('sample_seconds')
    @classmethod
    def bounded_sample(cls, value: int) -> int:
        """Allow a snapshot or one supported sampling interval."""
        if value != 0 and not 30 <= value <= 180:
            raise ValueError('sample_seconds must be 0 or an integer from 30 to 180')
        return value

    @field_validator('include_clients')
    @classmethod
    def unique_clients(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Normalize and bound explicit client assertions deterministically."""
        normalized = tuple(dict.fromkeys(normalized_mac(value) for value in values))
        if len(normalized) > 20:
            raise ValueError('at most twenty distinct clients may be included')
        return normalized


class AuditPolicy(FrozenModel):
    """All collection, freshness and output limits in one immutable value."""

    max_queries: StrictInt = Field(default=64, ge=1)
    max_history_pages: StrictInt = Field(default=20, ge=1)
    history_page_size: StrictInt = Field(default=100, ge=1, le=1000)
    max_examined_events: StrictInt = Field(default=6000, ge=1)
    max_retained_events: StrictInt = Field(default=200, ge=0)
    max_clients: StrictInt = Field(default=128, ge=0)
    max_topology_hops: StrictInt = Field(default=16, ge=1)
    request_timeout_seconds: float = Field(default=10.0, gt=0)
    snapshot_budget_seconds: float = Field(default=90.0, gt=0)
    sampled_overhead_seconds: float = Field(default=70.0, gt=0)
    max_budget_seconds: float = Field(default=250.0, gt=0)
    freshness_seconds: float = Field(default=180.0, gt=0)
    future_skew_seconds: float = Field(default=5.0, ge=0)
    text_limit: StrictInt = Field(default=512, ge=1)
    event_text_limit: StrictInt = Field(default=2048, ge=1)
    max_output_bytes: StrictInt = Field(default=512 * 1024, ge=1)
    finalization_seconds: float = Field(default=5.0, ge=0)

    def budget_seconds(self, request: AuditRequest) -> float:
        """Return the caller budget for this snapshot or sampled request."""
        proposed = (
            request.sample_seconds + self.sampled_overhead_seconds
            if request.sample_seconds
            else self.snapshot_budget_seconds
        )
        return min(proposed, self.max_budget_seconds)
