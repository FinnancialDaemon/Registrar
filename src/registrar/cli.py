"""registrar CLI. S0: `migrate` (as registrar_owner) and `doctor`. Exit codes: 0 ok, 1 failed, 2 usage."""
import sys

from . import config, doctor
from .migrate import migrate


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else ""
    if cmd == "doctor":
        results = doctor.run()
        for r in results:
            print(f"{r.status:4} {r.name}: {r.detail}")
        return 1 if any(r.status == "FAIL" for r in results) else 0
    if cmd == "migrate":
        dsn = config.dsn("owner")
        if not dsn:
            print("FAIL: set REGISTRAR_OWNER_DSN (registrar_owner connection string)")
            return 1
        try:
            applied = migrate(dsn)
        except Exception as e:  # noqa: BLE001
            print(f"FAIL: {e.__class__.__name__}: {e}")
            return 1
        print(f"applied: {applied}" if applied else "up to date")
        return 0
    print("usage: registrar migrate | doctor", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
