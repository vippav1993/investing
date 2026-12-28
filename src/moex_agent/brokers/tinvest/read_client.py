from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from moex_agent.brokers.tinvest.gen import operations_pb2, orders_pb2
from moex_agent.brokers.tinvest.transport import (
    BrokerProtocolError,
    UnaryTransport,
    money_value_to_decimal,
)
from moex_agent.core.enums import OrderSide, OrderStatus
from moex_agent.core.ports import (
    BrokerCashView,
    BrokerOpenOrderView,
    BrokerPort,
    BrokerPositionView,
)

OPERATIONS_SERVICE = "tinkoff.public.invest.api.contract.v1.OperationsService"
ORDERS_SERVICE = "tinkoff.public.invest.api.contract.v1.OrdersService"
SANDBOX_SERVICE = "tinkoff.public.invest.api.contract.v1.SandboxService"

_STATUS_MAP = {
    orders_pb2.EXECUTION_REPORT_STATUS_FILL: OrderStatus.FILLED,
    orders_pb2.EXECUTION_REPORT_STATUS_REJECTED: OrderStatus.REJECTED,
    orders_pb2.EXECUTION_REPORT_STATUS_CANCELLED: OrderStatus.CANCELED,
    orders_pb2.EXECUTION_REPORT_STATUS_NEW: OrderStatus.ACKED,
    orders_pb2.EXECUTION_REPORT_STATUS_PARTIALLYFILL: OrderStatus.PARTIALLY_FILLED,
}


class _BrokerReader(BrokerPort):
    def __init__(
        self,
        transport: UnaryTransport,
        *,
        lot_sizes: Mapping[str, int],
        positions_method: str,
        portfolio_method: str,
        orders_method: str,
        operations_service: str = OPERATIONS_SERVICE,
        orders_service: str = ORDERS_SERVICE,
        positions_timeout_s: float = 1.0,
        cash_timeout_s: float = 1.0,
        orders_timeout_s: float = 0.5,
        canonical_id_for: Mapping[str, str] | None = None,
    ) -> None:
        self.transport = transport
        self.lot_sizes = dict(lot_sizes)
        self._canon_id = dict(canonical_id_for) if canonical_id_for is not None else {}
        self.positions_method = positions_method
        self.portfolio_method = portfolio_method
        self.orders_method = orders_method
        self.operations_service = operations_service
        self.orders_service = orders_service
        self.positions_timeout_s = positions_timeout_s
        self.cash_timeout_s = cash_timeout_s
        self.orders_timeout_s = orders_timeout_s

    async def fetch_positions(self, account_id: str) -> list[BrokerPositionView]:
        response = await self.transport.unary(
            service=self.operations_service,
            method=self.positions_method,
            request=operations_pb2.PositionsRequest(account_id=account_id),
            response_type=operations_pb2.PositionsResponse,
            timeout_s=self.positions_timeout_s,
        )
        if response.limits_loading_in_progress:
            raise BrokerProtocolError(
                "POSITION_LIMITS_LOADING", "Broker position limits are still loading"
            )
        positions: list[BrokerPositionView] = []
        for row in response.securities:
            b_uid = str(row.instrument_uid)
            uid = self._canon_id.get(b_uid, b_uid)
            lot_size = self.lot_sizes.get(uid)
            if lot_size is None or lot_size < 1:
                raise BrokerProtocolError("LOT_SIZE_UNKNOWN", f"Missing lot size for {b_uid}")
            total_shares = int(row.balance) + int(row.blocked)
            if total_shares % lot_size != 0:
                raise BrokerProtocolError(
                    "POSITION_NOT_WHOLE_LOTS", "Broker position is not a whole number of lots"
                )
            positions.append(
                BrokerPositionView(
                    account_id=account_id,
                    instrument_uid=uid,
                    qty_lots=total_shares // lot_size,
                    settled_qty_lots=None,
                    settlement_date_hint=None,
                    average_price=None,
                )
            )
        return positions

    async def fetch_cash(self, account_id: str) -> BrokerCashView:
        positions, portfolio = await _gather_cash_calls(
            self.transport,
            operations_service=self.operations_service,
            positions_method=self.positions_method,
            portfolio_method=self.portfolio_method,
            account_id=account_id,
            positions_timeout_s=self.cash_timeout_s,
        )
        money_rub = sum(
            (
                money_value_to_decimal(m)
                for m in positions.money
                if m.currency.strip().upper() == "RUB"
            ),
            Decimal("0"),
        )
        blocked_rub = sum(
            (
                money_value_to_decimal(m)
                for m in positions.blocked
                if m.currency.strip().upper() == "RUB"
            ),
            Decimal("0"),
        )
        free_cash = money_rub
        reserved = blocked_rub
        total_cash = free_cash + reserved
        liquid = money_value_to_decimal(portfolio.total_amount_portfolio)
        return BrokerCashView(
            account_id=account_id,
            total_cash_rub=total_cash,
            free_cash_rub=free_cash,
            reserved_for_orders_rub=reserved,
            liquid_portfolio_rub=liquid,
        )

    async def fetch_open_orders(self, account_id: str) -> list[BrokerOpenOrderView]:
        response = await self.transport.unary(
            service=self.orders_service,
            method=self.orders_method,
            request=orders_pb2.GetOrdersRequest(account_id=account_id),
            response_type=orders_pb2.GetOrdersResponse,
            timeout_s=self.orders_timeout_s,
        )
        output: list[BrokerOpenOrderView] = []
        for order in response.orders:
            status = _STATUS_MAP.get(order.execution_report_status)
            if status is None:
                raise BrokerProtocolError(
                    "ORDER_STATUS_UNKNOWN", "Unknown broker order execution status"
                )
            price = money_value_to_decimal(order.initial_security_price)
            output.append(
                BrokerOpenOrderView(
                    account_id=account_id,
                    exchange_order_id=order.order_id or None,
                    order_request_id=order.order_request_id or None,
                    trade_order_id=None,
                    instrument_uid=self._canon_id.get(
                        str(order.instrument_uid), str(order.instrument_uid)
                    ),
                    side=OrderSide.BUY
                    if order.direction == orders_pb2.ORDER_DIRECTION_BUY
                    else OrderSide.SELL,
                    status=status,
                    qty_requested_lots=int(order.lots_requested),
                    qty_filled_lots=int(order.lots_executed),
                    limit_price=price if price > 0 else None,
                )
            )
        return output


