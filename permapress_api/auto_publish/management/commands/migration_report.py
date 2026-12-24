"""Staff's report on one Re-publish: discovery, Inspect and extraction against a
fixture's truth file, the time each step took, and bytes and gas per post.

Prints the sections as aligned text and saves them on the Re-publish (``report``,
``reported_at``). Gas missing from a sealed post is read from feed-publish once and
saved, unless ``--no-gas``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils import timezone

from permapress_api.auto_publish import publish_client
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.site_migration.report import build_report

LABEL_WIDTH = 28


def _value(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.3f}"
    return "-" if v is None else str(v)


def row(label: str, *values: Any) -> str:
    return f"  {label:<{LABEL_WIDTH}}" + "  ".join(_value(v) for v in values)


NO_TRUTH = [row("(no truth file)")]


def _discovery(d: dict[str, Any] | None) -> list[str]:
    if d is None:
        return NO_TRUTH
    o = d["overall"]
    return [
        row("", "recall", "precision", "candidates"),
        row("all", o["recall"], o["precision"], o["candidates"]),
        *(
            row(source or "(none)", s["recall"], s["precision"], s["candidates"])
            for source, s in d["bySource"].items()
        ),
    ]


def _inspect(i: dict[str, Any] | None) -> list[str]:
    if i is None:
        return NO_TRUTH
    return [
        row(field, r["accuracy"], f"{r['correct']}/{r['compared']}")
        for field, r in i.items()
    ]


def _extraction(e: dict[str, Any] | None) -> list[str]:
    if e is None:
        return NO_TRUTH
    return [
        row("", "p50", "min", "posts"),
        *(
            row(k, e[k]["p50"], e[k]["min"], e[k]["n"])
            for k in ("similarity", "images")
        ),
    ]


def _time(t: dict[str, Any]) -> list[str]:
    return [
        row("", "p50", "p95", "n"),
        *(row(stage, v["p50"], v["p95"], v["n"]) for stage, v in t.items()),
    ]


def _cost(c: dict[str, Any]) -> list[str]:
    return [
        row("sealed posts", c["totals"]["posts"]),
        row(
            "bytes sent (lower bound)"
            if c.get("bytesUploadedIsLowerBound")
            else "bytes",
            c["totals"]["bytes"],
            f"per post {_value(c['perPost']['bytes'])}",
        ),
        row("gas", c["totals"]["gas"], f"per post {_value(c['perPost']['gas'])}"),
        row("gas missing", c["gasMissing"]),
    ]


def _failures(f: dict[str, Any]) -> list[str]:
    out = [row(f"excluded: {r}", n) for r, n in sorted(f["excluded"].items())]
    out += [row(f"run: {s}", n) for s, n in sorted(f["runs"].items())]
    return out or [row("(none)")]


def lines(report: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for title, body in (
        ("Discovery", _discovery(report["discovery"])),
        ("Inspect", _inspect(report["inspect"])),
        ("Extraction", _extraction(report["extraction"])),
        ("Time (seconds)", _time(report["time"])),
        ("Cost", _cost(report["cost"])),
        ("Failures", _failures(report["failures"])),
    ):
        out += ["", title, *body]
    return out


class Command(BaseCommand):
    help = "Report on one Re-publish: discovery, Inspect, extraction, time and cost."

    def add_arguments(self, parser) -> None:
        parser.add_argument("migration_id", type=int)
        parser.add_argument("--truth", help="The fixture site's /_truth.json, saved")
        parser.add_argument("--no-gas", action="store_true", help="Don't read gas")

    def handle(self, *args, **options) -> None:
        pk = options["migration_id"]
        migration = Migration.objects.on_this_chain().filter(pk=pk).first()
        if migration is None:
            msg = f"No Re-publish {pk} on this chain."
            raise CommandError(msg)
        truth = None
        if options.get("truth"):
            try:
                truth = json.loads(Path(options["truth"]).read_text())
            except (OSError, ValueError) as exc:
                msg = f"Can't read the truth file: {exc}"
                raise CommandError(msg) from exc
        read_gas = None if options["no_gas"] else publish_client.read_gas
        report = build_report(migration, truth, read_gas)
        migration.report = report
        migration.reported_at = timezone.now()
        migration.save(update_fields=["report", "reported_at", "updated_at"])
        self.stdout.write(f"Re-publish {migration.pk} ({migration.scope})")
        for line in lines(report):
            self.stdout.write(line)
