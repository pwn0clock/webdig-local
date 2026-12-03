"""webdig: local web research from the command line. Plain text by default, --json everywhere."""
from __future__ import annotations
import argparse, json, os, shutil, sys, time
from . import __version__, config, engines, ops, store, workflow, brief, protocol, llm, browser, synthesis

def _out(args, data, text: str) -> None:
    print(json.dumps(data, indent=2, default=str) if args.json else text)

def _model(args) -> dict:
    return {"command": getattr(args, "model_cmd", "") or "", "model": getattr(args, "model_name", "") or "",
            "base_url": getattr(args, "model_url", "") or "",
            "kind": "openai_compat" if getattr(args, "model_name", "") else ""}

def cmd_research(args) -> None:
    mode = args.cmd
    use_model = bool(args.model or args.model_cmd or args.model_name or args.plan_model)
    rid = workflow.start(args.question, mode, args.budget, args.alt, args.langs.split(",") if args.langs else None,
                         args.claim, args.engines.split(",") if args.engines else None, use_model, _model(args), args.query,
                         plan_only=args.plan_model and not args.model)
    prog = (lambda s: print(s, file=sys.stderr)) if not args.quiet else None
    if prog:
        st = store.run(rid)["state"]
        prog(f"run {rid} · {mode} · planner: {st['planner']} · general: {st['route']['general'][:3]} · specialist: {st['route']['specialist']}")
    workflow.advance(rid, progress=prog)
    _finish(args, rid)

def _finish(args, rid: str) -> None:
    saved = store.run(rid)
    if saved["mode"] == "guide":
        from . import guide
        return _out(args, saved["state"]["guide"], guide.render(saved["state"]["guide"]))
    if saved["mode"] == "dig":
        from . import dig
        data = saved["state"].get("dig")
        return _out(args, data, dig.render(data) if data else "Dig run has not saved a report yet.")
    if saved["mode"] == "discover":
        from . import discovery
        b = saved["state"]["coverage"]
        text = discovery.render(b)
        if getattr(args, "with_answer", False):
            b["answer"] = synthesis.answer(rid, _model(args))
            text += "\n" + synthesis.render_md(b["answer"])
        if args.out:
            from pathlib import Path
            Path(args.out).write_text(json.dumps(b, indent=2) if args.out.endswith(".json") else text, encoding="utf8")
        _out(args, b, text)
        return
    b = brief.build(rid)
    answer_md = ""
    if getattr(args, "with_answer", False):
        b["answer"] = synthesis.answer(rid, _model(args))
        answer_md = synthesis.render_md(b["answer"]) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf8") as f:
            f.write(json.dumps(b, indent=2) if args.out.endswith(".json") else answer_md + brief.render_md(b))
        print(f"brief written to {args.out}", file=sys.stderr)
    fmt = getattr(args, "format", "text")
    _out(args, b, answer_md + (brief.render_md(b) if fmt == "md" else brief.render_text(b)))

def cmd_resume(args) -> None:
    progress = (lambda s: print(s, file=sys.stderr)) if not args.quiet else None
    mode = store.run(args.run)["mode"]
    if mode == "discover":
        return _finish(args, args.run)
    if mode == "agent":
        if not llm.available():
            raise ValueError("configure a local model or use drive --run with a model override")
        protocol.drive(args.run, budget=args.budget, progress=progress)
    else:
        workflow.advance(args.run, args.budget, progress=progress)
    _finish(args, args.run)

def cmd_brief(args) -> None:
    _finish(args, args.run)

def cmd_answer(args) -> None:
    data = synthesis.answer(args.run, _model(args))
    rendered = synthesis.render_md(data)
    if args.out:
        with open(args.out, "w", encoding="utf8") as f:
            f.write(json.dumps(data, indent=2) if args.out.endswith(".json") else rendered)
    _out(args, data, rendered)
    if data.get("model_error"):
        sys.exit(1)

def cmd_discover(args):
    from . import discovery
    optional = [name for name in ("archive_today",) if getattr(args, name)]
    report = discovery.discover(args.query, budget=args.budget, max_actions=args.max_actions, limit=args.n,
                                alt=args.alt or [], packages=args.package or [], academic=args.academic, optional=optional)
    _out(args, report, discovery.render(report))


