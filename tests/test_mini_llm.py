import subprocess
from types import SimpleNamespace

import pytest

from research import mini_llm
from research.edge_replay import Profile


def test_frozen_policy_exhaustive_and_symmetric(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected inference"))
    profile = Profile(mini_llm.STUDY)
    votes = profile.settings()["smollm"]["votes"]
    assert len(votes) == 27
    allowed = {s for s in mini_llm.STATES if mini_llm.classify(votes, s)["allow"]}
    assert len(allowed) == 7
    assert all(tuple(-x for x in s) not in allowed for s in allowed)
    assert allowed ^ {s for s in mini_llm.STATES if s[2] > 0} == {(0, -1, 1), (-1, -1, 1)}
    assert "smollm" not in Profile().settings()


def test_features_use_prior_window_and_completed_current_history_only():
    sample = dict(reference_time=100, time=101.5, book_fresh=True, issue=None, contract_cents_s=-.1)
    history = {t: {"close": 100} for t in range(40, 102)}
    history[40]["close"] = 99
    history[70]["close"] = 110
    history[90]["close"] = 101
    history[101]["close"] = 500  # forming
    assert mini_llm.features(sample, history, "UP", 40) == (1, -1, -1)
    assert mini_llm.features(sample, history, "DOWN", 40) == (-1, 1, 1)
    assert mini_llm.features(sample, history, "UP", 41) is None
    for changes in (dict(issue="gap"), dict(time=100), dict(time=106), dict(book_fresh=False),
                    dict(contract_cents_s=float("nan")), dict(reference_time=None)):
        assert mini_llm.features({**sample, **changes}, history, "UP", 40) is None
    history[65]["close"] = float("inf")
    assert mini_llm.features(sample, history, "UP", 40) is None
    del history[65]
    assert mini_llm.features(sample, history, "UP", 40) is None


def test_smollm_weights_required_only_for_explicit_rebuild(tmp_path, monkeypatch):
    path = tmp_path / "wrong.gguf"
    path.write_bytes(b"GGUF")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected inference"))
    with pytest.raises(ValueError, match="requires --study"):
        Profile(smollm_model=path)
    with pytest.raises(ValueError, match="pinned"):
        Profile(mini_llm.STUDY, smollm_model=path)
    with path.open("wb") as handle:
        handle.truncate(105454432)
    with pytest.raises(ValueError, match="SHA-256"):
        mini_llm.policy(path)


@pytest.mark.parametrize("mode", ["success", "timeout", "bad_output", "changed", "collapse"])
def test_gguf_compilation_is_offline_bounded_and_pinned(tmp_path, monkeypatch, mode):
    path = tmp_path / "model.gguf"
    with path.open("wb") as handle:
        handle.truncate(105454432)
    monkeypatch.setattr(mini_llm.hashlib, "file_digest", lambda *a: SimpleNamespace(hexdigest=lambda: mini_llm.SHA256))
    monkeypatch.setattr(mini_llm.shutil, "which", lambda name: "/bin/llama-completion")
    monkeypatch.setenv("HF_TOKEN", "fixture-only")
    monkeypatch.setenv("ROUNDLINE_SECRET_KEY", "fixture-only")
    expected = mini_llm.policy()
    seen = []

    def run(args, **kwargs):
        assert kwargs["env"] == {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "VECLIB_MAXIMUM_THREADS": "1"}
        assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["timeout"] == 15 and kwargs["check"]
        assert "--offline" in args and "fixture-only" not in " ".join(args)
        assert args[args.index("-n") + 1] == args[args.index("-t") + 1] == "1"
        assert args[args.index("-ngl") + 1] == "0"
        if mode == "timeout":
            raise subprocess.TimeoutExpired(args, 15)
        if mode == "bad_output":
            return SimpleNamespace(stdout=b"Yes\nNo\n")
        key = args[-1].splitlines()[-1].removesuffix(":")
        seen.append(key)
        answer = expected["votes"][key]
        if mode == "collapse" or (mode == "changed" and key == "positive positive neutral"):
            answer = "Yes"
        return SimpleNamespace(stdout=f" {answer}\n".encode())

    monkeypatch.setattr(subprocess, "run", run)
    if mode == "success":
        assert Profile(mini_llm.STUDY, smollm_model=path).smollm == expected
        assert len(seen) == len(set(seen)) == 27
    else:
        with pytest.raises(ValueError, match="SmolLM2"):
            mini_llm.policy(path)
