"""Verify a shop key against the selected Stripe account and save it privately."""
import getpass
import os
from pathlib import Path
import re
import subprocess
import sys
import warnings

import stripe
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def configure(key, expected_account):
    if not re.fullmatch(r"(?:rk|sk)_(?:live|test)_[a-zA-Z0-9]{24,}", key):
        raise SystemExit("Invalid key format. Nothing was saved.")
    path = ROOT / ".env"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise SystemExit("Expected a regular .env file. Nothing was saved.")
    if subprocess.run(["git", "check-ignore", "-q", ".env"], cwd=ROOT).returncode:
        raise SystemExit("The .env file is not ignored by Git. Nothing was saved.")
    values = dotenv_values(path, interpolate=False) if path.exists() else {}
    if any(str(values.get(k) or os.environ.get(k, "")).strip().lower() in {"on", "true", "1", "yes"}
           for k in ("SHOP_ENABLED", "SHOP_STRIPE_LIVE")):
        raise SystemExit("This helper only sets up a disabled shop. Nothing was saved.")
    client = stripe.StripeClient(key, http_client=stripe.RequestsClient(timeout=10))
    try:
        account = client.v1.accounts.retrieve_current()
    except stripe.StripeError:
        raise SystemExit("Stripe could not verify the account. Check the key and account read access.") from None
    if account.id != expected_account:
        raise SystemExit("The key belongs to another Stripe account. Nothing was saved.")
    result = subprocess.run(
        ["bash", "scripts/upsert_env_secret_from_stdin.sh", "SHOP_STRIPE_KEY"],
        cwd=ROOT, input=key, text=True, capture_output=True, env={"PATH": os.defpath},
    )
    if result.returncode or path.stat().st_mode & 0o077 or dotenv_values(path, interpolate=False).get("SHOP_STRIPE_KEY") != key:
        raise SystemExit("Could not confirm a private .env write. Check file permissions.")
    print(f"Verified {expected_account}. Saved SHOP_STRIPE_KEY privately. Live checkout remains off.")


if __name__ == "__main__":
    if not sys.stdin.isatty() or len(sys.argv) != 2 or not re.fullmatch(r"acct_[A-Za-z0-9]+", sys.argv[1]):
        raise SystemExit("Run in an interactive terminal with the expected Stripe account ID.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    print(f"This checks your replacement key with Stripe for {sys.argv[1]} and saves it in {ROOT}/.env.")
    try:
        configure(getpass.getpass("New Stripe key (hidden, press Return to verify and save)  ").strip(), sys.argv[1])
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        raise SystemExit("Cancelled. No key was printed.") from None
