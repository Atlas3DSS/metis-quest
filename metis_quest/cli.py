"""Command-line interface for Metis Quest (pure Python stdlib).

Exposes subcommands to serve the local zero-CDN web UI, run the deterministic
H0 adversarial stress suite, export verified seams, and verify SQLite ledgers.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from metis_quest.adversarial_sim import (
    DEFAULT_SEED,
    DEFAULT_TRIALS,
    write_h0_stress_artifacts,
)
from metis_quest.cartridges import BUILTIN_CARTRIDGE_IDS
from metis_quest.engine import EngineConfig, MetisEngine
from metis_quest.ledger import VerifiedLedger, verify_ledger_file
from metis_quest.server import create_server


def _build_parser() -> argparse.ArgumentParser:
    """Construct the top-level CLI argument parser with all subcommands.

    Returns:
        Configured ``argparse.ArgumentParser`` instance.
    """
    parser = argparse.ArgumentParser(
        prog="metis_quest",
        description=(
            "Metis Quest: zero-cloud double-blind field audit PoC with "
            "Verified Ledger."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sp_serve = sub.add_parser(
        "serve", help="Run the zero-CDN local-first interactive web UI."
    )
    sp_serve.add_argument(
        "--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)."
    )
    sp_serve.add_argument(
        "--port", type=int, default=8790, help="Bind port (default: 8790)."
    )
    sp_serve.add_argument(
        "--db", default=":memory:", help="SQLite WAL path or ':memory:'."
    )
    sp_serve.add_argument(
        "--salt",
        default="metis-quest-local-v1",
        help="Pseudonymous walker hash salt.",
    )
    sp_serve.add_argument(
        "--rate-cap",
        type=int,
        default=8,
        help="Max observations per walker per epoch.",
    )

    sp_sim = sub.add_parser(
        "sim", help="Run deterministic H0 adversarial falsification suite."
    )
    sp_sim.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help="PRNG seed (default: 20261214).",
    )
    sp_sim.add_argument(
        "--trials",
        type=int,
        default=DEFAULT_TRIALS,
        help="Trials per cartridge per regime.",
    )
    sp_sim.add_argument(
        "--out-json",
        default="docs/h0_stress_results.json",
        help="Output JSON path.",
    )
    sp_sim.add_argument(
        "--out-md",
        default="docs/H0_ADVERSARIAL_STRESS_REPORT.md",
        help="Output Markdown report path.",
    )

    sp_exp = sub.add_parser(
        "export",
        help="Export verified seams as GeoJSON, CSV, or <400w digest.",
    )
    sp_exp.add_argument(
        "--db", required=True, help="Path to SQLite Verified Ledger database."
    )
    sp_exp.add_argument(
        "--cartridge",
        choices=BUILTIN_CARTRIDGE_IDS,
        default=BUILTIN_CARTRIDGE_IDS[0],
    )
    sp_exp.add_argument(
        "--format", choices=("geojson", "csv", "digest"), default="geojson"
    )
    sp_exp.add_argument(
        "--out",
        default=None,
        help="Optional output file path (defaults to stdout).",
    )

    sp_ver = sub.add_parser(
        "verify-ledger",
        help="Cryptographically verify a SQLite Verified Ledger.",
    )
    sp_ver.add_argument(
        "--db", required=True, help="Path to SQLite Verified Ledger database."
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the Metis Quest command-line interface.

    Args:
        argv: Optional sequence of CLI arguments. Uses ``sys.argv[1:]`` when
            omitted.

    Returns:
        Process exit code: ``0`` on success, ``2`` on missing database or
        failed ledger verification.
    """
    ns = _build_parser().parse_args(argv)

    if ns.command == "serve":
        ledger = VerifiedLedger(ns.db, salt=ns.salt)
        engine = MetisEngine(
            ledger,
            config=EngineConfig(max_obs_per_walker_per_epoch=ns.rate_cap),
        )
        srv = create_server(engine, host=ns.host, port=ns.port)
        actual_host, actual_port = srv.server_address[:2]
        print(
            json.dumps(
                {
                    "event": "metis_quest_serving",
                    "url": f"http://{actual_host}:{actual_port}/",
                    "db": ns.db,
                    "raw_pii_stored": False,
                    "biometrics_required": False,
                    "certifies_zero_unknowns": False,
                },
                sort_keys=True,
                ensure_ascii=True,
            ),
            flush=True,
        )
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
            ledger.close()
        return 0

    if ns.command == "sim":
        results = write_h0_stress_artifacts(
            out_json=ns.out_json,
            out_md=ns.out_md,
            seed=ns.seed,
            trials=ns.trials,
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "seed": results["seed"],
                    "trials_per_cartridge": results["trials_per_cartridge"],
                    "canonical_sha256": results["canonical_sha256"],
                    "out_json": str(ns.out_json),
                    "out_md": str(ns.out_md),
                    "certifies_zero_unknowns": False,
                },
                indent=2,
                sort_keys=True,
                ensure_ascii=True,
            )
        )
        return 0

    if ns.command == "export":
        db_path = Path(ns.db)
        if not db_path.is_file():
            print(f"Error: database not found: {db_path}", file=sys.stderr)
            return 2
        ledger = VerifiedLedger(db_path)
        try:
            engine = MetisEngine(ledger)
            exports = engine.build_exports(ns.cartridge)
        finally:
            ledger.close()

        if ns.format == "geojson":
            rendered = (
                json.dumps(
                    exports["geojson"],
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=True,
                )
                + "\n"
            )
        elif ns.format == "csv":
            rendered = exports["csv"]
        else:
            rendered = exports["digest"]["markdown"]

        if ns.out:
            Path(ns.out).write_text(rendered, encoding="ascii")
        else:
            sys.stdout.write(rendered)
        return 0

    if ns.command == "verify-ledger":
        report = verify_ledger_file(ns.db)
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True))
        return 0 if report["ok"] else 2

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
