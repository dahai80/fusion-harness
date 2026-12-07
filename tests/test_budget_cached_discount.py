"""Issue #863 item 2: budgets meter the UNCACHED prompt only. Cached prompt
tokens ride the provider prefix cache (88% hit rate measured on a real
member run) and are billed at a fraction of full price — counting them at
full value overstates spend and stops runs early."""

from fusion_harness.funnels import CacheTelemetry, LLMFunnel, billable_prompt_tokens


class _Budget:
    def __init__(self) -> None:
        self.calls = []

    def is_exceeded(self, graph_id=""):
        return False

    def record_usage(self, prompt, completion, graph_id=""):
        self.calls.append((prompt, completion, graph_id))


class _Ctx:
    graph_id = "g1"


def test_billable_openai_style_subtracts_cached():
    usage = {
        "prompt_tokens": 1000,
        "prompt_tokens_details": {"cached_tokens": 800},
        "completion_tokens": 100,
    }
    assert billable_prompt_tokens(usage) == 200


def test_billable_anthropic_style_unchanged():
    # input_tokens excludes cache reads already — nothing to subtract.
    usage = {"input_tokens": 200, "cache_read_input_tokens": 800}
    assert billable_prompt_tokens(usage) == 200


def test_billable_no_cache_full_price():
    assert billable_prompt_tokens({"prompt_tokens": 500}) == 500
    assert billable_prompt_tokens(None) == 0


def test_post_llm_records_uncached_prompt():
    funnel = LLMFunnel(budget_ref=_Budget())
    funnel.post_llm(
        _Ctx(),
        usage={
            "prompt_tokens": 1000,
            "prompt_tokens_details": {"cached_tokens": 800},
            "completion_tokens": 100,
        },
    )
    assert funnel.budget_ref.calls == [(200, 100, "g1")]


def test_cache_telemetry_still_tracks_raw_totals():
    tel = CacheTelemetry()
    tel.record_usage(
        {
            "prompt_tokens": 1000,
            "prompt_tokens_details": {"cached_tokens": 800},
        }
    )
    assert tel.input_tokens == 1000
    assert tel.cached_input_tokens == 800
