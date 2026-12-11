from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator


class TradingViewMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=120, pattern=r"^[a-zA-Z0-9_.:@-]+$")
    asset: Literal["BTC", "ETH"]
    minutes: Literal[5, 15]
    timestamp: float = Field(gt=0, lt=4_102_444_800)

    @field_validator("timestamp", mode="before")
    @classmethod
    def tradingview_time(cls, value):
        if isinstance(value, str) and "T" in value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("Alert timestamp needs a time zone")
            return parsed.timestamp()
        return value


class Alert(TradingViewMessage):
    side: Literal["UP", "DOWN"]
    label: str = Field(default="TradingView", max_length=80)


class MreaUpdate(TradingViewMessage):
    kind: Literal["mrea"]
    symbol: str = Field(min_length=1, max_length=60, pattern=r"^[a-zA-Z0-9_.:!/-]+$")
    trend_tf: str = Field(pattern=r"^([0-9]{1,4}|[0-9]{0,4}[SDWM])$")
    range_tf: str = Field(pattern=r"^([0-9]{1,4}|[0-9]{0,4}[SDWM])$")
    macro: Literal["BULLISH", "BEARISH", "NEUTRAL"]
    regime: Literal["RANGE", "TRANSITION", "UPWARD TREND", "DOWNWARD TREND", "INSUFFICIENT HISTORY"]
    efficiency: float | None = Field(ge=0, le=1)


class TradevisorUpdate(TradingViewMessage):
    kind: Literal["tradevisor"]
    symbol: str = Field(min_length=1, max_length=60, pattern=r"^[a-zA-Z0-9_.:!/-]+$")
    votes: list[Literal[-1, 0, 1] | None] = Field(min_length=6, max_length=6)
    long_score: float = Field(ge=0, le=100)
    short_score: float = Field(ge=0, le=100)
    relative_volume: float | None = Field(ge=0)


message_adapter = TypeAdapter(Alert | MreaUpdate | TradevisorUpdate)
