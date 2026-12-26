"""RiskReporter (Phase 2, ADR-0007 §2): numbers are never free-form LLM output.

Numeric block is rendered deterministically by Python from Decimal values. If an optional LLM comment
is requested, acceptance requires that the multiset (Counter) of numeric literals in the ENTIRE final
text equals the multiset of numeric literals in the deterministic template: the comment can neither
alter an existing number nor introduce any new digit/amount/percentage (even by repeating one). Any
deviation or LLM outage falls back cleanly to the deterministic template.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.core.enums import KillSwitchMode

_DEC_LITERAL_RE = re.compile(r"-?\d+(?:\.\d+)?")


class RiskReportError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class RiskNumbersBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope_label: str = Field(min_length=1, max_length=60)
    nav_rub: Decimal
    pnl_rub: Decimal
    pnl_pct: Decimal
    max_drawdown_pct: Decimal = Field(ge=0)
    fees_rub: Decimal = Field(ge=0)
    open_positions_count: int = Field(ge=0)
    unresolved_incidents_count: int = Field(ge=0)
    kill_switch_mode: KillSwitchMode


@dataclass(frozen=True, slots=True)
class RiskReportOutput:
    text: str
    comment_source: Literal["deterministic_template", "llm_verified"]
    llm_attempted: bool
    llm_rejected_code: str | None


def render_risk_numbers_block(block: RiskNumbersBlock) -> str:
    return (
        f"Режим: {block.kill_switch_mode.value} | "
        f"NAV: {format(block.nav_rub, 'f')} RUB | "
        f"PnL: {format(block.pnl_rub, 'f')} RUB ({format(block.pnl_pct, 'f')}%) | "
        f"Макс. просадка: {format(block.max_drawdown_pct, 'f')}% | "
        f"Комиссии: {format(block.fees_rub, 'f')} RUB | "
        f"Позиций: {block.open_positions_count} | "
        f"Открытых инцидентов: {block.unresolved_incidents_count} | "
        f"Разрез: {block.scope_label}"
    )


def numeric_literals_counter(text: str) -> Counter[Decimal]:
    out: Counter[Decimal] = Counter()
    for m in _DEC_LITERAL_RE.finditer(text):
        try:
            out[Decimal(m.group(0))] += 1
        except InvalidOperation:
            continue
    return out


def verify_comment_number_invariance(template_text: str, final_text: str) -> bool:
    if "UNTRUSTED_CONTENT_BLOCK_7F3A" in final_text:
        return False
    return numeric_literals_counter(template_text) == numeric_literals_counter(final_text)


def build_risk_comment_prompt(template_text: str) -> list[dict[str, str]]:
    system_prompt = (
        "Ты RiskReporter. Перед тобой готовый детерминированный числовой блок риск-отчёта. "
        "Напиши короткий нейтральный комментарий на русском (не более 200 символов) о том, что "
        "пользователю стоит проверить. ЗАПРЕЩЕНО писать любые цифры или числа (ни новых, ни повторяя "
        "существующие), выдумывать PnL, изменять смысл блока или давать команду к сделке. Верни только "
        "текст комментария без кавычек и префиксов."
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": template_text},
    ]


class RiskReporter:
    def __init__(
        self,
        llm_complete: Callable[[list[dict[str, str]]], Awaitable[str]] | None = None,
    ) -> None:
        self._llm_complete = llm_complete

    async def render(
        self, block: RiskNumbersBlock, *, max_comment_chars: int = 220
    ) -> RiskReportOutput:
        template = render_risk_numbers_block(block)
        if self._llm_complete is None:
            return RiskReportOutput(
                text=template,
                comment_source="deterministic_template",
                llm_attempted=False,
                llm_rejected_code=None,
            )
        try:
            raw_comment = await self._llm_complete(build_risk_comment_prompt(template))
        except Exception as exc:
            return RiskReportOutput(
                text=template,
                comment_source="deterministic_template",
                llm_attempted=True,
                llm_rejected_code=f"LLM_ERROR_{type(exc).__name__}",
            )

        comment = raw_comment.strip().strip('"')
        if not comment or len(comment) > max_comment_chars or "\n" in comment:
            return RiskReportOutput(
                text=template,
                comment_source="deterministic_template",
                llm_attempted=True,
                llm_rejected_code="COMMENT_LENGTH_OR_FORMAT_INVALID",
            )
        candidate = f"{template}\nКомментарий: {comment}"
        if not verify_comment_number_invariance(template, candidate):
            return RiskReportOutput(
                text=template,
                comment_source="deterministic_template",
                llm_attempted=True,
                llm_rejected_code="COMMENT_NUMBER_INVARIANCE_VIOLATED",
            )
        return RiskReportOutput(
            text=candidate,
            comment_source="llm_verified",
            llm_attempted=True,
            llm_rejected_code=None,
        )