class TInvestBrokerClient(_BrokerReader):
    def __init__(
        self,
        transport: UnaryTransport,
        *,
        lot_sizes: Mapping[str, int],
        positions_timeout_s: float = 1.0,
        orders_timeout_s: float = 0.5,
        canonical_id_for: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(
            transport,
            lot_sizes=lot_sizes,
            positions_method="GetPositions",
            portfolio_method="GetPortfolio",
            orders_method="GetOrders",
            positions_timeout_s=positions_timeout_s,
            orders_timeout_s=orders_timeout_s,
            canonical_id_for=canonical_id_for,
        )


class TInvestSandboxBrokerClient(_BrokerReader):
    def __init__(
        self,
        transport: UnaryTransport,
        *,
        lot_sizes: Mapping[str, int],
        positions_timeout_s: float = 1.0,
        orders_timeout_s: float = 0.5,
        canonical_id_for: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(
            transport,
            lot_sizes=lot_sizes,
            positions_method="GetSandboxPositions",
            portfolio_method="GetSandboxPortfolio",
            orders_method="GetSandboxOrders",
            operations_service=SANDBOX_SERVICE,
            orders_service=SANDBOX_SERVICE,
            positions_timeout_s=positions_timeout_s,
            orders_timeout_s=orders_timeout_s,
            canonical_id_for=canonical_id_for,
        )


async def _gather_cash_calls(
    transport: UnaryTransport,
    *,
    operations_service: str,
    positions_method: str,
    portfolio_method: str,
    account_id: str,
    positions_timeout_s: float,
) -> tuple[operations_pb2.PositionsResponse, operations_pb2.PortfolioResponse]:
    import asyncio

    positions, portfolio = await asyncio.gather(
        transport.unary(
            service=operations_service,
            method=positions_method,
            request=operations_pb2.PositionsRequest(account_id=account_id),
            response_type=operations_pb2.PositionsResponse,
            timeout_s=positions_timeout_s,
        ),
        transport.unary(
            service=operations_service,
            method=portfolio_method,
            request=operations_pb2.PortfolioRequest(account_id=account_id),
            response_type=operations_pb2.PortfolioResponse,
            timeout_s=positions_timeout_s,
        ),
    )
    return positions, portfolio
