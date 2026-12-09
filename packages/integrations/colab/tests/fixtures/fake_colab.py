"""Offline Colab CLI fixture run by the account adapter; no network, keyring or runtime operations."""
import os
import sys
import time

args = sys.argv[1:]
auth = args[args.index("--auth") + 1]
config = args[args.index("--config") + 1]
args = args[args.index("--config") + 2:]
alias = os.environ.get("COLAB_ACCOUNT")
if not alias or not str(config).startswith(os.environ["HOME"]):
    raise SystemExit(10)
if args[0] == "usage":
    if alias == "broken":
        print("offline fixture failure", file=sys.stderr)
        raise SystemExit(7)
    time.sleep(0.05)
    print(f"Current balance: 123.5\nUsage rate: 0.25/hr\nActive assignments: 1\naccount={alias}")
elif args[0] == "sessions":
    print(f"[same] endpoint-{alias} | Hardware: T4 | Shape: Standard | Variant: GPU")
elif args[0] == "exec":
    print(f"account={alias} home={os.environ['HOME']} auth={auth}")
else:
    print("unsupported offline fixture command", file=sys.stderr)
    raise SystemExit(2)