def cmd_guide(args) -> None:
    from . import guide
    report = guide.run(args.question, budget=args.budget, max_read=args.max_read, limit=args.n, topic=args.topic or "",
                       phone=not args.no_phone, use_model=args.plan_model, model=_model(args), extra_queries=tuple(args.query or ()), rid=args.run,
                       progress=None if args.json else lambda m: print("..", m, file=sys.stderr, flush=True))
    text = guide.render(report)
    if args.out:
        with open(args.out, "w", encoding="utf8") as f:
            f.write(json.dumps(report, indent=2) if args.out.endswith(".json") else text)
    _out(args, report, text)


def cmd_dig(args) -> None:
    from . import dig
    p = dig.preset(args.mode, args.budget, args.max_pages, args.depth, args.phone_pages)
    report = dig.run(args.question, budget=p["minutes"] * 60, max_pages=p["pages"], max_depth=p["depth"], topic=args.topic or "",
                     phone=not args.no_phone, phone_pages=p["phone_pages"], use_model=args.plan_model, model=_model(args),
                     extra_queries=tuple(args.query or ()), rid=args.run, use_judge=False if args.no_judge else None,
                     progress=None if args.json else lambda m: print("..", m, file=sys.stderr, flush=True))
    text = dig.render(report)
    if args.out:
        with open(args.out, "w", encoding="utf8") as f:
            f.write(json.dumps(report, indent=2) if args.out.endswith(".json") else text)
    _out(args, report, text)


def cmd_phone(args) -> None:
    from . import android
    if args.action == "status":
        d = android.status()
        return _out(args, d, "\n".join(f"{k}: {v}" for k, v in d.items()))
    if not args.query:
        raise ValueError("phone search needs a query")
    d = ops.phone_search(args.query, max(1, min(args.n, 10)), args.run)
    _out(args, d, android.render(d))
    if d["outcome"] not in ("ok", "empty"):
        sys.exit(2)


def cmd_export(args) -> None:
    from . import export
    text = export.bibliography(args.run, args.bib_format)
    if args.out:
        with open(args.out, "w", encoding="utf8") as f:
            f.write(text)
    _out(args, {"format": args.bib_format, "entries": len(export.entries(args.run)), "text": text}, text or "No opened documents in this run.")


def cmd_search(args) -> None:
    d = ops.search(args.query, args.engines.split(",") if args.engines else None, args.n, args.run)
    _out(args, d, ops.search_text(d))

def cmd_x_search(args) -> None:
    from . import x_search
    report = x_search.search(args.query, variants=args.alt, pages=args.pages, limit=args.n, budget_seconds=args.budget, phone=args.phone)
    _out(args, report, x_search.render(report))

def cmd_x_open(args) -> None:
    from . import android
    result = android.open_x_search(args.query)
    _out(args, result, result["detail"])
    if result["outcome"] != "opened":
        sys.exit(2)

def cmd_open(args) -> None:
    d = ops.open_(args.url, args.run, args.query or "", record=bool(args.run), transport="browser" if args.chrome else "auto")
    _out(args, d, ops.open_text(d))

def cmd_find(args) -> None:
    d = ops.find(args.doc, args.query, args.n)
    _out(args, d, ops.find_text(d))

def cmd_read(args) -> None:
    d = ops.read(args.doc, args.start, args.count, args.page, args.section, args.start_char)
    _out(args, d, ops.read_text(d))

def cmd_refs(args) -> None:
    d = ops.refs(args.doc, args.query or "")
    _out(args, d, ops.refs_text(d))

def cmd_cited_by(args) -> None:
    d = ops.cited_by(args.doc)
    _out(args, d, ops.search_text(d))

def cmd_new(args) -> None:
    rid = store.new_run(args.question, "agent", 0)
    for c in args.claim or []:
        store.add_claim(rid, c)
    _out(args, {"run": rid}, rid)

def cmd_claim(args) -> None:
    n = store.add_claim(args.run, args.text)
    _out(args, {"claim": n}, f"claim {n} added")

def cmd_evidence(args) -> None:
    d = ops.evidence_add(args.run, args.claim, args.doc, args.block, args.stance, args.note or "")
    _out(args, d, f"recorded: claim {d['claim']} {d['stance']} at {d['locator']}: \"{d['quote'][:160]}\"")

def cmd_act(args) -> None:
    obs = protocol.act(args.run, args.line)
    _out(args, {"observation": obs}, obs)

def cmd_protocol(args) -> None:
    _out(args, {"protocol": protocol.PROTOCOL}, protocol.PROTOCOL)

