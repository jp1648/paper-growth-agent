from __future__ import annotations

import os
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_serializer, model_validator

from .models import PAPER_URL, Model


class Security(Model):
    sector: str = Field(min_length=1)
    cik: str = Field(pattern=r"^\d{1,10}$")
    kind: Literal["common_stock"] = "common_stock"


MILLION = Decimal(1_000_000)
# Optional settings left out of saved configuration while unset, so adding them
# does not change the fingerprint that existing records are bound to.
OPTIONAL_DEFAULTS = {
    "cache_write_cost_per_million": None,
    "cached_input_cost_per_million": None,
    "research_reserve_bytes_per_token": 1,
    "research_max_calculation_calls": None,
    "research_specialist_cost_usd": None,
    "research_specialist_turns": None,
    "overnight_research_hour": None,
    "research_screen_ratio": None,
    "scenario_weights": None,
    "market_discovery": False,
    "robinhood_intraday": False,
    "unquantified_risk_allowance": Decimal("0.05"),
}


def _omit_unset(data):
    # JSON output carries decimals as text, so compare as text when the default is a decimal.
    def unset(key, value):
        default = OPTIONAL_DEFAULTS[key]
        return str(value) == str(default) if isinstance(default, Decimal) else value == default

    return {k: v for k, v in data.items() if k not in OPTIONAL_DEFAULTS or not unset(k, v)}


def _check_cache_ceilings(rates):
    """Cached input may not exceed plain input, which may not exceed cache writes."""
    plain, written, cached = (
        rates.input_cost_per_million,
        rates.cache_write_cost_per_million,
        rates.cached_input_cost_per_million,
    )
    if plain is not None and written is not None and written < plain:
        raise ValueError("cache_write_cost_per_million must not be below input_cost_per_million")
    if plain is not None and cached is not None and cached > plain:
        raise ValueError("cached_input_cost_per_million must not be above input_cost_per_million")


def cache_split(input_tokens, written, cached):
    """Return the provider's (written, cached) input split, or all input as written if it is unusable."""
    if all(type(n) is int and n >= 0 for n in (written, cached)) and written + cached <= input_tokens:
        return written, cached
    return input_tokens, 0


