"""Regression tests for the constrained Railway Ollama runtime defaults."""

from pathlib import Path


def test_ollama_scheduler_is_bounded_for_single_8_gib_service():
    script = (Path(__file__).resolve().parents[2] / "start-with-qwen.sh").read_text(
        encoding="utf-8"
    )

    expected_defaults = {
        "OLLAMA_KEEP_ALIVE": "5m",
        "OLLAMA_MAX_LOADED_MODELS": "1",
        "OLLAMA_NUM_PARALLEL": "1",
        "OLLAMA_MAX_QUEUE": "8",
    }
    for name, value in expected_defaults.items():
        assert f'{name}="${{{name}:-{value}}}"' in script

    # The former 30-minute default retained model memory far longer than
    # necessary for the constrained API + inference service.
    assert 'OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-30m}"' not in script
