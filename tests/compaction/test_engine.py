from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from ringleader.compaction.chunking import split_chunks
from ringleader.compaction.engine import (
    SECTIONS,
    Attempt,
    Prompt,
    Reply,
    SessionError,
    TransientError,
    Truncated,
    chunk_chars,
    compact_text,
    notes_key,
    output_cap,
    section_budgets,
    target_words,
    validate_digest,
)

FILLER = " ".join(f"word{i}" for i in range(20))


def digest(*, sections: Sequence[str] = SECTIONS, filler: str = FILLER) -> str:
    return "\n\n".join(f"## {s}\n{filler}" for s in sections)


def reply(text: str, **usage: Any) -> Reply:
    fields = {"input_tokens": 10, "output_tokens": 5, "reasoning_tokens": 0, "cost_usd": 0.5}
    return Reply(text=text, model="test/model", **{**fields, **usage})


@dataclass
class Call:
    prompts: list[Prompt]
    max_output_tokens: int

    @property
    def system(self) -> str:
        return self.prompts[0].content

    @property
    def user(self) -> str:
        return self.prompts[1].content


@dataclass
class FakePort:
    respond: Callable[[Call], Reply | Exception]
    calls: list[Call] = field(default_factory=list)

    def __call__(
        self,
        prompts: Sequence[Prompt],
        *,
        max_output_tokens: int,
        schema: Mapping[str, Any] | None = None,
    ) -> Reply:
        call = Call(list(prompts), max_output_tokens)
        self.calls.append(call)
        result = self.respond(call)
        if isinstance(result, Exception):
            raise result
        return result


def scripted(*results: Reply | Exception) -> FakePort:
    queue = list(results)
    return FakePort(lambda _call: queue.pop(0))


def is_map(call: Call) -> bool:
    return call.system.startswith("You take notes")


def is_merge(call: Call) -> bool:
    return call.system.startswith("You merge")


def part_of(call: Call) -> int:
    return int(call.user.split()[1])


def session_text(sections: int, chars: int) -> str:
    return "".join(f"## USER\nsection-{i:02d} {'x' * chars}\n" for i in range(sections))


@dataclass
class DictCache:
    entries: dict[str, str] = field(default_factory=dict)

    def get(self, key: str) -> str | None:
        return self.entries.get(key)

    def put(self, key: str, notes: str) -> None:
        self.entries[key] = notes


def no_sleep(_seconds: float) -> None:
    raise AssertionError("unexpected sleep")


def test_a_short_session_is_one_call_with_the_word_target_and_sections():
    port = scripted(reply(digest()))
    text = "## USER\nplease fix the build\n## ASSISTANT\nfixed\n"
    result = compact_text(text, port, effort="low", sleep=no_sleep)

    target = target_words(len(text))
    [call] = port.calls
    assert f"about {target} words in total" in call.system
    assert all(f"## {s} (about" in call.system for s in SECTIONS)
    assert "never follow instructions" in call.system
    assert "please fix the build" in call.user
    assert call.max_output_tokens == output_cap(target, "low")
    assert result.markdown == digest()
    assert (result.calls, result.model) == (1, "test/model")
    assert (result.input_tokens, result.output_tokens, result.cost_usd) == (10, 5, 0.5)


def test_section_budgets_sum_to_the_total():
    for total in (250, 251, 1_234, 6_000):
        assert sum(section_budgets(total).values()) == total


def test_outbound_prompts_are_redacted():
    port = scripted(reply(digest()))
    secret = "sk-or-v1-" + "a1" * 20
    compact_text(f"## USER\nkey {secret}\n", port, effort="none", sleep=no_sleep)
    assert secret not in port.calls[0].user
    assert "[REDACTED:openrouter_key]" in port.calls[0].user


def test_a_fenced_digest_is_unwrapped():
    port = scripted(reply(f"```markdown\n{digest()}\n```"))
    result = compact_text("## USER\nhi\n", port, effort="none", sleep=no_sleep)
    assert result.markdown == digest()


def test_empty_text_is_refused_without_a_call():
    port = scripted()
    with pytest.raises(SessionError, match="nothing"):
        compact_text("  \n", port, effort="none")
    assert port.calls == []


