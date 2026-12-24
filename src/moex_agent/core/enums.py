from enum import Enum


class AutonomyLevel(str, Enum):
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class KillSwitchMode(str, Enum):
    NORMAL = "NORMAL"
    HALT_NEW = "HALT_NEW"
    CANCEL_ONLY = "CANCEL_ONLY"
    REDUCE_ONLY = "REDUCE_ONLY"


class OrderStatus(str, Enum):
    CREATED = "CREATED"
    RISK_APPROVED = "RISK_APPROVED"
    WAL_WRITTEN = "WAL_WRITTEN"
    SENT = "SENT"
    ACKED = "ACKED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"
    REPLACING = "REPLACING"


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class PositionEffect(str, Enum):
    OPEN = "OPEN"
    CLOSE = "CLOSE"


class OrderTypeKind(str, Enum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"
    BESTPRICE = "BESTPRICE"


class TimeInForceKind(str, Enum):
    DAY = "DAY"
    IOC = "IOC"
    FOK = "FOK"


class PriceKind(str, Enum):
    CURRENCY = "CURRENCY"
    POINT = "POINT"


class AssetType(str, Enum):
    EQUITY = "EQUITY"
    ETF = "ETF"
    BOND = "BOND"
    FUTURE = "FUTURE"
    CURRENCY = "CURRENCY"


class SessionProfileName(str, Enum):
    MORNING = "morning"
    MAIN = "main"
    EVENING = "evening"
    WEEKEND = "weekend"


class TradingEnv(str, Enum):
    BACKTEST = "backtest"
    REPLAY = "replay"
    PAPER = "paper"
    SANDBOX = "sandbox"
    LIVE = "live"


class AccountKind(str, Enum):
    BROKERAGE = "BROKERAGE"
    IIS3 = "IIS3"


class CashEntryType(str, Enum):
    TRADE_PRINCIPAL = "TRADE_PRINCIPAL"
    COMMISSION = "COMMISSION"
    EXCHANGE_FEE = "EXCHANGE_FEE"
    TAX = "TAX"
    DIVIDEND = "DIVIDEND"
    COUPON = "COUPON"
    COUPON_AMORTIZATION = "COUPON_AMORTIZATION"
    BOND_REDEMPTION = "BOND_REDEMPTION"
    VARIATION_MARGIN = "VARIATION_MARGIN"
    SHORT_BORROW_FEE = "SHORT_BORROW_FEE"
    MARGIN_INTEREST = "MARGIN_INTEREST"
    CASH_DEPOSIT = "CASH_DEPOSIT"
    CASH_WITHDRAWAL = "CASH_WITHDRAWAL"
    CORPORATE_ACTION = "CORPORATE_ACTION"
    RECONCILE_ADJUSTMENT = "RECONCILE_ADJUSTMENT"
