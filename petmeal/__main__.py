"""python -m petmeal central|station ..."""
import sys
from .cli import run_central, run_station

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "central"
    rest = sys.argv[2:]
    if mode == "central":
        run_central(rest)
    elif mode == "station":
        run_station(rest)
    else:
        print("usage: python -m petmeal central|station ...", file=sys.stderr)
        raise SystemExit(2)

if __name__ == "__main__":
    main()
