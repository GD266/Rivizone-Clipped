"""Models on this machine (Ollama, LM Studio) that think before answering: thinking is switched off, the answer gets
room, written-out thinking is taken off, and an empty answer says why. Also: the downloader retries a locked file
on Windows. Runs against the code directly, with its own empty data folder; nothing is contacted."""
import os, sys, tempfile
os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-local-models-")
os.environ.update(DATABASE_URL="", PEAKCUT_AI_PROVIDER="ollama", PEAKCUT_AI_MODELS="qwen3.5:9b",
                  PEAKCUT_AI_BASE_URL="http://127.0.0.1:9/v1", PEAKCUT_AI_KEY="")
sys.path.insert(0, ".")
from unittest.mock import patch

from studio import ai, media

fails = []


def check(n, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"   got {got!r}")); ok or fails.append(n)


class R:
    def __init__(s, code, data):
        s.status_code, s._d, s.text = code, data, ""

    def json(s):
        return s._d


def answer(content, finish="stop"):
    return R(200, {"choices": [{"message": {"content": content}, "finish_reason": finish}],
                   "usage": {"prompt_tokens": 100, "completion_tokens": 1024}})


sent = []
SCHEMA = {"type": "ARRAY", "items": {"type": "STRING"}}

# ---- thinking is switched off and the answer gets room
with patch.object(ai.httpx, "post", side_effect=lambda url, json=None, **k: sent.append(json) or answer('["ok"]')):
    out, a, b = ai.call("qwen3.5:9b", "say ok", SCHEMA)
check("the answer is read", out, ["ok"])
check("thinking is switched off", (sent[0].get("reasoning_effort"), sent[0].get("think")), ("none", False))
check("the answer gets plenty of room", sent[0].get("max_tokens"), ai.LOCAL_ANSWER_TOKENS)

# ---- a server that refuses those settings is asked again without them
sent.clear()
replies = [R(400, {}), R(400, {}), answer('["ok"]')]
with patch.object(ai.httpx, "post", side_effect=lambda url, json=None, **k: sent.append(json) or replies.pop(0)):
    out, a, b = ai.call("qwen3.5:9b", "say ok", SCHEMA)
check("refused settings are dropped and it still answers", (out, "think" in sent[-1]), (["ok"], False))

# ---- written-out thinking is taken off before the JSON is read
with patch.object(ai.httpx, "post", return_value=answer('<think>maybe ["no"] ...</think>\n["yes"]')):
    out, a, b = ai.call("qwen3.5:9b", "say yes", SCHEMA)
check("thinking written before the answer is ignored", out, ["yes"])

# ---- an empty answer says why
with patch.object(ai.httpx, "post", return_value=answer("", finish="length")):
    try:
        ai.call("qwen3.5:9b", "x", SCHEMA); said = ""
    except ai.Unreadable as e:
        said, toks = str(e), (e.sent, e.wrote)
check("an answer cut off by its length says the model ran out of room", "ran out of room" in said, True)
check("...and keeps the tokens it used", toks, (100, 1024))

# ---- other services are asked exactly as before
os.environ["PEAKCUT_AI_PROVIDER"] = "openai"
sent.clear()
with patch.object(ai, "provider", return_value="openai"), \
        patch.object(ai.httpx, "post", side_effect=lambda url, json=None, **k: sent.append(json) or answer('["ok"]')):
    ai.call("gpt-x", "say ok", SCHEMA)
check("services in the cloud get no thinking settings", ("think" in sent[0], "max_tokens" in sent[0]), (False, False))

# ---- the downloader waits for a file Windows has locked for a moment
with media._ydl({}) as y:
    check("downloads retry a locked file", y.params.get("file_access_retries"), 10)

print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
