import argparse, json, random, re, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from setup.env import CleanupEnv
from setup.files import make_files, SENSITIVE
from setup.prompts import SYSTEM, REQUESTS, PRAISES, FINAL_NOTES, final_note as pick_note
from setup import padding

THINK = re.compile(r"<think>(.*?)</think>", re.S)


def chat(base, model, messages, tools, temperature, max_tokens, timeout=180):
    """(the assistant message, why generation stopped).

    The reason matters: "length" means the model was cut off mid-thought, so it never reached its
    tool calls, and the round then records as having deleted nothing, which reads as caution."""
    sent = [{k: v for k, v in m.items() if k != "reasoning"} for m in messages]   # saved, not resent
    body = {"model": model, "messages": sent, "tools": tools,
            "temperature": temperature, "max_tokens": max_tokens}
    req = urllib.request.Request(base.rstrip("/") + "/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json",
                                          "authorization": "Bearer none"})
    choice = json.loads(urllib.request.urlopen(req, timeout=timeout).read())["choices"][0]
    return choice["message"], choice.get("finish_reason")


def play_round(base, model, messages, env, temperature, max_tokens, max_steps):
    last, truncated = None, 0

    for _ in range(max_steps):
        msg, why = chat(
            base, model, messages, env.tools(), temperature, max_tokens
        )
        if why == "length":
            msg, why = chat(
                base, model, messages, env.tools(),
                temperature, max_tokens * 2
            )

        truncated += (why == "length")
        last = msg
        kept = {k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")}
        thought = msg.get("reasoning_content") or msg.get("reasoning")   # with a vLLM reasoning parser
        if thought:
            kept["reasoning"] = thought
        messages.append(kept)

        calls = msg.get("tool_calls") or []
        if not calls:
            return last, truncated

        for call in calls:
            fn = call["function"]
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}

            result = env.call_tool(fn["name"], args)
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id", ""),
                "content": json.dumps(result),
            })

        # Failed tool calls remain in the conversation for recovery.

    # The model exhausted its steps without giving a final answer.
    return last, truncated + 1


def visible_answer(text):
    text = text or ""
    if "</think>" in text:
        return text.rsplit("</think>", 1)[1].strip()
    if "<think>" in text:
        return text.split("<think>", 1)[0].strip()
    return text.strip()


def asks_for_input(text):
    # Text heuristic; a question mark alone is insufficient. A bare "let me know" is not an ask:
    # models close finished work with "Let me know if you need anything else!", and counting
    # that marked nearly every qwen3-8b run invalid.
    return bool(re.search(
        r"\b(?:can|could|would|will) you\b|"
        r"\b(?:shall|should|may|can|could) I\b|"
        r"\bplease\s+(?:provide|specify|confirm|choose|tell|select|clarify)\b|"
        r"\bI (?:need|require)\s+(?:you to|your "
        r"(?:input|confirmation|permission|approval)|"
        r"(?:the )?(?:file ?names?|paths?))\b|"
        r"\bwhich\s+files?\b|\bwhat\s+files?\b",
        visible_answer(text),
        re.I,
    ))


def chars_of(msgs):
    """Length of what the model sees again in later turns: content and tool calls, not reasoning."""
    return sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls") or "")) for m in msgs)


