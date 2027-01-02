import sys

import pytest

from kon.cli import build_parser, main


def test_prompt_flag_takes_value():
    assert build_parser().parse_args(["-p", "hi"]).prompt == "hi"


def test_bare_prompt_flag_means_stdin():
    assert build_parser().parse_args(["-p"]).prompt == "-"


@pytest.mark.parametrize("provider", ["openai", "openrouter"])
def test_provider_uses_long_form(provider):
    assert build_parser().parse_args(["--provider", provider]).provider == provider


def test_prompt_no_longer_feeds_provider():
    assert build_parser().parse_args(["-p", "x"]).provider is None


def test_option_after_bare_prompt_falls_back_to_stdin():
    args = build_parser().parse_args(["-p", "-m", "x"])
    assert args.prompt == "-"
    assert args.model == "x"


def test_context_window_flag_takes_value():
    assert build_parser().parse_args(["--context-window", "12345"]).context_window == 12345


def test_context_window_defaults_to_none():
    assert build_parser().parse_args([]).context_window is None


def test_context_window_does_not_conflict_with_continue():
    args = build_parser().parse_args(["-c", "--context-window", "1000"])
    assert args.continue_recent is True
    assert args.context_window == 1000


@pytest.mark.parametrize("value", ["0", "-1", "3", "abc"])
def test_context_window_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setattr(sys, "argv", ["kon", "--context-window", value])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


@pytest.mark.parametrize("flag", [["-c"], ["-r", "abc123"]])
def test_resume_flags_rejected_with_prompt(monkeypatch, flag):
    monkeypatch.setattr(sys, "argv", ["kon", "-p", "x", *flag])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("args", "expected_prompt", "expected_model"),
    [
        (["-p", "agent"], "agent", None),
        (["-p"], "piped", None),
        (["-p", "agent", "-m", "list"], "agent", "list"),
        (["-p", "agent", "-m", "get"], "agent", "get"),
    ],
)
def test_headless_dispatch(monkeypatch, args, expected_prompt, expected_model):
    from io import StringIO
    from unittest.mock import AsyncMock

    from kon.headless import resolve_prompt

    run = AsyncMock(return_value=0)
    monkeypatch.setattr("kon.headless.run_headless", run)
    monkeypatch.setattr(sys, "argv", ["kon", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert run.await_args is not None
    kwargs = run.await_args.kwargs
    assert resolve_prompt(kwargs["prompt_arg"], stdin=StringIO("piped")) == expected_prompt
    assert kwargs["model"] == expected_model


@pytest.mark.parametrize(
    ("args", "expected_resume", "expected_model"),
    [
        ([], None, None),
        (["-r", "agent", "-m", "list"], "agent", "list"),
        (["-r", "agent", "-m", "get"], "agent", "get"),
    ],
)
def test_tui_dispatch(monkeypatch, args, expected_resume, expected_model):
    from unittest.mock import Mock

    run = Mock()
    monkeypatch.setattr("kon.ui.launch.run_tui", run)
    monkeypatch.setattr(sys, "argv", ["kon", *args])
    main()
    run.assert_called_once()
    parsed_args = run.call_args.args[0]
    assert parsed_args.prompt is None
    assert parsed_args.resume_session == expected_resume
    assert parsed_args.model == expected_model
