"""Command line interface: ``python -m tooler <command> ...``.

Commands
  solve     Answer one question (optionally about an image) with the agent team.
  tools     List the tool cards and which tools are available.
  bench     Evaluate a method on a bundled benchmark (gameof24, medqa, mmlu-pro).
  optimize  Run task-specific toolset optimization (Algorithm 1) on the validation split.
  serve     Run the web server: the user app at / and the admin app at /admin/.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .engine import DEFAULT_MODEL, USAGE


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"OpenAI model (default: {DEFAULT_MODEL})")
    parser.add_argument("--max-steps", type=int, default=10, help="Step budget (paper: 10)")
    parser.add_argument("--max-time", type=int, default=300, help="Time budget in seconds (paper: 300)")


def cmd_solve(args: argparse.Namespace) -> int:
    from .solver import construct_solver, save_result

    solver = construct_solver(args.model, args.tools, output_types=args.output_types, max_steps=args.max_steps,
                              max_time=args.max_time, verbose=not args.quiet,
                              share_verifier_feedback=args.share_feedback)
    result = solver.solve(args.question, args.image)
    save_result(result, args.out, args.transcript)
    print("\n" + "=" * 70)
    if result.get("direct_output"):
        print(result["direct_output"])
    elif result.get("final_output"):
        print(result["final_output"])
    elif result.get("base_response"):
        print(result["base_response"])
    print("=" * 70)
    print(f"Steps: {result.get('step_count')}  Time: {result.get('execution_time')}s  Tokens: {json.dumps(result['usage'])}")
    if args.out:
        print(f"Saved run to {args.out}")
    if args.transcript:
        print(f"Saved agent conversation to {args.transcript}")
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    from .toolbox import Toolbox

    toolbox = Toolbox(args.tools, model_string=args.model)
    for name, card in toolbox.toolbox_metadata.items():
        if args.verbose:
            print(json.dumps(card, indent=2))
        else:
            print(f"- {name}: {card['tool_description']}")
            print(f"    inputs: {', '.join(card['input_types'])}")
    for name, reason in toolbox.unavailable.items():
        print(f"- {name}: UNAVAILABLE ({reason})")
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    from .benchmarks import get_task
    from .benchmarks.runner import run_benchmark

    tools = args.tools or ",".join(get_task(args.task).official_tools)
    out = run_benchmark(args.task, args.method, tools, model=args.model, split=args.split, n=args.n,
                        out_dir=args.out, workers=args.workers, max_steps=args.max_steps, max_time=args.max_time)
    print(json.dumps(out["summary"], indent=2))
    return 0


def cmd_optimize(args: argparse.Namespace) -> int:
    from .optimizer import optimize_toolset

    report = optimize_toolset(args.task, [t.strip() for t in args.candidates.split(",") if t.strip()],
                              base_tools=[t.strip() for t in args.base.split(",") if t.strip()], model=args.model,
                              n=args.n, workers=args.workers, max_steps=args.max_steps, max_time=args.max_time,
                              out_dir=args.out)
    print(json.dumps({k: v for k, v in report.items() if k != "runs"}, indent=2))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        from .server.serve import serve
    except ImportError as exc:
        print(f"The web server needs extra packages ({exc}): pip install fastapi uvicorn python-multipart",
              file=sys.stderr)
        return 1
    if args.data_dir:
        os.environ["TOOLER_HOME"] = os.path.abspath(os.path.expanduser(args.data_dir))
    shown_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    if ":" in shown_host:
        shown_host = f"[{shown_host}]"
    # Read by the app at startup (also in the reloader's worker process) to print its URLs and setup link.
    os.environ["TOOLER_PUBLIC_URL"] = f"http://{shown_host}:{args.port}"
    return serve(args.host, args.port, reload=args.reload)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tooler", description="OctoTools-style agents with extensible tools.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("solve", help="Answer one question")
    p.add_argument("question")
    p.add_argument("--image", default=None, help="Path to an image for the question")
    p.add_argument("--tools", default="all", help="Comma-separated tool names, or 'all' (default)")
    p.add_argument("--output-types", default="final,direct", help="Any of base,final,direct")
    p.add_argument("--out", default=None, help="Save the full run as JSON")
    p.add_argument("--transcript", default=None, help="Save the agent conversation as Markdown")
    p.add_argument("--share-feedback", action="store_true",
                   help="Pass the verifier's feedback to the next planning step (extension; off in the paper)")
    p.add_argument("--quiet", action="store_true", help="Do not print the agent conversation live")
    _add_common(p)
    p.set_defaults(func=cmd_solve)

    p = sub.add_parser("tools", help="List tool cards")
    p.add_argument("--tools", default="all,Python_Code_Generator_Tool")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("-v", "--verbose", action="store_true", help="Print full tool cards")
    p.set_defaults(func=cmd_tools)

    p = sub.add_parser("bench", help="Evaluate on a bundled benchmark")
    p.add_argument("--task", required=True, choices=["gameof24", "medqa", "mmlu-pro"])
    p.add_argument("--method", default="octotools", choices=["zero_shot", "cot", "octotools", "gpt_functions"])
    p.add_argument("--tools", default=None, help="Tools for octotools/gpt_functions (default: the official set for the task)")
    p.add_argument("--split", default="test", choices=["validation", "test", "all"])
    p.add_argument("--n", type=int, default=20, help="Number of examples (default 20)")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--out", default=None, help="Directory for per-example outputs (enables resume)")
    _add_common(p)
    p.set_defaults(func=cmd_bench)

    p = sub.add_parser("optimize", help="Task-specific toolset optimization (Algorithm 1)")
    p.add_argument("--task", required=True, choices=["gameof24", "medqa", "mmlu-pro"])
    p.add_argument("--base", default="Generalist_Solution_Generator_Tool", help="Base toolset D_base")
    p.add_argument("--candidates", required=True, help="Comma-separated candidate tools")
    p.add_argument("--n", type=int, default=20, help="Validation examples (paper: 100)")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--out", default=None, help="Directory for run outputs and the report")
    _add_common(p)
    p.set_defaults(func=cmd_optimize)

    p = sub.add_parser("serve", help="Run the web server (user app and admin app)")
    p.add_argument("--host", default="127.0.0.1", help="Interface to listen on (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8000, help="Port (default 8000)")
    p.add_argument("--data-dir", default=None, help="Data directory (default: $TOOLER_HOME or ./.tooler_data)")
    p.add_argument("--reload", action="store_true", help="Restart when the code changes (development)")
    p.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    args = build_parser().parse_args(argv)
    code = args.func(args)
    if args.command not in ("tools", "serve"):
        print(f"Total token usage: {json.dumps(USAGE.snapshot())}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
