"""Compile SmolLM2's entire input space before reading any market data."""

import hashlib
import itertools
import json
import math
import shutil
import subprocess
from pathlib import Path

STUDY = "late-trend-smollm"
MODEL = "bartowski/SmolLM2-135M-Instruct-GGUF"
REVISION = "09816acd5d99df7be770d85ea30822623dab342c"
FILENAME = "SmolLM2-135M-Instruct-Q4_K_M.gguf"
SHA256 = "2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d"
POLICY_SHA256 = "5fe5af92a020ba2c267c4779e485024aa21229bf3151f15592d97437cd80e636"
PROMPT = """Price signals (index 30s, index 10s, contract 10s). Is the trend positive?
positive positive positive: Yes
negative negative negative: No
neutral neutral neutral: No
negative positive positive: Yes
positive negative negative: No
{}:"""
LABELS = {1: "positive", 0: "neutral", -1: "negative"}
STATES = tuple(itertools.product(LABELS, repeat=3))
GRAMMAR = 'root ::= " Yes" | " No"'


def describe(state):
    return " ".join(LABELS[x] for x in state)


def compile_votes(model):
    model = model.resolve(strict=True)
    if not model.is_file() or model.stat().st_size != 105454432:
        raise ValueError(f"Expected the pinned {FILENAME}")
    with model.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != SHA256:
            raise ValueError("Unexpected SmolLM2 model SHA-256")
    binary = shutil.which("llama-completion")
    if not binary:
        raise ValueError("Install llama.cpp with llama-completion to regenerate SmolLM2 votes")
    args = [
        binary, "-m", str(model), "-t", "1", "-tb", "1", "-c", "256", "-b", "64", "-ub", "64",
        "-ngl", "0", "--device", "none", "-n", "1", "--offline", "--no-warmup", "--temp", "0",
        "--no-display-prompt", "--no-conversation", "--simple-io", "--grammar", GRAMMAR,
    ]
    # All inputs are constant examples and enumerated labels. No credentials or market
    # records are passed to llama.cpp. Run just one short-lived CPU process at a time.
    env = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "VECLIB_MAXIMUM_THREADS": "1"}
    votes = {}
    for state in STATES:
        key = describe(state)
        try:
            response = subprocess.run(
                [*args, "-p", PROMPT.format(key)], env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"SmolLM2 inference failed ({type(exc).__name__}) for {key}") from None
        answer = response.stdout.strip()
        if answer not in (b"Yes", b"No"):
            raise ValueError(f"Invalid SmolLM2 answer for {key}")
        votes[key] = answer.decode("ascii")
    return votes


def policy(model=None):
    votes = (compile_votes(model) if model is not None else
             json.loads(Path(__file__).with_name("smollm_votes.json").read_text(encoding="utf-8")))
    if (not isinstance(votes, dict) or set(votes) != {describe(s) for s in STATES}
            or any(v not in ("Yes", "No") for v in votes.values())
            or votes["positive positive positive"] != "Yes"
            or votes["negative negative negative"] != "No"
            or votes["neutral neutral neutral"] != "No"):
        raise ValueError("Incomplete or invalid SmolLM2 policy")
    result = dict(repo=MODEL, revision=REVISION, filename=FILENAME, sha256=SHA256,
                  prompt_sha256=hashlib.sha256(PROMPT.encode()).hexdigest(), votes=votes)
    if hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest() != POLICY_SHA256:
        raise ValueError("SmolLM2 policy differs from the frozen experiment. Check the votes and llama.cpp build")
    return result


def features(sample, history, side, start):
    """Use the preceding 30s because Late Trend already selects on the current 30s."""
    end = sample["reference_time"]
    if (sample["issue"] or not sample["book_fresh"] or end is None or end - 60 < start
            or not 1 <= sample["time"] - end <= 5 or side not in ("UP", "DOWN")):
        return None
    try:
        prices = [float(history[t]["close"]) for t in range(end - 60, end + 1)]
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    velocity = sample["contract_cents_s"]
    if (any(not math.isfinite(p) or p <= 0 for p in prices)
            or velocity is None or not math.isfinite(velocity)):
        return None
    sign = 1 if side == "UP" else -1
    moves = prices[30] - prices[0], prices[-1] - prices[-11], velocity
    return tuple(sign * ((x > 0) - (x < 0)) for x in moves)


def classify(votes, state):
    """A tie, including agreement for both opposing directions, abstains."""
    forward = votes[describe(state)]
    reverse = votes[describe(tuple(-x for x in state))]
    return dict(signals=describe(state), forward=forward, reverse=reverse,
                allow=forward == "Yes" and reverse == "No")