class ResearchModel(Model):
    model: str = Field(min_length=1)
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    input_cost_per_million: Decimal = Field(ge=0)
    output_cost_per_million: Decimal = Field(ge=0)
    cache_write_cost_per_million: Decimal | None = Field(default=None, ge=0)
    cached_input_cost_per_million: Decimal | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def cache_ceilings_ordered(self):
        _check_cache_ceilings(self)
        return self

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        return _omit_unset(handler(self))

    @property
    def cache_priced(self):
        return self.cache_write_cost_per_million is not None or self.cached_input_cost_per_million is not None

    @property
    def top_input_cost_per_million(self):
        """The highest input ceiling: what input costs when nothing is known about caching."""
        written = self.cache_write_cost_per_million
        return self.input_cost_per_million if written is None else written

    def cost(self, input_tokens, output_tokens, written=None, cached=None):
        """Estimated ceiling cost of one call from provider-reported token counts."""
        top = self.top_input_cost_per_million
        written, cached = cache_split(input_tokens, written, cached)
        cached_rate = (
            top if self.cached_input_cost_per_million is None else self.cached_input_cost_per_million
        )
        return (
            Decimal(input_tokens - written - cached) * self.input_cost_per_million
            + Decimal(written) * top
            + Decimal(cached) * cached_rate
            + Decimal(output_tokens) * self.output_cost_per_million
        ) / MILLION

    def reserve(self, size_bytes, output_tokens, bytes_per_token=1):
        """Pre-dispatch ceiling for a request of this size, before caching is known."""
        tokens = -(-size_bytes // bytes_per_token) + 2048
        return (
            Decimal(tokens) * self.top_input_cost_per_million
            + Decimal(output_tokens) * self.output_cost_per_million
        ) / MILLION


class ScenarioWeights(Model):
    """Explicit, uncalibrated probabilities for mutually exclusive equity outcomes."""

    downside: Decimal = Field(gt=0, lt=1, decimal_places=6)
    base: Decimal = Field(gt=0, lt=1, decimal_places=6)
    upside: Decimal = Field(gt=0, lt=1, decimal_places=6)

    @model_validator(mode="after")
    def probabilities(self):
        if self.downside + self.base + self.upside != 1:
            raise ValueError("Scenario probabilities must sum to one")
        return self


class Settings(Model):
    broker_url: str = PAPER_URL
    database: str = "state/ledger.sqlite"
    control_dir: str = "~/.local/state/paper-growth-agent"
    checkpoint_bucket: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
    executor_fence: bool = False
    initial_capital: Decimal = Field(default=Decimal(100000), gt=0)
    experiment_weeks: int = Field(default=12, ge=1)
    max_position: Decimal = Field(default=Decimal("0.10"), gt=0, le=1)
    max_sector: Decimal = Field(default=Decimal("0.40"), gt=0, le=1)
    max_positions: int = Field(default=10, ge=1)
    max_cumulative_loss_fraction: Decimal = Field(default=Decimal("0.10"), gt=0, le=1)
    max_daily_loss_fraction: Decimal = Field(default=Decimal("0.02"), gt=0, le=1)
    turnover_30d: Decimal = Field(default=Decimal("1.0"), gt=0)
    cooldown_hours: int = Field(default=24, ge=0)
    price_tolerance: Decimal = Field(default=Decimal("0.005"), ge=0, le=Decimal("0.05"))
    max_spread_fraction: Decimal = Field(default=Decimal("0.005"), gt=0, le=Decimal("0.05"))
    max_quote_participation: Decimal = Field(default=Decimal("0.10"), gt=0, le=1)
    scenario_weights: ScenarioWeights | None = None
    # Discount to researched value required before any purchase.
    buy_margin_of_safety: Decimal = Field(default=Decimal("0.15"), ge=0, lt=1)
    # Share of base value taken off for each risk nobody could put a number on.
    unquantified_risk_allowance: Decimal = Field(default=Decimal("0.05"), ge=0, lt=1)
    max_order_equity: Decimal = Field(default=Decimal("0.02"), gt=0, le=1)
    fee_buffer: Decimal = Field(default=Decimal(1), ge=0)
    quote_max_age_seconds: int = Field(default=60, ge=1, le=300)
    halt_max_age_seconds: int = Field(default=180, ge=1, le=600)
    order_ttl_minutes: int = Field(default=30, ge=1, le=390)
    time_in_force: Literal["day", "ioc"] = "day"
    feed: Literal["iex", "sip"] = "iex"
    poll_seconds: int = Field(default=60, ge=15)
    trigger_minutes: int = Field(default=15, ge=1)
    research_cache_hours: int = Field(default=12, ge=1)
    temporal_address: str | None = None
    temporal_namespace: str = Field(default="default", min_length=1)
    temporal_task_queue: str = Field(default="trader-research", min_length=1)
    temporal_tls: bool = False
    event_debounce_minutes: int = Field(default=15, ge=1)
    price_trigger: Decimal = Field(default=Decimal("0.05"), gt=0)
    preopen_minutes: int = Field(default=45, ge=1)
    # New York hour from which the evening before a session researches its opening plan.
    # Unset keeps research in the last preopen_minutes before the open.
    overnight_research_hour: int | None = Field(default=None, ge=18, le=23)
    # Skip paid research on stocks we do not hold unless a free estimate reaches this share of the price.
    market_discovery: bool = False
    research_screen_ratio: Decimal | None = Field(default=None, gt=0, le=5)
    model: str = "gpt-6.1-sol"
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    role_models: dict[
        Literal["research_lead", "business", "catalysts", "valuation", "adversarial"], ResearchModel
    ] = Field(default_factory=dict)
    research_max_model_calls: int = Field(default=24, ge=5, le=100)
    research_max_tool_calls: int = Field(default=48, ge=4, le=200)
    # Limits for one specialist in one phase (initial or correction). At a limit it must report, not fail.
    research_max_calculation_calls: int | None = Field(default=None, ge=1, le=50)
    research_specialist_cost_usd: Decimal | None = Field(default=None, gt=0)
    research_specialist_turns: int | None = Field(default=None, ge=2, le=50)
    research_max_seconds: int = Field(default=600, ge=30, le=3600)
    research_max_input_bytes: int = Field(default=180000, ge=10000, le=500000)
    research_max_output_tokens: int = Field(default=3000, ge=256, le=12000)
    research_max_cost_usd: Decimal = Field(default=Decimal(20), gt=0, le=100)
    research_daily_cost_usd: Decimal = Field(default=Decimal(20), ge=0, le=1000)
    robinhood_intraday: bool = False
    robinhood_enabled: bool = False
    robinhood_daily_calls: int = Field(default=12, ge=0, le=100)
    robinhood_cache_hours: int = Field(default=4, ge=1, le=24)
    x_enabled: bool = False
    x_daily_calls: int = Field(default=6, ge=0, le=30)
    x_cache_hours: int = Field(default=4, ge=1, le=24)
    sec_user_agent: str = ""
    input_cost_per_million: Decimal | None = Field(default=None, ge=0)
    output_cost_per_million: Decimal | None = Field(default=None, ge=0)
    cache_write_cost_per_million: Decimal | None = Field(default=None, ge=0)
    cached_input_cost_per_million: Decimal | None = Field(default=None, ge=0)
    # Bytes assumed per input token when reserving before a call. 1 is the most cautious.
    research_reserve_bytes_per_token: int = Field(default=1, ge=1, le=3)
    universe: dict[Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,9}$")], Security] = Field(
        default_factory=dict
    )
    research_only_universe: dict[Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,9}$")], Security] = Field(
        default_factory=dict
    )

    @property
    def research_universe(self) -> dict[str, Security]:
        return self.universe | self.research_only_universe

    def research_security(self, symbol: str) -> Security | None:
        """Only admission by the active experiment can extend SEC evidence access."""
        if symbol in self.research_universe:
            return self.research_universe[symbol]
        if not self.market_discovery or not symbol:
            return None
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(Path(self.database).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                """SELECT body FROM documents WHERE kind='discovery_identity' AND key=?
                AND scope=(SELECT json_extract(body,'$.id') FROM documents
                WHERE kind='state' AND scope='global' AND key='active')""",
                (symbol,),
            ).fetchone()
        return Security.model_validate_json(row[0]) if row else None

    def research_model(self, role: str) -> ResearchModel:
        if role in self.role_models:
            return self.role_models[role]
        if self.input_cost_per_million is None or self.output_cost_per_million is None:
            raise ValueError("Configure model token rates before research to enforce estimated spend limits")
        return ResearchModel(
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            input_cost_per_million=self.input_cost_per_million,
            output_cost_per_million=self.output_cost_per_million,
            cache_write_cost_per_million=self.cache_write_cost_per_million,
            cached_input_cost_per_million=self.cached_input_cost_per_million,
        )

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        return _omit_unset(handler(self))

    @model_validator(mode="after")
    def paper_only(self):
        _check_cache_ceilings(self)
        if self.temporal_address is not None and (
            not self.temporal_address.strip()
            or not self.temporal_tls
            and self.temporal_address not in {"localhost:7233", "127.0.0.1:7233", "[::1]:7233"}
        ):
            raise ValueError("Remote Temporal connections require TLS; address must be nonempty")
        if self.universe.keys() & self.research_only_universe.keys():
            raise ValueError("Research-only symbols must not overlap the execution universe")
        if self.executor_fence and not self.checkpoint_bucket:
            raise ValueError("Executor fencing requires a private checkpoint_bucket")
        if self.broker_url != PAPER_URL:
            raise ValueError("Only https://paper-api.alpaca.markets is allowed")
        for name in ("APCA_API_BASE_URL", "ALPACA_BASE_URL", "ALPACA_TRADING_URL"):
            if os.getenv(name, PAPER_URL) != PAPER_URL:
                raise ValueError(f"{name} points outside the paper endpoint")
        return self

    @classmethod
    def load(cls, path: str | Path = "config.toml") -> Settings:
        with Path(path).open("rb") as f:
            return cls.model_validate(tomllib.load(f))


def credentials() -> tuple[str, str]:
    key = os.getenv("ALPACA_PAPER_API_KEY")
    secret = os.getenv("ALPACA_PAPER_SECRET_KEY")
    if not key or not secret:
        raise ValueError(
            "Set ALPACA_PAPER_API_KEY and ALPACA_PAPER_SECRET_KEY from a dedicated paper account"
        )
    return key, secret
