from datetime import timedelta
from decimal import Decimal
from enum import Enum
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    FLAT = "FLAT"


class SignalSource(str, Enum):
    QUANT_RULE = "QUANT_RULE"
    ML_MODEL = "ML_MODEL"
    LLM_AGENT = "LLM_AGENT"


class Signal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signal_id: UUID
    strategy_id: str = Field(min_length=1, max_length=64)
    code_version: str = Field(min_length=7)  # git SHA или версия модели
    source: SignalSource
    instrument_uid: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    class_code: str = Field(min_length=1)  # режим торгов (TQBR): тикер без него неоднозначен
    direction: Direction
    horizon_seconds: int = Field(gt=0)
    generated_at: AwareDatetime  # aware UTC
    data_asof: AwareDatetime  # макс. recv_ts входных данных сигнала
    valid_until: AwareDatetime  # жёсткий TTL; просроченное не исполняется
    ref_price: Decimal = Field(gt=0)
    max_entry_price: Decimal | None = Field(default=None, gt=0)  # верх цены для LONG
    min_entry_price: Decimal | None = Field(default=None, gt=0)  # низ цены для SHORT
    risk_budget_rub: Decimal = Field(gt=0)  # предложение; итог считает риск-ядро
    invalidation_price: Decimal | None = Field(default=None, gt=0)  # машинная инвалидация
    invalidation_note: str | None = None  # текст для человека, не условие исполнения
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)  # только аналитика
    evidence_refs: list[str] = Field(default_factory=list)  # ID документов/метрик из нашей БД
    schema_version: int = 1

    @model_validator(mode="after")
    def check_invariants(self) -> "Signal":
        if not (self.data_asof <= self.generated_at < self.valid_until):
            raise ValueError("Нарушено data_asof <= generated_at < valid_until")
        max_ttl = {
            SignalSource.LLM_AGENT: timedelta(minutes=30),
            SignalSource.ML_MODEL: timedelta(hours=4),
            SignalSource.QUANT_RULE: timedelta(hours=24),
        }[self.source]
        if self.valid_until - self.generated_at > max_ttl:
            raise ValueError("TTL превышает лимит для source")
        if self.direction == Direction.LONG and self.max_entry_price is None:
            raise ValueError("LONG требует max_entry_price")
        if self.direction == Direction.SHORT and self.min_entry_price is None:
            raise ValueError("SHORT требует min_entry_price")
        return self