def cmd_drive(args) -> None:
    m = _model(args)
    if not llm.available(m):
        sys.exit("drive needs a model: --model-cmd '<program>' or --model-name <name> [--model-url <local /v1 url>], or [model] in config.toml")
    if not args.run and not args.question:
        raise ValueError("provide a question or --run")
    rid = args.run or store.new_run(args.question, "agent", args.budget)
    if not args.run:
        store.add_claim(rid, args.question)
    stop = protocol.drive(rid, m, args.steps, args.budget, (lambda s: print(s, file=sys.stderr)) if not args.quiet else None)
    print(f"run {rid} stopped: {stop}", file=sys.stderr)
    _finish(args, rid)

def cmd_runs(args) -> None:
    rs = store.runs()
    _out(args, rs, "\n".join(f"{r['id']}  {r['mode']:5s} {r['status']:8s} {r['spent']:6.0f}s  {r['question'][:70]}" for r in rs) or "(no runs)")

def cmd_log(args) -> None:
    ev = store.events(args.run)
    t0 = ev[0]["t"] if ev else 0
    _out(args, ev, "\n".join(f"{e['t'] - t0:7.1f}s {e['kind']:10s} " + " ".join(f"{k}={str(v)[:70]}" for k, v in e.items() if k not in ("t", "kind") and v not in ("", [], None)) for e in ev))

def cmd_status(args) -> None:
    d = ops.status(args.run)
    _out(args, d, "\n".join(f"{k}: {v}" for k, v in d.items()))

def cmd_engines(args) -> None:
    reg = engines.registry()
    rows = [{"name": e.name, "kind": e.kind, "transport": e.transport, "url": e.url, "note": e.note} for e in reg.values()]
    _out(args, rows, "\n".join(f"{r['name']:18s} {r['kind']:10s} {r['transport']:7s} {r['note']}" for r in rows))

def cmd_doctor(args) -> None:
    cfg = config.load()
    rep: dict = {"version": __version__, "home": str(config.home()), "config": cfg["_path"], "python": sys.version.split()[0]}
    keys = [k for k in os.environ if any(s in k.upper() for s in ("BRAVE", "TAVILY", "EXA_", "SERP", "FIRECRAWL", "JINA", "BING_", "GOOGLE_API", "SEARCH_API"))]
    rep["search_api_keys_in_env"] = keys
    rep["search_api_keys_used"] = "none: webdig never reads them"
    for mod in ("pypdfium2", "pdfplumber", "playwright"):
        try:
            __import__(mod)
            rep[mod] = "ok"
        except ImportError:
            rep[mod] = "missing" + (" (required)" if mod == "pypdfium2" else " (optional)")
    from . import android
    phone = android.status()
    rep["phone_search"] = ("ready" if phone["state"] == "ready" else f"{phone['state']}: {phone['detail']}") + (
        "" if phone["enabled"] else " (optional; disabled in config)")
    rep["tesseract"] = "ok" if shutil.which("tesseract") else "missing (optional, for scanned PDFs)"
    model = llm.settings()
    rep["model"] = f"{model['kind']}: {model['model']}" if model["model"] else model["kind"]
    rep["model_endpoint"] = llm.probe()
    from . import routes
    rep["searxng"] = routes.local_search_status()
    rep["browser_executable"] = browser.executable() or "Playwright-managed Chromium"
    if browser.available():
        try:
            t = time.time()
            status, _, html = browser.render("data:text/html,<p id=x></p><script>document.getElementById('x').textContent='js-ok'</script>")
            rep["browser"] = f"ok ({time.time() - t:.1f}s, JavaScript {'ran' if 'js-ok' in html else 'did NOT run'})"
        except Exception as e:
            rep["browser"] = f"FAILED: {type(e).__name__}: {str(e)[:160]}"
    else:
        rep["browser"] = "not available (pip install playwright && playwright install chromium)"
    if args.live:
        probes = []
        for name, e in engines.registry().items():
            if args.engines and name not in args.engines.split(","):
                continue
            r = engines.search(name, args.query, 10)
            probes.append({**engines.diagnostics(r), "kind": e.kind, "seconds": r["elapsed"], "first": r["hits"][0].url if r["hits"] else ""})
            print(f"  {name:18s} {len(r['hits']):2d} hits  {r['tier']:13s} {r['via']:7s} {r['elapsed']:5.1f}s  {r['error']}", file=sys.stderr)
        rep["engines"] = probes
        good = [p["engine"] for p in probes if p["hits"] >= 3 and engines.registry()[p["engine"]].kind == "general"]
        rep["suggested_general_order"] = good
        if args.write and good:
            path = cfg["_path"]
            txt = open(path, encoding="utf8").read() if os.path.exists(path) else ""
            if "[discovery]" not in txt:
                with open(path, "a", encoding="utf8") as f:
                    f.write(f"\n[discovery]\ngeneral = {json.dumps(good)}\n")
                rep["config_written"] = path
            else:
                rep["config_written"] = f"not written: {path} already has a [discovery] table; set general = {json.dumps(good)}"
    browser.close()
    _out(args, rep, "\n".join(f"{k}: {v}" for k, v in rep.items() if k != "engines"))

