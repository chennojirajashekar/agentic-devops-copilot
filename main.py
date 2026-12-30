#!/usr/bin/env python3
"""
Agentic DevOps Copilot - Main Entry Point
==========================================
Usage:
  python main.py                         # Run with synthetic demo incident
  python main.py --mode webhook          # Simulate webhook trigger
  python main.py --mode auto             # Poll Azure Monitor for active alerts
  python main.py --mode server           # Start FastAPI webhook server
  python main.py --output result.json    # Save full output to file
"""
import argparse
import logging
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("main")


def _configure_logging(verbose: bool = False) -> None:
    """Configure console and file logging once when running as CLI."""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.DEBUG if verbose else logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[
                logging.StreamHandler(sys.stdout),
                logging.FileHandler("agentic_devops.log", encoding="utf-8"),
            ],
        )
    elif verbose:
        root.setLevel(logging.DEBUG)


DEMO_WEBHOOK_ALERT = {
    "id": "demo-webhook-001",
    "properties": {
        "essentials": {
            "alertRule": "HighErrorRate-PaymentService",
            "severity": "Sev1",
            "targetResourceName": "payment-service",
            "targetResourceIds": [
                "/subscriptions/demo/resourceGroups/rg-prod/"
                "providers/Microsoft.Web/sites/payment-service"
            ],
            "description": "Error rate exceeded 5% threshold on payment-service",
            "monitorCondition": "Fired",
        }
    },
}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Agentic DevOps Copilot")
    parser.add_argument(
        "--mode",
        choices=["auto", "webhook", "demo", "server"],
        default="demo",
        help=(
            "Run mode: 'auto' polls Azure Monitor, 'webhook' uses demo payload, "
            "'demo' uses synthetic incident, 'server' launches FastAPI server"
        ),
    )
    parser.add_argument(
        "--output",
        default="workflow_result.json",
        help="Output file for workflow result JSON",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Host for FastAPI server mode",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port for FastAPI server mode",
    )
    parser.add_argument(
        "--auto-approve",
        action="store_true",
        help="Automatically approve the human gate for this run",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Force offline demo mode even if Azure env vars are present",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable debug logging",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    _configure_logging(verbose=args.verbose)

    logger.info("=" * 60)
    logger.info("   AGENTIC DEVOPS COPILOT")
    logger.info("   AI-Driven Incident-to-Fix on Azure")
    logger.info("=" * 60)
    logger.info("Mode: %s", args.mode)

    if args.mode == "server":
        import uvicorn

        uvicorn.run("api.server:app", host=args.host, port=args.port)
        return 0

    from workflows.orchestrator import AgenticDevOpsOrchestrator

    force_demo = True if (args.demo or args.mode == "demo") else None
    orchestrator = AgenticDevOpsOrchestrator(demo_mode=force_demo)

    if args.mode == "webhook":
        logger.info("Using demo webhook payload.")
        raw_alert = DEMO_WEBHOOK_ALERT
    elif args.mode == "auto":
        logger.info("Polling Azure Monitor for real alerts...")
        raw_alert = None
    else:
        logger.info("Using synthetic demo incident (no Azure required).")
        raw_alert = None

    human_approved = True if args.auto_approve else None
    result = orchestrator.run(raw_alert=raw_alert, human_approved=human_approved)

    print("\n" + "=" * 60)
    print("WORKFLOW RESULT SUMMARY")
    print("=" * 60)
    print(result.summary)
    print(f"\nTotal duration: {result.total_duration_seconds:.2f}s")
    print(f"Status: {'SUCCESS' if result.success else 'FAILED/REJECTED'}")

    output_path = Path(args.output)
    output_path.write_text(result.to_json(), encoding="utf-8")
    logger.info("Full result saved to %s", output_path)
    print(f"\nFull JSON result saved to: {output_path}")

    return 0 if result.success else 1


if __name__ == "__main__":
    sys.exit(main())
