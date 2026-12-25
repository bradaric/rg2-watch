import base64
import json

import httpx
import pytest
from test_analyze import REPORT, TILES
from test_evaluate import cli_args, env
from test_ollama import overwritten_raw

from rg2watch import cli
from rg2watch.analyze import (ARITHMETIC_PROMPT, ARITHMETIC_SCHEMA, PROMPT, SCHEMA, AnalysisError,
                              M3tisUnavailable, analyze_document, is_local, is_m3tis,
                              parse_m3tis_model, stored_model)
from rg2watch.cli import main
from rg2watch.config import Config, model_prices
from rg2watch.pipeline import _is_overload
from rg2watch.store import Store

MODEL = "m3tis:qwen4-35b-a3b-384k#low"
CFG = Config(model=MODEL)


def fake(handler):
    seen = []

    def wrapped(request):
        seen.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(wrapped)), seen


def ok(report=REPORT, *, fenced=False, finish="stop"):
    text = json.dumps(report)
    if fenced:
        text = f"```json\n{text}\n```"
    body = {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                     "finish_reason": finish}],
        "usage": {"prompt_tokens": 15349, "completion_tokens": 416, "total_tokens": 15765},
    }
    return lambda request: httpx.Response(200, json=body)


def test_selector_parsing_and_zero_price():
    assert is_m3tis(MODEL) and is_local(MODEL)
    assert parse_m3tis_model(MODEL) == ("qwen4-35b-a3b-384k", "low")
    assert parse_m3tis_model("m3tis:qwen4-35b-a3b-384k") == ("qwen4-35b-a3b-384k", None)
    assert stored_model(MODEL) == "qwen4-35b-a3b-384k#low"
    assert stored_model("m3tis:qwen4-35b-a3b-384k") == "qwen4-35b-a3b-384k"
    assert model_prices(CFG) == (0.0, 0.0)
    for bad in ("m3tis:", "m3tis:#low", "m3tis:qwen4#", "m3tis:a#b#c"):
        with pytest.raises(ValueError, match="m3tis model"):
            parse_m3tis_model(bad)


def test_request_shape_and_success():
    http, seen = fake(ok())
    result = analyze_document(TILES, http, CFG)
    req = seen[0]
    assert str(req.url) == "http://127.0.0.1:18080/v1/chat/completions"
    body = json.loads(req.content)
    assert body["model"] == "qwen4-35b-a3b-384k"
    assert body["reasoning_effort"] == "low"
    assert body["stream"] is False and body["temperature"] == 0.0 and body["max_tokens"] == 16000
    (msg,) = body["messages"]
    assert msg["role"] == "user"
    images = [part["image_url"]["url"] for part in msg["content"] if part["type"] == "image_url"]
    assert len(images) == 2
    assert images[0] == "data:image/jpeg;base64," + base64.b64encode(TILES[0].jpeg).decode("ascii")
    prompt_text = msg["content"][-1]["text"]
    assert prompt_text.startswith(PROMPT)
    assert json.dumps(SCHEMA, ensure_ascii=False, separators=(",", ":")) in prompt_text
    assert "p1a, p1b" in prompt_text.splitlines()[-1]
    assert (result.input_tokens, result.output_tokens, result.cost_usd) == (15349, 416, 0.0)
    assert result.model == "qwen4-35b-a3b-384k#low"
    assert result.stop_reason == "stop"
    assert set(result.report["numbers"]) >= {"registered", "list_votes"}


def test_no_effort_omits_reasoning_effort_and_strips_fences():
    http, seen = fake(ok(fenced=True))
    cfg = Config(model="m3tis:qwen4-35b-a3b-384k", m3tis_url="http://127.0.0.1:19999/v1/")
    result = analyze_document(TILES, http, cfg)
    assert str(seen[0].url) == "http://127.0.0.1:19999/v1/chat/completions"
    body = json.loads(seen[0].content)
    assert "reasoning_effort" not in body
    assert result.model == "qwen4-35b-a3b-384k"


def test_arithmetic_kind_uses_arithmetic_prompt_and_schema():
    raw = {
        "voted": {"value": 100, "legible": True},
        "ballots_in_box": {"value": 100, "legible": True},
        "invalid": {"value": 2, "legible": True},
        "valid": {"value": 98, "legible": True},
        "list_votes": [{"row": 1, "value": 60, "legible": True}, {"row": 2, "value": 38, "legible": True}],
    }
    http, seen = fake(ok(raw))
    result = analyze_document(TILES, http, CFG, kind="arithmetic")
    prompt_text = json.loads(seen[0].content)["messages"][0]["content"][-1]["text"]
    assert prompt_text.startswith(ARITHMETIC_PROMPT)
    assert json.dumps(ARITHMETIC_SCHEMA, ensure_ascii=False, separators=(",", ":")) in prompt_text
    assert result.report["valid"] == {"value": 98, "legible": True}
    assert result.report["list_votes"][1] == {"row": 2, "value": 38, "legible": True}