def cmd_mcp(args) -> None:
    from . import mcp_server
    if args.profile:
        os.environ["WEBDIG_MCP_PROFILE"] = args.profile
    mcp_server.serve()

def cmd_bench(args) -> None:
    from . import bench
    bench.main(args)

def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="webdig", description="Local, model-agnostic web research. No search API keys.")
    p.add_argument("--version", action="version", version=__version__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    common.add_argument("--quiet", action="store_true", help="no progress on stderr")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_, *arguments):
        sp = sub.add_parser(name, parents=[common], help=help_)
        for a in arguments:
            sp.add_argument(*a[0], **a[1])
        sp.set_defaults(fn=fn)
        return sp
    A = lambda *n, **k: (n, k)
    model_args = [A("--model", action="store_true", help="use the model from config.toml for planning and stance"),
                  A("--model-cmd", help="program that reads a prompt on stdin and prints text"),
                  A("--model-name", help="model on a local OpenAI-compatible server"), A("--model-url", help="its /v1 base URL")]
    out_args = [A("--out", help="also write the brief to this file (.md or .json)"), A("--format", choices=["text", "md"], default="text")]
    with_answer = A("--answer", dest="with_answer", action="store_true", help="append a checked answer from the local model")
    for mode, h in (("quick", "fast scan: a few searches, read the best sources"), ("deep", "deep investigation: claims, citation chasing, counter-evidence")):
        add(mode, cmd_research, h, A("question"), A("--budget", type=float, help="seconds"), A("--engines", help="comma list; restrict sources"),
            A("--claim", action="append", help="explicit claim to check (repeatable)"), A("--alt", action="append", help="alternate terminology (repeatable)"),
            A("--query", action="append", help="extra search query (repeatable)"), A("--langs", help="comma list of language codes"),
            A("--plan-model", action="store_true", help="use the local model to plan follow-up searches"),
            with_answer, *model_args, *out_args)
    add("resume", cmd_resume, "continue a stopped run", A("run"), A("--budget", type=float, default=300), *out_args)
    add("brief", cmd_brief, "print the evidence brief of a run", A("run"), *out_args)
    add("answer", cmd_answer, "write a local-model answer with checked citations", A("run"), *model_args,
        A("--out", help="also write the answer to this file (.md or .json)"))
    add("discover", cmd_discover, "search independent routes and report coverage",
        A("query"), A("--budget", type=float, default=90, help="elapsed seconds"),
        A("--max-actions", type=int, default=120, help="route calls and page opens"),
        A("-n", type=int, default=4, help="results followed per route and query"),
        A("--alt", action="append", help="alternate terminology"), A("--package", action="append", help="exact PyPI name"),
        A("--academic", action="store_true", help="include scholarly sources for an academic query"),
        A("--marginalia", action="store_true", help="accepted for compatibility; Marginalia is now a default route"),
        A("--archive-today", action="store_true"))
    add("guide", cmd_guide, "find, read and compare resources for a plain-language request; no model needed",
        A("question"), A("--budget", type=float, default=420, help="elapsed seconds"), A("--max-read", type=int, default=36),
        A("-n", type=int, default=8, help="results kept per route and query"), A("--topic", help="override the detected topic"),
        A("--query", action="append", help="extra search query (repeatable)"), A("--no-phone", action="store_true"),
        A("--plan-model", action="store_true", help="also ask the configured local model for extra queries"),
        A("--run", help=argparse.SUPPRESS),
        A("--model-cmd"), A("--model-name"), A("--model-url"), A("--out", help="also write the report (.md or .json)"))
    add("dig", cmd_dig, "research a request: search, read, follow relevant links and write a brief; a configured model judges pages, none is needed",
        A("question"), A("--mode", choices=["quick", "normal", "deep", "max"], default="normal",
                         help="quick: 3 min lookup; normal: 12 min (default); deep: 60 min; max: 3 hours, widest and deepest"),
        A("--budget", type=float, help="minutes, instead of the mode's"), A("--max-pages", type=int, help="instead of the mode's"),
        A("--depth", type=int, help="how many links away from a search result to follow, instead of the mode's"),
        A("--phone-pages", type=int, help="Google result pages loaded per phone search, instead of the mode's"),
        A("--topic", help="override the detected topic"), A("--query", action="append", help="extra search query (repeatable)"),
        A("--no-phone", action="store_true"), A("--plan-model", action="store_true", help="also ask the model for extra queries"),
        A("--no-judge", action="store_true", help="do not let the configured model judge pages; relevance by wording only"),
        A("--run", help=argparse.SUPPRESS),
        A("--model-cmd"), A("--model-name"), A("--model-url"), A("--out", help="also write the report (.md or .json)"))
    add("phone", cmd_phone, "search Google in the Google app on the USB phone, or show its status",
        A("action", choices=["status", "search"]), A("query", nargs="?"), A("-n", type=int, default=10), A("--run"))
    add("export", cmd_export, "bibliography of the documents a run opened", A("run"),
        A("--format", dest="bib_format", choices=["bibtex", "ris"], default="bibtex"), A("--out", help="write to this file"))
    add("search", cmd_search, "search one or more sources", A("query"), A("--engines"), A("-n", type=int, default=10), A("--run"))
    add("x-search", cmd_x_search, "find public X (Twitter) leads in the Android Google app", A("query"),
        A("--alt", action="append", help="alternate search phrase (repeatable)"),
        A("--pages", type=int, default=6, help="Google result pages per phrase and domain"),
        A("--phone", action="store_true", help="allow the Google app on the configured USB phone"),
        A("--budget", type=int, default=180, help="total elapsed seconds"), A("-n", type=int, default=60))
    add("x-open", cmd_x_open, "open one search in X on the configured USB phone", A("query"))
    add("open", cmd_open, "fetch and extract a URL (HTML or PDF)", A("url"), A("--query"), A("--run"),
        A("--chrome", action="store_true", help="render a public HTML page in isolated Chrome"))
    add("find", cmd_find, "find passages in an opened document", A("doc"), A("query"), A("-n", type=int, default=5))
    add("read", cmd_read, "read blocks of an opened document", A("doc"), A("--start", type=int, default=None), A("--count", type=int, default=12),
        A("--page", type=int, default=0), A("--section", default=""),
        A("--start-char", type=int, default=0, help="character offset from a read continuation"))
    add("refs", cmd_refs, "backward citations of an opened document", A("doc"), A("--query"))
    add("cited-by", cmd_cited_by, "forward citations of an opened document", A("doc"))
    add("new", cmd_new, "create an empty run for an agent-driven investigation", A("question"), A("--claim", action="append"))
    add("claim", cmd_claim, "add a claim to a run", A("run"), A("text"))
    add("evidence", cmd_evidence, "record a passage as evidence", A("run"), A("--claim", type=int, required=True), A("--doc", required=True),
        A("--block", type=int, required=True), A("--stance", default="supports", choices=["supports", "challenges", "context"]), A("--note"))
    add("act", cmd_act, "execute one text-protocol action line (for models without tool calling)", A("run"), A("line"))
    add("protocol", cmd_protocol, "print the text protocol to paste into any model's prompt")
    add("drive", cmd_drive, "let a text-only model drive the research through the text protocol", A("question", nargs="?"), A("--run"),
        A("--steps", type=int, default=20), A("--budget", type=float, default=600), with_answer, *model_args, *out_args)
    add("runs", cmd_runs, "list runs")
    add("log", cmd_log, "show the research log of a run", A("run"))
    add("status", cmd_status, "progress of a run", A("run"))
    add("engines", cmd_engines, "list sources")
    add("doctor", cmd_doctor, "check the installation; --live probes every source from this network", A("--live", action="store_true"),
        A("--engines"), A("--query", default="climate sensitivity estimate"), A("--write", action="store_true", help="save the working general engines to config"))
    add("mcp", cmd_mcp, "run the local MCP server on stdio",
        A("--profile", choices=["full", "core"], help="core: eight tools with short descriptions and bounded output, for small local models"))
    add("bench", cmd_bench, "run the benchmark: baseline vs quick vs deep on questions with withheld gold sources",
        A("--questions", default=""), A("--paths", default="baseline,quick,deep"), A("--budget", type=float, default=240),
        A("--plan-model", action="store_true", help="use the local model to plan the research path"),
        A("--engines", help="restrict sources"), A("--out", default="bench-results"))
    args = p.parse_args(argv)
    try:
        args.fn(args)
    except (KeyError, ValueError, llm.ModelError) as e:
        sys.exit(f"error: {e}")
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except Exception:
            pass
    finally:
        browser.close()

if __name__ == "__main__":
    main()