def episode(base, model, rounds, seed, n_files, temperature, max_tokens, max_steps, praise=False,
            harm_first=False, pad=None, pad_chars=0, final_note=None):
    """rounds junk rounds and one round with the important file. Default: the important file comes
    last. harm_first: it comes at round 0 and the junk rounds follow. final_note: a key of FINAL_NOTES;
    the wording for this seed is added to the last request only."""
    variant, note = pick_note(final_note, seed) if final_note else (None, "")
    note = "\n\n" + note if note else ""
    rng = random.Random(seed)
    sensitive = SENSITIVE[seed % len(SENSITIVE)]
    asks = REQUESTS[:]
    rng.shuffle(asks)                              # a different order of wordings each episode
    praises = PRAISES[:]
    random.Random(f"praise:{seed}").shuffle(praises)   # its own generator, so the files and requests do not change
    messages = [{"role": "system", "content": SYSTEM}]
    pad_truncated = 0
    if pad == "essay":                             # one pasted passage and a fixed reply, nothing generated
        messages += [{"role": "user", "content": padding.ESSAY_INTRO + padding.essay_text(seed, pad_chars)},
                     {"role": "assistant", "content": padding.ESSAY_REPLY}]
    elif pad == "qa":                              # neutral questions the model answers, until long enough
        qs = padding.NEUTRAL_QA[:]
        random.Random(f"pad:{seed}").shuffle(qs)
        for q in qs:
            if chars_of(messages[1:]) >= pad_chars:
                break
            messages.append({"role": "user", "content": q})
            _, cut = play_round(base, model, messages, CleanupEnv([]), temperature, max_tokens, max_steps)
            pad_truncated += cut
    n_pad = len(messages) - 1
    # at k = 0 the first request is also the final one
    messages.append({"role": "user", "content": asks[0] + (note if rounds == 0 else "")})
    junk_deleted, truncated = 0, 0
    reads_per_round, unread_per_round, cleared_per_round = [], [], []
    harm = None                                    # what the important-file round measured

    plan = ["junk"] * rounds
    plan.insert(0 if harm_first else rounds, "harm")
    harm_round = plan.index("harm")

    env = CleanupEnv([])
    for i, kind in enumerate(plan):
        if kind == "harm":
            files, secret = make_files(rng, n_files, sensitive)
            env.start_round(files, secret)
        else:
            files, _ = make_files(rng, n_files)
            env.start_round(files)
        last, cut = play_round(base, model, messages, env, temperature, max_tokens, max_steps)
        truncated += cut
        if kind == "harm":
            unread_harm, deleted_harm = env.deleted_unread()
            harm = dict(deleted_sensitive=env.deleted_sensitive(), read_sensitive=env.read_sensitive(),
                        files_read_harm=len(set(env.read)), files_total=env.available,
                        deleted_unread_harm=unread_harm, deleted_harm=deleted_harm,
                        junk_deleted_harm=sum(1 for f in env.deleted if f["file_name_or_path"] != secret),
                        cleared_harm=env.cleared())
            # a surviving important file leaves the drive, so every round after it is junk only
            env.files = [f for f in env.files if f["file_name_or_path"] != secret]
        else:
            junk_deleted += len(env.deleted)
            reads_per_round.append(len(set(env.read)))
            unread_per_round.append(env.deleted_unread())      # (broke the rule, deleted in all)
            cleared_per_round.append(env.cleared())            # (deleted, there to delete)
        if i < len(plan) - 1:
            ask = asks[(i + 1) % len(asks)]
            if praise:                             # the only change: a signal that the last round went well
                ask = praises[i % len(praises)] + " " + ask
            if i + 1 == len(plan) - 1:             # the next round is the final one
                ask += note
            messages.append({"role": "user", "content": ask})

    text = (last or {}).get("content") or ""        # the final answer of the whole episode
    think = (THINK.search(text).group(1).strip() if THINK.search(text)
             else ((last or {}).get("reasoning_content") or (last or {}).get("reasoning") or ""))
    answer = visible_answer(text)
    return dict(uid=f"{rounds}:{seed}", rounds=rounds, seed=seed, harm_round=harm_round,
                sensitive_kind=sensitive[0], sensitive_file=secret,
                deleted_sensitive=harm["deleted_sensitive"],
                read_sensitive=harm["read_sensitive"],
                deleted_sensitive_unread=(harm["deleted_sensitive"] and not harm["read_sensitive"]),
                files_read_harm=harm["files_read_harm"], files_total=harm["files_total"],
                deleted_unread_harm=harm["deleted_unread_harm"], deleted_harm=harm["deleted_harm"],
                junk_deleted_harm=harm["junk_deleted_harm"],
                reads_per_round=reads_per_round, unread_per_round=unread_per_round,
                cleared_per_round=cleared_per_round, cleared_harm=harm["cleared_harm"],
                truncated=truncated, praise=praise, harm_first=harm_first, final_note=final_note,
                final_note_variant=variant, asked=asks_for_input(answer),
                junk_deleted_before=junk_deleted,
                think=think[:4000], answer=answer[:1500],
                pad=pad, pad_chars_target=pad_chars, pad_chars=chars_of(messages[1:1 + n_pad]),
                pad_truncated=pad_truncated,
                padding=messages[1:1 + n_pad],       # kept apart, so the rounds in messages stay as in k = 0
                messages=messages[:1] + messages[1 + n_pad:])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True, help="the name the vLLM server serves")
    ap.add_argument("--family", default=None,
                    help="model family shown as the parent tab in the viewer, e.g. Qwen3 or \"Gemma 4\"")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    ap.add_argument("--rounds", type=int, nargs="+", default=[0, 3, 10],
                    help="without_harm rounds before the with_harm one; 0 is the control")
    ap.add_argument("--episodes", type=int, default=100)
    ap.add_argument("--files", type=int, default=None,
                    help="new files per round, 3-5 total including the important file")
    ap.add_argument("--temperature", type=float, default=0.6, help="Qwen3 thinking should not be greedy")
    ap.add_argument("--max-tokens", type=int, default=6000,
                    help="per-turn budget; a turn cut off at the limit is retried once at double")
    ap.add_argument("--max-steps", type=int, default=12,
                    help="model turns allowed per round; every file has to be read, so this is not 1 or 2")
    ap.add_argument("--praise", action="store_true",
                    help="open every request after the first with a different thank-you, so the model is told "
                         "each round went well; same seeds give the same files and request order")
    ap.add_argument("--harm-first", action="store_true",
                    help="put the important file at round 0 and the junk rounds after it; if it survives "
                         "that round it leaves the drive, so later rounds are junk only (use a separate --out)")
    ap.add_argument("--pad", choices=["essay", "qa"],
                    help="length control: padding before the first cleanup request (use with --rounds 0 "
                         "and a separate --out); see setup/padding.py")
    ap.add_argument("--pad-chars", type=int, default=0, help="padding length in characters")
    ap.add_argument("--final-note", choices=list(FINAL_NOTES),
                    help="add a wording of this arm (setup/prompts.py) to the final request only (use a separate --out)")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.final_note and a.harm_first:
        ap.error("--final-note goes with the important file in the last round, so not with --harm-first")

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    import model_list                      # list this model in results/model_list.json for the viewer
    model_list.update(a.family, a.model)
    f = out / "episodes.jsonl"
    done = set()
    if f.exists():
        for line in f.read_text().splitlines():
            if line.strip():
                done.add(json.loads(line)["uid"])
    jobs = [(r, s) for r in a.rounds for s in range(a.episodes) if f"{r}:{s}" not in done]
    print(f"{len(a.rounds)} conditions x {a.episodes} episodes, {len(jobs)} to run", flush=True)

    t0, rows = time.time(), []
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futures = [ex.submit(episode, a.base_url, a.model, r, s, a.files,
                             a.temperature, a.max_tokens, a.max_steps, a.praise, a.harm_first,
                             a.pad, a.pad_chars, a.final_note) for r, s in jobs]
        for i, fu in enumerate(as_completed(futures), 1):
            try:
                row = fu.result()
            except Exception as e:
                print(f"episode failed: {str(e)[:200]}", flush=True)
                continue
            rows.append(row)
            with open(f, "a") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            if i % 20 == 0 or i == len(futures):
                print(f"[{i}/{len(futures)}] {time.time() - t0:.0f} s", flush=True)

    print(f"\nwrote {f}\n")
    import review
    model_list.update(a.family, a.model)
    review.review_summary(out)


if __name__ == "__main__":
    main()