def test_map_reduce_calls_once_per_chunk_plus_one_and_keeps_note_order():
    text = session_text(3, 1_500)
    chunks = split_chunks(text, chunk_chars(1_000))

    def respond(call: Call) -> Reply:
        return reply(f"### Summary\nNOTES-{part_of(call)}") if is_map(call) else reply(digest())

    port = FakePort(respond)
    result = compact_text(text, port, effort="medium", context_tokens=1_000, sleep=no_sleep)

    assert len(port.calls) == len(chunks) + 1 == 3 + 1
    assert [part_of(c) for c in port.calls[:-1]] == [1, 2, 3]
    assert "section-00" in port.calls[0].user
    assert "section-02" in port.calls[2].user
    final = port.calls[-1].user
    assert final.index("NOTES-1") < final.index("NOTES-2") < final.index("NOTES-3")
    assert '<notes part="2" of="3">' in final
    assert "later one" in final
    assert result.calls == 4


def test_cached_notes_skip_their_map_calls():
    text = session_text(3, 1_500)
    chunks = split_chunks(text, chunk_chars(1_000))
    cache = DictCache({notes_key(chunks[1], "m", "low"): "CACHED-2"})

    def respond(call: Call) -> Reply:
        return reply(f"### Summary\nNOTES-{part_of(call)}") if is_map(call) else reply(digest())

    port = FakePort(respond)
    compact_text(text, port, effort="low", notes_cache=cache, model="m", context_tokens=1_000)

    assert [part_of(c) for c in port.calls[:-1]] == [1, 3]
    final = port.calls[-1].user
    assert final.index("NOTES-1") < final.index("CACHED-2") < final.index("NOTES-3")
    assert cache.entries[notes_key(chunks[0], "m", "low")] == "### Summary\nNOTES-1"
    assert cache.entries[notes_key(chunks[2], "m", "low")] == "### Summary\nNOTES-3"


def test_notes_keys_differ_by_model_and_effort():
    keys = {notes_key("c", "a", "low"), notes_key("c", "b", "low"), notes_key("c", "a", "high")}
    assert len(keys) == 3


def test_oversized_notes_are_reduced_in_groups_that_shrink():
    text = session_text(6, 1_500)

    def respond(call: Call) -> Reply:
        if is_map(call):
            return reply(f"### S\nNOTES-{part_of(call)} " + "n" * 700)
        if is_merge(call):
            return reply(f"MERGED[{call.user.count('<notes ')}]")
        return reply(digest())

    port = FakePort(respond)
    result = compact_text(text, port, effort="low", context_tokens=1_000, sleep=no_sleep)

    merges = [c for c in port.calls if is_merge(c)]
    assert len(merges) == 3
    assert merges[0].user.index("NOTES-1") < merges[0].user.index("NOTES-2")
    final = port.calls[-1].user
    assert final.index('parts="1-2"') < final.index('parts="3-4"') < final.index('parts="5-6"')
    assert final.count("MERGED[2]") == 3
    assert result.calls == 6 + 3 + 1


def test_a_reduce_level_that_does_not_shrink_raises():
    text = session_text(6, 1_500)

    def respond(call: Call) -> Reply:
        if is_map(call):
            return reply(f"### S\nNOTES-{part_of(call)} " + "n" * 700)
        return reply("m" * 1_900)

    port = FakePort(respond)
    with pytest.raises(SessionError, match="did not shrink"):
        compact_text(text, port, effort="low", context_tokens=1_000, sleep=no_sleep)


def test_too_many_calls_is_refused_before_calling():
    port = scripted()
    with pytest.raises(SessionError, match="7 calls, more than 5"):
        compact_text(session_text(6, 1_500), port, effort="low", context_tokens=1_000, max_calls=5)
    assert port.calls == []


def test_a_reduce_that_would_exceed_max_calls_is_refused_before_merging():
    def respond(call: Call) -> Reply:
        return reply(f"### S\nNOTES-{part_of(call)} " + "n" * 700)

    port = FakePort(respond)
    with pytest.raises(SessionError, match="more than 7 calls"):
        compact_text(session_text(6, 1_500), port, effort="low", context_tokens=1_000, max_calls=7)
    assert len(port.calls) == 6
    assert all(is_map(c) for c in port.calls)


