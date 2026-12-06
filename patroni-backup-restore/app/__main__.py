"""python -m app serve
python -m app reset-password <user> [--admin]   (emergency: lost every admin password)
python -m app hash-password                     (for the 1.1 users.txt import only)"""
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
    if cmd == "reset-password":
        # run inside the console container: kubectl exec deploy/<console> -- python -m app reset-password ops --admin
        if len(sys.argv) < 3:
            sys.exit(__doc__)
        from . import auth, store
        from .config import Config
        store.init(Config.data_dir)
        auth.init(Config, log=lambda m: None)
        name = sys.argv[2]
        temp = auth.new_temp_password()
        if not auth.get(name):
            auth.create(name, temp, ["admin"], ["*"], status="active", must_change=True, by="cli")
        else:
            auth.set_password(name, temp, must_change=True)
            if "--admin" in sys.argv[3:]:
                a = auth.get(name)
                auth.update(name, roles=sorted(a.roles | {"admin"}), status="active")
        store.audit("cli", "", "account_reset_password", name, {"admin": "--admin" in sys.argv[3:]})
        print(f"{name}: one-time password {temp} (must be changed at sign-in)")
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
