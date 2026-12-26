"""Property-based tests for the pure logic of the KB prompt-context plugin.

Hypothesis drives the MCP reply parser, the URL policy, session-key
derivation, token-file name sanitisation, expiry coercion, boolean config
parsing, the hit-strength gate and the context-block formatter with
generated inputs. Nothing here touches the network: every function under
test is pure, or raises before any I/O happens.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

# Importing the sibling test module installs the Hermes stubs and loads
# the plugin under test exactly once for this process.
import test_plugin

plugin = test_plugin.plugin

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
TRUE_WORDS = frozenset({"true", "1", "yes", "on"})
FALSE_WORDS = frozenset({"false", "0", "no", "off"})

# -- strategies -----------------------------------------------------------

json_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(),
)

frames_with_result = st.fixed_dictionaries(
    {
        "jsonrpc": st.just("2.0"),
        "id": st.integers(min_value=0, max_value=1000),
        "result": st.dictionaries(st.text(min_size=1), json_scalars, max_size=5),
    }
)

error_frames = st.fixed_dictionaries(
    {
        "jsonrpc": st.just("2.0"),
        "id": st.integers(min_value=0, max_value=1000),
        "error": st.fixed_dictionaries({"code": st.integers(), "message": st.text()}),
    }
)

# A host that is never a loopback address.
safe_host = st.from_regex(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", fullmatch=True).filter(
    lambda host: host.lower() not in LOOPBACK_HOSTS
)

hit_fields = st.fixed_dictionaries(
    {
        "text": st.one_of(st.none(), st.text()),
        "source_name": st.one_of(st.none(), st.text()),
        "source_path": st.one_of(st.none(), st.text()),
        "chunk_id": st.one_of(st.none(), st.text()),
    }
)


def sse_framing(*frames: dict) -> str:
    return "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)


# -- _parse_reply ----------------------------------------------------------


@given(frames_with_result)
def test_parse_reply_accepts_a_json_object_with_a_result(frame):
    parsed = plugin._parse_reply(json.dumps(frame))
    assert parsed["result"] == frame["result"]


@given(frames_with_result)
def test_parse_reply_accepts_sse_framing(frame):
    parsed = plugin._parse_reply(sse_framing(frame))
    assert parsed["result"] == frame["result"]


@given(frames_with_result, error_frames)
def test_parse_reply_returns_the_first_result_frame(result_frame, error_frame):
    parsed = plugin._parse_reply(sse_framing(result_frame, error_frame))
    assert parsed["result"] == result_frame["result"]


@given(error_frames, frames_with_result)
def test_parse_reply_rejects_an_error_frame_before_any_result(err, ok):
    with pytest.raises(plugin.MalformedResponse):
        plugin._parse_reply(sse_framing(err, ok))


@given(
    st.one_of(
        st.lists(st.integers()),
        st.integers(),
        st.floats(allow_nan=False, allow_infinity=False),
        st.booleans(),
        st.none(),
        st.text(),
    )
)
def test_parse_reply_rejects_non_object_json(value):
    with pytest.raises(plugin.MalformedResponse):
        plugin._parse_reply(json.dumps(value))


@given(st.text(alphabet=st.sampled_from(list("xyz ,!?")), min_size=1))
def test_parse_reply_rejects_a_broken_json_object(body):
    with pytest.raises(plugin.MalformedResponse):
        plugin._parse_reply("{" + body + "}")


@given(
    st.fixed_dictionaries(
        {
            "jsonrpc": st.just("2.0"),
            "result": st.one_of(
                st.none(), st.integers(), st.text(), st.lists(st.integers())
            ),
        }
    )
)
def test_parse_reply_rejects_a_frame_whose_result_is_not_an_object(frame):
    with pytest.raises(plugin.MalformedResponse):
        plugin._parse_reply(json.dumps(frame))


# -- _require_secure_url ----------------------------------------------------


@given(safe_host, st.sampled_from(["", "/mcp", "/mcp?x=1#frag"]))
def test_secure_url_accepts_any_https_url(host, suffix):
    plugin._require_secure_url(f"https://{host}{suffix}")


@given(
    st.sampled_from(sorted({"localhost", "127.0.0.1", "[::1]", "LOCALHOST"})),
    st.sampled_from(["http", "HTTP", "HtTp"]),
)
def test_secure_url_accepts_http_to_a_loopback_host(host, scheme):
    plugin._require_secure_url(f"{scheme}://{host}/mcp")


def test_secure_url_refuses_an_unbracketed_ipv6_authority_over_http():
    # An IPv6 literal must be bracketed in a URL; the bare form is a
    # malformed authority and must fail closed, not slip through.
    with pytest.raises(plugin.InsecureURL):
        plugin._require_secure_url("http://::1/mcp")


def test_secure_url_policy_is_scheme_only_for_https():
    # The URL policy checks the scheme; for https it never inspects the host
    # (a malformed https authority fails later at connect time, which the
    # fail-open hook boundary already covers).
    plugin._require_secure_url("https://::1/mcp")


@given(safe_host, st.sampled_from(["http", "ftp", "file", "ws", "gopher"]))
def test_secure_url_refuses_http_off_loopback_and_other_schemes(host, scheme):
    with pytest.raises(plugin.InsecureURL):
        plugin._require_secure_url(f"{scheme}://{host}/mcp")


@given(safe_host)
def test_secure_url_refuses_a_url_without_a_scheme(host):
    with pytest.raises(plugin.InsecureURL):
        plugin._require_secure_url(f"{host}/mcp")


# -- _session_key -----------------------------------------------------------


@given(st.text(), st.dictionaries(st.text(min_size=1), st.text(), max_size=8))
def test_session_key_depends_only_on_the_url_and_the_sorted_headers(url, headers):
    items = sorted(headers.items())
    forward = dict(items)
    backward = dict(reversed(items))
    key = plugin._session_key(url, forward)
    assert key == plugin._session_key(url, backward)
    assert key[0] == url
    assert re.fullmatch(r"[0-9a-f]{32}", key[1])


@given(
    st.text(),
    st.text(min_size=1),
    st.text(min_size=1),
)
def test_session_key_separates_different_credentials(url, token_a, token_b):
    assume(token_a != token_b)
    headers_a = {"Authorization": "Bearer " + token_a}
    headers_b = {"Authorization": "Bearer " + token_b}
    assert plugin._session_key(url, headers_a) != plugin._session_key(url, headers_b)


@given(
    st.text(), st.text(), st.dictionaries(st.text(min_size=1), st.text(), max_size=4)
)
def test_session_key_keeps_the_url_verbatim(url_a, url_b, headers):
    assume(url_a != url_b)
    assert plugin._session_key(url_a, headers)[0] == url_a
    assert plugin._session_key(url_b, headers)[0] == url_b
    assert plugin._session_key(url_a, headers) != plugin._session_key(url_b, headers)


# -- _safe_token_filename ---------------------------------------------------


@given(st.text())
def test_safe_token_filename_is_never_empty_or_a_path(name):
    out = plugin._safe_token_filename(name)
    assert out
    assert len(out) <= 128
    assert out not in {".", ".."}
    assert "/" not in out and os.sep not in out
    assert "\\" not in out
    assert out == out.strip("_")
    assert re.fullmatch(r"[\w-]+", out)


@given(st.text(alphabet=st.sampled_from(list(" .,;:!@#%&*()[]{}<>|~`")), min_size=1))
def test_safe_token_filename_falls_back_to_default(name):
    assert plugin._safe_token_filename(name) == "default"


@given(st.text(min_size=1, max_size=400))
def test_safe_token_filename_is_bounded(name):
    out = plugin._safe_token_filename(name)
    assert len(out) <= 128
    assert plugin._safe_token_filename(out) == out


# -- _expiry_epoch ----------------------------------------------------------


@given(
    st.one_of(
        st.integers(min_value=-(10**15), max_value=10**15),
        st.floats(
            allow_nan=False, allow_infinity=False, min_value=-1e300, max_value=1e300
        ),
    )
)
def test_expiry_epoch_accepts_finite_numbers(value):
    assert plugin._expiry_epoch(value) == float(value)


@given(
    st.one_of(
        st.booleans(),
        st.none(),
        st.text(),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just(float("-inf")),
        st.lists(st.integers()),
        st.dictionaries(st.text(), st.integers()),
    )
)
def test_expiry_epoch_rejects_anything_else(value):
    with pytest.raises(plugin.MissingCredential):
        plugin._expiry_epoch(value)


# -- _boolish / _entry_enabled ----------------------------------------------


@given(st.sampled_from(sorted(TRUE_WORDS | FALSE_WORDS)), st.booleans())
def test_boolish_words_are_case_and_space_insensitive(word, flip):
    padded = f" {word.upper() if flip else word} "
    expected = word in TRUE_WORDS
    assert plugin._boolish(padded, not expected) is expected


@given(
    st.one_of(
        st.booleans(), st.integers(), st.floats(allow_nan=False, allow_infinity=False)
    )
)
def test_boolish_numbers_follow_truthiness(value):
    assert plugin._boolish(value, True) is bool(value)
    assert plugin._boolish(value, False) is bool(value)


def test_boolish_none_is_the_default():
    assert plugin._boolish(None, True) is True
    assert plugin._boolish(None, False) is False


@given(
    st.text().filter(
        lambda value: value.strip().lower() not in TRUE_WORDS | FALSE_WORDS
    )
)
def test_boolish_unknown_text_is_the_default(value):
    assert plugin._boolish(value, True) is True
    assert plugin._boolish(value, False) is False


def _spec_boolish(value, default):
    """An independent spelling of the documented boolean semantics."""
    if value is None:
        return default
    if isinstance(value, (bool, int, float)):
        return bool(value)
    lowered = value.strip().lower()
    if lowered in TRUE_WORDS:
        return True
    if lowered in FALSE_WORDS:
        return False
    return default


entry_values = st.sampled_from(
    [
        True,
        False,
        None,
        1,
        0,
        3,
        -2,
        0.0,
        1.5,
        "true",
        "TRUE",
        " yes ",
        "false",
        "No",
        "on",
        "off",
        "1",
        "0",
        "maybe",
        "",
    ]
)


@given(entry_values, entry_values)
def test_entry_enabled_follows_the_documented_semantics(enabled, disabled):
    entry: dict[str, object] = {}
    if enabled is not None:
        entry["enabled"] = enabled
    if disabled is not None:
        entry["disabled"] = disabled
    expected = _spec_boolish(enabled, True) and not _spec_boolish(disabled, False)
    assert plugin._entry_enabled(entry) is expected


def test_entry_enabled_defaults_to_on():
    assert plugin._entry_enabled({}) is True


# -- _strong_enough ---------------------------------------------------------


@given(
    st.one_of(
        st.floats(min_value=plugin.VECTOR_FLOOR, allow_infinity=False),
        st.integers(min_value=1),
    )
)
def test_strong_enough_accepts_a_strong_vector_score(value):
    assert plugin._strong_enough({"vector_score": value})


@given(
    st.one_of(
        st.floats(min_value=plugin.BM25_FLOOR, allow_infinity=False),
        st.integers(min_value=25),
    )
)
def test_strong_enough_accepts_a_strong_bm25_score(value):
    assert plugin._strong_enough({"bm25_score": value})


@given(
    st.floats(min_value=0.0, max_value=plugin.VECTOR_FLOOR - 1e-9, allow_infinity=False)
)
def test_strong_enough_rejects_a_weak_vector_score(value):
    assert not plugin._strong_enough({"vector_score": value})


@given(
    st.floats(min_value=0.0, max_value=plugin.BM25_FLOOR - 1e-9, allow_infinity=False)
)
def test_strong_enough_rejects_a_weak_bm25_score(value):
    assert not plugin._strong_enough({"bm25_score": value})


@given(
    st.fixed_dictionaries(
        {
            "vector_score": st.one_of(
                st.none(), st.booleans(), st.text(), st.lists(st.integers())
            ),
            "bm25_score": st.one_of(
                st.none(), st.booleans(), st.text(), st.lists(st.integers())
            ),
        }
    )
)
def test_strong_enough_rejects_non_numeric_scores(hit):
    assert not plugin._strong_enough(hit)


def test_strong_enough_rejects_missing_scores():
    assert not plugin._strong_enough({})


@given(
    st.floats(min_value=plugin.VECTOR_FLOOR, allow_infinity=False),
    st.floats(min_value=0.0, max_value=plugin.BM25_FLOOR - 1e-9, allow_infinity=False),
)
def test_strong_enough_is_an_or(vec, bm25):
    assert plugin._strong_enough({"vector_score": vec, "bm25_score": bm25})


# -- _defang / _format_hits --------------------------------------------------


@given(st.text())
def test_defang_removes_angle_brackets_and_is_idempotent(text):
    out = plugin._defang(text)
    assert "<" not in out and ">" not in out
    assert plugin._defang(out) == out
    assert len(out) == len(text)


@given(st.lists(hit_fields, max_size=6))
def test_format_hits_keeps_the_wrapper_and_defangs_the_body(hits):
    block = plugin._format_hits(hits)
    lines = block.split("\n")
    assert lines[0] == "<kb-context>"
    assert lines[-1] == "</kb-context>"
    body = "\n".join(lines[1:-1])
    assert "<" not in body and ">" not in body


@given(st.lists(hit_fields, max_size=8))
def test_format_hits_numbers_every_hit(hits):
    block = plugin._format_hits(hits)
    for i in range(1, len(hits) + 1):
        assert f"{i}. " in block


@given(st.text())
def test_format_hits_truncates_and_defangs_the_snippet(text):
    hit = {"text": text, "source_name": "s", "source_path": "p", "chunk_id": "c"}
    block = plugin._format_hits([hit])
    expected = plugin._defang(" ".join(text.split())[: plugin.SNIPPET_CHARS])
    assert expected in block


def test_format_hits_labels_the_block_as_a_lead():
    block = plugin._format_hits([])
    assert "leads, not authority" in block
    assert block.count("<kb-context>") == 1
