"""The price table is Anthropic's list price per million tokens (claude-api pricing table, cached 2026-11-03),
checked 2026-12-01: Claude Opus 5.5 $4 input / $20 output, Claude Sonnet 5.5 $2 / $10, Claude Haiku 5.5 $0.10 / $0.50
(prompts up to 100K tokens; Haiku runs only in explore/). Batch results are billed at half price. The --cap and the
recorded cost_usd use these."""
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import read  # noqa: E402
import weekly  # noqa: E402


def test_prices():
    assert read.PRICES == {"claude-opus-5-5": (4.00, 20.00), "claude-sonnet-5-5": (2.00, 10.00),
                           "claude-haiku-5-5": (0.10, 0.50)}
    assert {weekly.READ_MODEL, weekly.SYNTH_MODEL} <= set(read.PRICES)


@pytest.mark.parametrize("batch, usd", [(True, 6.0), (False, 12.0)])
def test_batch_is_half_price(batch, usd):
    msg = NS(stop_reason="end_turn", content=[NS(type="text", text='{"findings": []}')],
             usage=NS(input_tokens=1_000_000, output_tokens=1_000_000))
    schema = type("S", (), {"model_validate": staticmethod(lambda d: NS(model_dump=lambda: d))})
    assert read.parse_message(msg, "claude-sonnet-5-5", schema=schema, batch=batch)["cost_usd"] == usd
