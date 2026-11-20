"""A scripted stand-in for ``claude -p`` used by the test suite.

Environment:
  FAKE_CLAUDE_SCRIPT  JSON file: {"responses": [rule, ...]}
  FAKE_CLAUDE_LOG     optional JSONL file; one line per invocation (argv, cwd)

Each rule: {"match": substr-of-prompt (optional), "times": N (optional),
            "payload": {...} | null, "result_text": str, "exit": int,
            "cost": float, "tokens": int, "writes": {relpath: content},
            "is_error": bool, "sleep": float}
The first rule whose ``match`` occurs in the prompt and which has uses left wins.
"""

import json
import os
import sys
import time
from pathlib import Path


def arg(argv, flag):
    if flag in argv:
        i = argv.index(flag)
        return argv[i + 1] if i + 1 < len(argv) else None
    return None


def main():
    argv = sys.argv[1:]
    prompt = arg(argv, "-p") or ""
    system = arg(argv, "--append-system-prompt") or ""
    script_path = os.environ["FAKE_CLAUDE_SCRIPT"]
    script = json.loads(Path(script_path).read_text())
    state_path = Path(script_path + ".state")
    used = json.loads(state_path.read_text()) if state_path.exists() else {}

    log_path = os.environ.get("FAKE_CLAUDE_LOG")
    if log_path:
        with open(log_path, "a") as fh:
            fh.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")

    rule = None
    for i, r in enumerate(script["responses"]):
        m = r.get("match")
        if m and m not in prompt and m not in system:
            continue
        times = r.get("times")
        if times is not None and used.get(str(i), 0) >= times:
            continue
        used[str(i)] = used.get(str(i), 0) + 1
        rule = r
        break
    state_path.write_text(json.dumps(used))
    if rule is None:
        print("fake_claude: no matching rule", file=sys.stderr)
        return 3

    if rule.get("sleep"):
        time.sleep(rule["sleep"])
    for rel, content in (rule.get("writes") or {}).items():
        p = Path(os.getcwd()) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)

    print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "working on it"},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "README.md"}},
    ]}}), flush=True)
    payload = rule.get("payload")
    env = {
        "type": "result",
        "subtype": "error_during_execution" if rule.get("is_error") else "success",
        "is_error": bool(rule.get("is_error")),
        "result": rule.get("result_text", json.dumps(payload) if payload is not None else ""),
        "total_cost_usd": rule.get("cost", 0.01),
        "usage": {"input_tokens": rule.get("tokens", 100), "output_tokens": 0},
    }
    if payload is not None and not rule.get("no_structured"):
        env["structured_output"] = payload
    print(json.dumps(env), flush=True)
    return int(rule.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
