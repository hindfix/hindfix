"""The commented-out codex / gemini examples in hindfix.toml must stay valid."""
import json
import re
from pathlib import Path

from hindfix.agents import parse_metrics
from hindfix.models import load_config

ROOT = Path(__file__).resolve().parent.parent


def _uncomment(name: str) -> str:
    out, on = [], False
    for line in (ROOT / "hindfix.toml").read_text().splitlines():
        if line == f"# [agents.{name}]":
            on = True
        elif on and not line.startswith("#"):
            break
        if on:
            out.append(re.sub(r"^# ?", "", line))
    assert out, name
    return "\n".join(out) + "\n"


def _load(tmp_path, names):
    p = tmp_path / "hindfix.toml"
    p.write_text("".join(_uncomment(n) for n in names))
    return load_config(p)


def test_codex_example_parses(tmp_path):
    a = _load(tmp_path, ["codex"]).agents["codex"]
    # ChatGPT subscription login, copied into the temp HOME; no env credential
    assert a.allow_hosts == ["chatgpt.com", "ab.chatgpt.com", "auth.openai.com"]
    assert a.env == [] and a.inject == []
    assert set(a.home_files) == {".codex/auth.json", ".codex/config.toml"}
    assert all(v.startswith(str(Path.home())) for v in a.home_files.values())
    assert a.price == {"input": 1.0, "cached_input": 0.05, "output": 5.0}
    assert any("@openai/codex@0.177.1" in c for c in a.docker_setup)
    assert "$HINDFIX_PROMPT_FILE" in a.cmd and "codex exec --json" in a.cmd


def test_gemini_example_parses(tmp_path):
    a = _load(tmp_path, ["gemini"]).agents["gemini"]
    assert a.allow_hosts == ["generativelanguage.googleapis.com"]
    assert a.env[0] == "GEMINI_API_KEY" and "GEMINI_API_KEY=" not in " ".join(a.env)
    assert any("@google/gemini-cli" in c for c in a.docker_setup)
    settings = next(c for c in a.docker_setup if "settings.json" in c and "echo" in c)
    json.loads(re.search(r"echo '(.*?)' >", settings).group(1))
    assert "$HINDFIX_PROMPT_FILE" in a.cmd and "--approval-mode yolo" in a.cmd


def test_both_together_and_default_unchanged(tmp_path):
    assert set(_load(tmp_path, ["codex", "gemini"]).agents) == {"codex", "gemini"}
    assert set(load_config(ROOT / "hindfix.toml").agents) == {"claude"}


def test_parse_metrics_codex_jsonl():
    out = "\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 80,
                                             "output_tokens": 20, "reasoning_output_tokens": 5}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
    ])
    assert parse_metrics(out) == {"turns": 2, "tokens": 132, "tokens_in": 110, "tokens_cached": 80, "tokens_out": 22}


def test_parse_metrics_gemini_stream_json():
    out = "\n".join(json.dumps(e) for e in [
        {"type": "init"},
        {"type": "result", "status": "success",
         "stats": {"total_tokens": 500, "input_tokens": 400, "output_tokens": 100,
                   "models": {"gemini-3.1-pro": {"total_tokens": 500}}}},
    ])
    assert parse_metrics(out) == {"tokens": 500, "models": ["gemini-3.1-pro"],
                                  "tokens_in": 400, "tokens_cached": 0, "tokens_out": 100}


def test_parse_metrics_claude_unchanged():
    out = json.dumps({"type": "result", "total_cost_usd": 0.5, "num_turns": 3,
                      "usage": {"input_tokens": 1, "output_tokens": 2}})
    assert parse_metrics(out) == {"cost_usd": 0.5, "turns": 3, "tokens": 3,
                                  "tokens_in": 1, "tokens_cached": 0, "tokens_out": 2}
