"""Command line: login, chats, sync, status, verify, resummarize, notion-setup, serve."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys

from .config import load_config


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


async def _login(cfg) -> None:
    from .sources.telegram import interactive_login

    if not cfg.secrets.tg_api_id or not cfg.secrets.tg_api_hash:
        sys.exit("Set TG_API_ID and TG_API_HASH in .env first (https://my.telegram.org)")
    name = await interactive_login(cfg.secrets.tg_api_id, cfg.secrets.tg_api_hash, cfg.session_path)
    print(f"Logged in as {name}. Session saved to {cfg.session_path} (keep it secret, it is git-ignored).")


async def _chats(cfg, show_all: bool, synced_only: bool = False) -> None:
    from .app import build_engine

    engine = build_engine(cfg, with_llm=False, with_sinks=False)
    try:
        chats = await engine.all_chats()
        sel = {c.chat_id for c in engine.selected(chats)}
        print(f"{'synced':6}  {'type':7}  {'chat_id':>16}  title")
        for c in chats:
            if c.chat_id in sel or (not synced_only and (show_all or c.type != "channel")):
                print(f"{'yes' if c.chat_id in sel else '':6}  {c.type:7}  {c.chat_id:>16}  {c.title}"
                      + (f"  (@{c.username})" if c.username else ""))
        print(f"\n{len(sel)} of {len(chats)} chats selected for sync (chats.include in config.yaml)")
    finally:
        await engine.source.close()


async def _sync(cfg, only, phases) -> int:
    from .app import build_engine

    engine = build_engine(cfg)
    try:
        report = await engine.run(trigger="cli", only=only or None, phases=tuple(phases))
    finally:
        await engine.source.close()
    _print(report.as_dict())
    t, s = report.totals(), report.summaries
    print(f"\nRESULT: {report.status} | fetched {t['fetched']}, new {t['inserted']}, edited {t['updated']}, "
          f"already stored {t['duplicates']} | summaries: {s['summarized']} written, {s['unchanged']} unchanged, "
          f"{s['llm_calls']} LLM calls | deliveries: "
          + ", ".join(f"{k} {v['created_or_updated']}" for k, v in report.deliveries.items()), file=sys.stderr)
    return 0 if report.status in ("ok", "skipped_locked") else 1


def _status(cfg) -> None:
    from .store import Store

    st = Store(cfg.db_path, cfg.sync.timezone)
    _print({"running": st.lock_holder("sync"), "counts": st.counts(), "cursors": st.cursors(),
            "recent_runs": st.recent_runs(5)})


def _verify(cfg) -> int:
    from .sinks import build_sinks
    from .store import Store

    st = Store(cfg.db_path, cfg.sync.timezone)
    result = {"local": st.duplicate_report(), "counts": st.counts(), "sinks": {}}
    ok = all(v == 0 for k, v in result["local"].items() if k.startswith("duplicate"))
    for sink in build_sinks(cfg):
        counts = sink.count_by_key()
        if counts is None:
            continue
        dups = {k: n for k, n in counts.items() if n > 1}
        result["sinks"][sink.name] = {"objects": sum(counts.values()), "keys": len(counts), "duplicate_keys": dups}
        ok = ok and not dups
    result["verdict"] = "OK: no duplicates" if ok else "DUPLICATES FOUND"
    _print(result)
    return 0 if ok else 2


def _resummarize(cfg, chat) -> None:
    from .store import Store

    st = Store(cfg.db_path, cfg.sync.timezone)
    chat_id = int(chat) if chat else None
    n = st.mark_all_days_dirty(chat_id)
    print(f"{n} days marked; the next sync re-summarizes those whose input or prompt changed.")


def _notion_setup(cfg, parent: str | None, republish: bool, tasks_template: str | None = None) -> None:
    from .sinks.notion import NotionLayout, NotionSink
    from .store import Store

    if not cfg.secrets.notion_token:
        sys.exit("Set NOTION_TOKEN in .env first")
    layout = NotionLayout.load(cfg.notion_layout_path) or NotionLayout(days_db=cfg.secrets.notion_database_id)
    parent_id = None
    if parent:
        m = re.search(r"([0-9a-f]{32})", parent.replace("-", ""))
        if not m:
            sys.exit("Pass the parent page URL or its 32-character id")
        parent_id = m.group(1)
    if not (parent_id or layout.parent_page_id):
        sys.exit("Pass --parent <page URL> (the page shared with your integration)")
    sink = NotionSink(cfg.secrets.notion_token, layout)
    sink.language = cfg.llm.language
    lines = sink.setup(parent_id or layout.parent_page_id, cfg.notion_layout_path)
    if tasks_template:
        m = re.search(r"([0-9a-f]{32})", tasks_template.replace("-", ""))
        if not m:
            sys.exit("Pass the template page URL or its 32-character id")
        lines += sink.use_template(m.group(1), cfg.notion_layout_path)
        republish = True  # tasks of existing days must be written into the template
    for line in lines or ["nothing to change"]:
        print("-", line)
    print(f"Layout saved to {cfg.notion_layout_path}")
    if republish:
        n = Store(cfg.db_path, cfg.sync.timezone).reset_deliveries("notion")
        print(f"{n} Notion pages will be rewritten in the new format on the next sync (no LLM calls).")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="tgbrain", description="Telegram -> daily summaries -> Notion (MCP server)")
    p.add_argument("--config", help="path to config.yaml (default: ./config.yaml or $TGBRAIN_CONFIG)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="log in to Telegram (phone, code, 2FA) and save the session")
    c = sub.add_parser("chats", help="list chats with their ids")
    c.add_argument("--all", action="store_true", help="include channels")
    c.add_argument("--synced", action="store_true", help="only chats selected for sync (safe to share)")
    s = sub.add_parser("sync", help="run one sync now (safe to run any number of times)")
    s.add_argument("--chat", action="append", help="only this chat (id/title), repeatable")
    s.add_argument("--phase", action="append", choices=["ingest", "summarize", "deliver"],
                   help="run only some phases (default: all)")
    sub.add_parser("status", help="cursors, counts, recent runs")
    sub.add_parser("verify", help="check for duplicates locally and in every sink")
    r = sub.add_parser("resummarize", help="mark days for re-summarizing (after a prompt change)")
    r.add_argument("--chat", help="chat id (default: all chats)")
    n = sub.add_parser("notion-setup", help="create or upgrade the Notion workspace (safe to run again)")
    n.add_argument("--parent", help="parent page URL or id (share it with your integration)")
    n.add_argument("--republish", action="store_true", help="rewrite all existing pages on the next sync")
    n.add_argument("--tasks-template", help="page of Notion's 'Projects & Tasks' template to use for tasks")
    sub.add_parser("serve", help="run the MCP server over stdio")
    a = p.parse_args(argv)

    if a.cmd == "serve":
        import os
        if a.config:
            os.environ["TGBRAIN_CONFIG"] = a.config
        from .server import main as serve
        serve()
        return

    cfg = load_config(a.config)
    from .app import setup_logging
    setup_logging(cfg)
    if a.cmd == "login":
        asyncio.run(_login(cfg))
    elif a.cmd == "chats":
        asyncio.run(_chats(cfg, a.all, a.synced))
    elif a.cmd == "sync":
        sys.exit(asyncio.run(_sync(cfg, a.chat, a.phase or ["ingest", "summarize", "deliver"])))
    elif a.cmd == "status":
        _status(cfg)
    elif a.cmd == "verify":
        sys.exit(_verify(cfg))
    elif a.cmd == "resummarize":
        _resummarize(cfg, a.chat)
    elif a.cmd == "notion-setup":
        _notion_setup(cfg, a.parent, a.republish, a.tasks_template)


if __name__ == "__main__":
    main()