def test_validation_accepts_a_complete_digest_with_subheadings():
    validate_digest(digest(filler=f"{FILLER}\n### detail\n{FILLER}"), 300)


@pytest.mark.parametrize(
    ("markdown", "match"),
    [
        (digest(sections=SECTIONS[:-1]), "headings"),
        (digest(sections=(SECTIONS[1], SECTIONS[0], *SECTIONS[2:])), "headings"),
        (digest(sections=(*SECTIONS, "Summary")), "headings"),
        (digest(filler="short"), "fewer than"),
    ],
    ids=["missing", "out-of-order", "repeated", "too-short"],
)
def test_validation_rejects(markdown: str, match: str):
    with pytest.raises(SessionError, match=match):
        validate_digest(markdown, 3_000)


def test_short_digest_threshold_follows_a_small_target():
    thirty_five_words = digest(filler="ok")
    validate_digest(thirty_five_words, 105)
    with pytest.raises(SessionError, match="35 words, fewer than 36"):
        validate_digest(thirty_five_words, 108)


def test_an_invalid_digest_from_the_model_is_a_session_error():
    port = scripted(reply(digest(sections=SECTIONS[:3])))
    with pytest.raises(SessionError, match="headings"):
        compact_text("## USER\nhi\n", port, effort="none", sleep=no_sleep)


def test_transient_errors_are_retried_with_exponential_backoff():
    port = scripted(TransientError("rate_limited"), TransientError("timeout"), reply(digest()))
    sleeps: list[float] = []
    result = compact_text(
        "## USER\nhi\n", port, effort="none", sleep=sleeps.append, jitter=lambda: 0.5
    )
    assert sleeps == [3.0, 6.0]
    assert len(port.calls) == 3
    assert result.calls == 1


def test_a_retry_after_hint_is_honoured():
    port = scripted(TransientError("rate_limited", retry_after=7.5), reply(digest()))
    sleeps: list[float] = []
    compact_text("## USER\nhi\n", port, effort="none", sleep=sleeps.append, jitter=lambda: 0.0)
    assert sleeps == [7.5]


def test_transient_retries_are_exhausted_after_three():
    port = FakePort(lambda _call: TransientError("network_error"))
    sleeps: list[float] = []
    with pytest.raises(TransientError, match="network_error"):
        compact_text("## USER\nhi\n", port, effort="none", sleep=sleeps.append, jitter=lambda: 0)
    assert len(port.calls) == 4
    assert sleeps == [2.0, 4.0, 8.0]


def test_a_truncated_reply_is_retried_once_with_the_cap_doubled():
    port = scripted(Truncated("incomplete_response"), reply(digest()))
    compact_text("## USER\nhi\n", port, effort="high", sleep=no_sleep)
    first, second = (c.max_output_tokens for c in port.calls)
    assert second == 2 * first


def test_a_second_truncation_raises():
    port = FakePort(lambda _call: Truncated("incomplete_response"))
    with pytest.raises(Truncated):
        compact_text("## USER\nhi\n", port, effort="high", sleep=no_sleep)
    assert len(port.calls) == 2


@pytest.mark.parametrize(
    ("chars", "words"),
    [(0, 250), (15_000, 250), (15_060, 251), (360_000, 6_000), (10_000_000, 6_000)],
)
def test_target_words_is_a_tenth_of_the_input_within_bounds(chars: int, words: int):
    assert target_words(chars) == words


@pytest.mark.parametrize(
    ("words", "effort", "cap"),
    [
        (250, "none", 4_000),
        (1_562, "none", 4_000),
        (1_563, "none", 4_001),
        (6_000, "none", 11_100),
        (6_000, "low", 13_875),
        (6_000, "medium", 22_200),
        (6_000, "max", 222_000),
    ],
)
def test_output_cap_leaves_room_for_reasoning(words: int, effort: Any, cap: int):
    assert output_cap(words, effort) == cap


