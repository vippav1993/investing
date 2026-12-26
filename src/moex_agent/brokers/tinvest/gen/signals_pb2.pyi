import datetime

from google.protobuf import timestamp_pb2 as _timestamp_pb2
from . import field_behavior_pb2 as _field_behavior_pb2
from . import common_pb2 as _common_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class StrategyType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    STRATEGY_TYPE_UNSPECIFIED: _ClassVar[StrategyType]
    STRATEGY_TYPE_TECHNICAL: _ClassVar[StrategyType]
    STRATEGY_TYPE_FUNDAMENTAL: _ClassVar[StrategyType]

class SignalDirection(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    SIGNAL_DIRECTION_UNSPECIFIED: _ClassVar[SignalDirection]
    SIGNAL_DIRECTION_BUY: _ClassVar[SignalDirection]
    SIGNAL_DIRECTION_SELL: _ClassVar[SignalDirection]

class SignalState(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    SIGNAL_STATE_UNSPECIFIED: _ClassVar[SignalState]
    SIGNAL_STATE_ACTIVE: _ClassVar[SignalState]
    SIGNAL_STATE_CLOSED: _ClassVar[SignalState]
    SIGNAL_STATE_ALL: _ClassVar[SignalState]
STRATEGY_TYPE_UNSPECIFIED: StrategyType
STRATEGY_TYPE_TECHNICAL: StrategyType
STRATEGY_TYPE_FUNDAMENTAL: StrategyType
SIGNAL_DIRECTION_UNSPECIFIED: SignalDirection
SIGNAL_DIRECTION_BUY: SignalDirection
SIGNAL_DIRECTION_SELL: SignalDirection
SIGNAL_STATE_UNSPECIFIED: SignalState
SIGNAL_STATE_ACTIVE: SignalState
SIGNAL_STATE_CLOSED: SignalState
SIGNAL_STATE_ALL: SignalState

class GetStrategiesRequest(_message.Message):
    __slots__ = ("strategy_id",)
    STRATEGY_ID_FIELD_NUMBER: _ClassVar[int]
    strategy_id: str
    def __init__(self, strategy_id: _Optional[str] = ...) -> None: ...

class GetStrategiesResponse(_message.Message):
    __slots__ = ("strategies",)
    STRATEGIES_FIELD_NUMBER: _ClassVar[int]
    strategies: _containers.RepeatedCompositeFieldContainer[Strategy]
    def __init__(self, strategies: _Optional[_Iterable[_Union[Strategy, _Mapping]]] = ...) -> None: ...

class Strategy(_message.Message):
    __slots__ = ("strategy_id", "strategy_name", "strategy_description", "strategy_url", "strategy_type", "active_signals", "total_signals", "time_in_position", "average_signal_yield", "average_signal_yield_year", "yield_year")
    STRATEGY_ID_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_NAME_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_DESCRIPTION_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_URL_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_TYPE_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_SIGNALS_FIELD_NUMBER: _ClassVar[int]
    TOTAL_SIGNALS_FIELD_NUMBER: _ClassVar[int]
    TIME_IN_POSITION_FIELD_NUMBER: _ClassVar[int]
    AVERAGE_SIGNAL_YIELD_FIELD_NUMBER: _ClassVar[int]
    AVERAGE_SIGNAL_YIELD_YEAR_FIELD_NUMBER: _ClassVar[int]
    YIELD_FIELD_NUMBER: _ClassVar[int]
    YIELD_YEAR_FIELD_NUMBER: _ClassVar[int]
    strategy_id: str
    strategy_name: str
    strategy_description: str
    strategy_url: str
    strategy_type: StrategyType
    active_signals: int
    total_signals: int
    time_in_position: int
    average_signal_yield: _common_pb2.Quotation
    average_signal_yield_year: _common_pb2.Quotation
    yield_year: _common_pb2.Quotation
    def __init__(self, strategy_id: _Optional[str] = ..., strategy_name: _Optional[str] = ..., strategy_description: _Optional[str] = ..., strategy_url: _Optional[str] = ..., strategy_type: _Optional[_Union[StrategyType, str]] = ..., active_signals: _Optional[int] = ..., total_signals: _Optional[int] = ..., time_in_position: _Optional[int] = ..., average_signal_yield: _Optional[_Union[_common_pb2.Quotation, _Mapping]] = ..., average_signal_yield_year: _Optional[_Union[_common_pb2.Quotation, _Mapping]] = ..., yield_year: _Optional[_Union[_common_pb2.Quotation, _Mapping]] = ..., **kwargs) -> None: ...

class GetSignalsRequest(_message.Message):
    __slots__ = ("signal_id", "strategy_id", "strategy_type", "instrument_uid", "to", "direction", "active", "paging")
    SIGNAL_ID_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_ID_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_TYPE_FIELD_NUMBER: _ClassVar[int]
    INSTRUMENT_UID_FIELD_NUMBER: _ClassVar[int]
    FROM_FIELD_NUMBER: _ClassVar[int]
    TO_FIELD_NUMBER: _ClassVar[int]
    DIRECTION_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    PAGING_FIELD_NUMBER: _ClassVar[int]
    signal_id: str
    strategy_id: str
    strategy_type: StrategyType
    instrument_uid: str
    to: _timestamp_pb2.Timestamp
    direction: SignalDirection
    active: SignalState
    paging: _common_pb2.Page
    def __init__(self, signal_id: _Optional[str] = ..., strategy_id: _Optional[str] = ..., strategy_type: _Optional[_Union[StrategyType, str]] = ..., instrument_uid: _Optional[str] = ..., to: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., direction: _Optional[_Union[SignalDirection, str]] = ..., active: _Optional[_Union[SignalState, str]] = ..., paging: _Optional[_Union[_common_pb2.Page, _Mapping]] = ..., **kwargs) -> None: ...

class GetSignalsResponse(_message.Message):
    __slots__ = ("signals", "paging")
    SIGNALS_FIELD_NUMBER: _ClassVar[int]
    PAGING_FIELD_NUMBER: _ClassVar[int]
    signals: _containers.RepeatedCompositeFieldContainer[Signal]
    paging: _common_pb2.PageResponse
    def __init__(self, signals: _Optional[_Iterable[_Union[Signal, _Mapping]]] = ..., paging: _Optional[_Union[_common_pb2.PageResponse, _Mapping]] = ...) -> None: ...

class Signal(_message.Message):
    __slots__ = ("signal_id", "strategy_id", "strategy_name", "instrument_uid", "create_dt", "direction", "initial_price", "info", "name", "target_price", "end_dt", "probability", "stoploss", "close_price", "close_dt")
    SIGNAL_ID_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_ID_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_NAME_FIELD_NUMBER: _ClassVar[int]
    INSTRUMENT_UID_FIELD_NUMBER: _ClassVar[int]
    CREATE_DT_FIELD_NUMBER: _ClassVar[int]
    DIRECTION_FIELD_NUMBER: _ClassVar[int]
    INITIAL_PRICE_FIELD_NUMBER: _ClassVar[int]
    INFO_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    TARGET_PRICE_FIELD_NUMBER: _ClassVar[int]
    END_DT_FIELD_NUMBER: _ClassVar[int]
    PROBABILITY_FIELD_NUMBER: _ClassVar[int]
    STOPLOSS_FIELD_NUMBER: _ClassVar[int]
    CLOSE_PRICE_FIELD_NUMBER: _ClassVar[int]
    CLOSE_DT_FIELD_NUMBER: _ClassVar[int]
    signal_id: str
    strategy_id: str
    strategy_name: str
    instrument_uid: str
    create_dt: _timestamp_pb2.Timestamp
    direction: SignalDirection
    initial_price: _common_pb2.Quotation
    info: str
    name: str
    target_price: _common_pb2.Quotation
    end_dt: _timestamp_pb2.Timestamp
    probability: int
    stoploss: _common_pb2.Quotation
    close_price: _common_pb2.Quotation
    close_dt: _timestamp_pb2.Timestamp
    def __init__(self, signal_id: _Optional[str] = ..., strategy_id: _Optional[str] = ..., strategy_name: _Optional[str] = ..., instrument_uid: _Optional[str] = ..., create_dt: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., direction: _Optional[_Union[SignalDirection, str]] = ..., initial_price: _Optional[_Union[_common_pb2.Quotation, _Mapping]] = ..., info: _Optional[str] = ..., name: _Optional[str] = ..., target_price: _Optional[_Union[_common_pb2.Quotation, _Mapping]] = ..., end_dt: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., probability: _Optional[int] = ..., stoploss: _Optional[_Union[_common_pb2.Quotation, _Mapping]] = ..., close_price: _Optional[_Union[_common_pb2.Quotation, _Mapping]] = ..., close_dt: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...
