"""Summarize one observed session for the lack-sweep "Observe" step.
Usage: python3 -I observe.py <stream.jsonl>  (from `claude -p --output-format stream-json --verbose`).
Read-only: prints every tool call, tool errors, turns, duration, cost and the final answer."""
import json, sys, collections
path = sys.argv[1]
tools = []; texts = []; result = None; init = None
for line in open(path):
    try: e = json.loads(line)
    except Exception: continue
    t = e.get("type")
    if t == "system" and e.get("subtype") == "init": init = e
    if t == "assistant":
        u = e["message"].get("usage", {})
        for c in e["message"].get("content", []):
            if c.get("type") == "tool_use":
                inp = c["input"]
                s = inp.get("command") or inp.get("file_path") or inp.get("skill") or inp.get("pattern") or inp.get("prompt", "")[:80] or json.dumps(inp)[:120]
                tools.append((c["name"], str(s).replace("\n", " ")[:160]))
            elif c.get("type") == "text" and c["text"].strip():
                texts.append(c["text"].strip())
    if t == "user":
        for c in e["message"].get("content", []) if isinstance(e["message"].get("content"), list) else []:
            if c.get("type") == "tool_result" and c.get("is_error"):
                tools.append(("  !ERR", str(c.get("content"))[:200].replace("\n", " ")))
    if t == "result": result = e
print("TOOLS (%d):" % sum(1 for n,_ in tools if not n.startswith("  !")))
for n, s in tools: print(f"  {n}: {s}")
print("\nCOUNTS:", collections.Counter(n for n,_ in tools))
if result:
    print("\nRESULT: turns=%s dur=%.0fs cost=$%.2f" % (result.get("num_turns"), result.get("duration_ms",0)/1000, result.get("total_cost_usd",0)))
    print("usage:", json.dumps(result.get("usage", {}))[:400])
    print("\nFINAL:\n" + str(result.get("result"))[:3000])
else:
    print("\n(no result yet) last text:", texts[-1][:500] if texts else None)