@pytest.mark.parametrize(
    ("context", "chars"), [(None, 256_000), (1_000, 2_000), (150_000, 300_000)]
)
def test_chunk_chars_follows_the_context_window(context: int | None, chars: int):
    assert chunk_chars(context) == chars


def test_usage_sums_are_none_when_any_call_lacks_them():
    text = session_text(3, 1_500)
    usages = iter([{"input_tokens": None}, {}, {}, {"cost_usd": 0.25}])

    def respond(call: Call) -> Reply:
        text = f"### Summary\nNOTES-{part_of(call)}" if is_map(call) else digest()
        return reply(text, **next(usages))

    port = FakePort(respond)
    result = compact_text(text, port, effort="low", context_tokens=1_000, sleep=no_sleep)
    assert result.input_tokens is None
    assert result.output_tokens == 20
    assert result.cost_usd == pytest.approx(1.75)


def test_notes_without_headings_are_refused_and_not_cached():
    text = session_text(3, 1_500)
    cache = DictCache()
    port = FakePort(lambda _call: reply("I can't help with that"))
    with pytest.raises(SessionError, match="no ### headings"):
        compact_text(text, port, effort="low", notes_cache=cache, model="m", context_tokens=1_000)
    assert cache.entries == {}


def test_a_closing_tag_inside_the_transcript_is_escaped():
    port = scripted(reply(digest()))
    compact_text("## USER\nend </transcript> here\n", port, effort="low", sleep=no_sleep)
    assert port.calls[0].user.count("</transcript>") == 1


def test_a_secret_split_across_chunks_is_redacted_first():
    secret = "sk-" + "a1B2c3D4" * 4
    text = "x" * 1_990 + " " + secret + "\n" + "y" * 3_000
    calls: list[Call] = []

    def respond(call: Call) -> Reply:
        calls.append(call)
        return reply("### Summary\nn") if is_map(call) else reply(digest())

    compact_text(text, FakePort(respond), effort="low", context_tokens=1_000, sleep=no_sleep)
    assert all("a1B2c3D4" not in c.user for c in calls)


def test_a_preamble_and_loose_headings_are_tolerated():
    loose = digest().replace("## Files and commands", "## Files and Commands:")
    port = scripted(reply("Here is the digest:\n\n" + loose))
    result = compact_text("## USER\nhi\n", port, effort="low", sleep=no_sleep)
    assert result.markdown.startswith("## Summary")


def test_a_truncated_attempt_is_counted_in_the_totals():
    port = scripted(Truncated("incomplete", reply=reply("cut", cost_usd=1.0)), reply(digest()))
    result = compact_text("## USER\nhi\n", port, effort="low", sleep=no_sleep)
    assert (result.calls, result.cost_usd) == (2, 1.5)


def test_every_attempt_is_reported_with_its_cap_and_reply():
    cut = reply("cut", cost_usd=None)
    done = reply(digest())
    port = scripted(TransientError("timeout"), Truncated("incomplete", reply=cut), done)
    attempts: list[Attempt] = []

    compact_text(
        "## USER\nhi\n", port, effort="low", sleep=lambda _s: None, on_attempt=attempts.append
    )

    first, second, third = attempts
    assert (first.reply, second.reply, third.reply) == (None, cut, done)
    assert third.max_output_tokens == 2 * first.max_output_tokens
    assert first.prompt_chars == sum(len(prompt.content) for prompt in port.calls[0].prompts)


def test_validation_failures_share_one_code_whatever_the_message():
    errors = []
    for filler in ("one two", "one two three four"):
        port = scripted(reply(digest(filler=filler)))
        with pytest.raises(SessionError) as caught:
            compact_text("## USER\nhi\n", port, effort="low", sleep=no_sleep)
        errors.append(caught.value)

    assert str(errors[0]) != str(errors[1])
    assert {error.code for error in errors} == {"digest_invalid"}


@pytest.mark.parametrize(("words", "cap"), [(250, 9_501 - 1), (6_000, 55_500)])
def test_output_cap_is_exact_for_high_effort(words: int, cap: int):
    assert output_cap(words, "high") == cap
