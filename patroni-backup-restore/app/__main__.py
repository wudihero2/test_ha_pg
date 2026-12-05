"""python -m app serve | hash-password"""
import getpass
import os
import sys


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "hash-password":
        from werkzeug.security import generate_password_hash
        pw = getpass.getpass("password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
        if len(pw) < 8:
            sys.exit("password must be at least 8 characters")
        print(generate_password_hash(pw, method="scrypt"))
        return
    if cmd == "serve":
        from waitress import serve
        from .web import create_app
        port = int(os.environ.get("PORT", "8080"))
        # threads: page loads run several docker/kubectl exec calls in parallel
        serve(create_app(), host=os.environ.get("HOST", "0.0.0.0"), port=port, threads=16)
        return
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