@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
def test_connection_problems_are_transient(exc):
    def boom(request):
        raise exc

    http, _ = fake(boom)
    with pytest.raises(M3tisUnavailable) as info:
        analyze_document(TILES, http, CFG)
    assert _is_overload(info.value)


@pytest.mark.parametrize("code", [429, 500, 503])
def test_busy_or_server_error_is_transient(code):
    http, _ = fake(lambda r: httpx.Response(code, text="busy"))
    with pytest.raises(M3tisUnavailable):
        analyze_document(TILES, http, CFG)


def test_bad_request_and_non_stop_raise_analysis_error():
    http, _ = fake(lambda r: httpx.Response(400, text="too many pixels"))
    with pytest.raises(AnalysisError, match="HTTP 400"):
        analyze_document(TILES, http, CFG)

    http, _ = fake(ok(finish="length"))
    with pytest.raises(AnalysisError, match="did not finish normally: length") as info:
        analyze_document(TILES, http, CFG)
    assert (info.value.input_tokens, info.value.output_tokens) == (15349, 416)


def test_bad_json_keeps_tokens():
    body = {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "not json {"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 5},
    }
    http, _ = fake(lambda r: httpx.Response(200, json=body))
    with pytest.raises(AnalysisError, match="not valid JSON") as info:
        analyze_document(TILES, http, CFG)
    assert (info.value.input_tokens, info.value.output_tokens) == (11, 5)


def test_analysis_client_routes_m3tis():
    client, why = cli._analysis_client(CFG)
    try:
        assert isinstance(client, httpx.Client) and why is None
    finally:
        if client is not None:
            client.close()
    bad_client, bad_why = cli._analysis_client(Config(model="m3tis:bad#"))
    assert bad_client is None and "m3tis model" in bad_why


def test_eval_m3tis_needs_no_yes_or_credentials(tmp_path, monkeypatch, capsys):
    pdfs, labels, _, _ = env(tmp_path, None)
    http, seen = fake(ok(overwritten_raw()))
    monkeypatch.setattr(cli, "_analysis_client", lambda cfg: (http, None))
    code = main(cli_args(tmp_path, labels, pdfs, "--model", MODEL, "--limit", "1"))
    out = capsys.readouterr()
    assert code == 0 and "local model, no API cost" in out.out
    assert "estimated cost" not in out.out and len(seen) == 1
    store = Store(tmp_path / "db" / "x.sqlite")
    row = store._db.execute("SELECT model, cost_usd FROM analyses").fetchone()
    assert (row["model"], row["cost_usd"]) == ("qwen4-35b-a3b-384k#low", 0.0)


def test_pipeline_local_arithmetic_recheck_uses_m3tis_and_spills_on_failure(tmp_path, monkeypatch):
    from test_pipeline import Env, P, clean_report, doc, nf, resp
    from rg2watch import analyze as analyze_mod
    from rg2watch.arithmetic import arithmetic_read
    from rg2watch.pipeline import PROMPT_VERSION

    primary = clean_report()
    primary["numbers"]["ballots_in_box"] = nf(801)
    targeted = arithmetic_read(primary)
    targeted["ballots_in_box"]["value"] = 800

    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    e = Env(ok_dir, resp(primary), arithmetic_recheck_enabled=True,
            arithmetic_local_model=MODEL)
    fail_dir = tmp_path / "fail"
    fail_dir.mkdir()
    e2 = Env(fail_dir, resp(primary), arithmetic_recheck_enabled=True,
             arithmetic_local_model=MODEL)

    http, seen = fake(ok(targeted))
    fail_http, _ = fake(lambda r: httpx.Response(503, text="busy"))
    monkeypatch.setattr(analyze_mod.httpx, "Client", lambda: http)
    d = doc()
    e.publish(d)
    assert e.drain() == 1
    assert e.pipe.process_arithmetic_next("local") is True
    assert len(seen) == 1 and str(seen[0].url) == "http://127.0.0.1:18080/v1/chat/completions"
    fixed = e.store.latest_report(d.url, "claude-opus-5-5", PROMPT_VERSION)
    assert fixed["numbers"]["ballots_in_box"]["value"] == 800
    assert fixed["arithmetic_recheck"]["model"] == "qwen4-35b-a3b-384k#low"
    assert e.store.arithmetic_recheck_counts(P)["done"] == 1

    monkeypatch.setattr(analyze_mod.httpx, "Client", lambda: fail_http)
    d2 = doc()
    e2.publish(d2)
    assert e2.drain() == 1
    assert e2.pipe.process_arithmetic_next("local") is True
    assert e2.store.arithmetic_recheck_counts(P)["sonnet"] == 1
