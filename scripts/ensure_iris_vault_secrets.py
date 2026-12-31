#!/usr/bin/env python3
"""Add any missing DFIR-IRIS secrets to the Ansible vault (idempotent).

Run from anywhere:
    ./venv/bin/python scripts/ensure_iris_vault_secrets.py

Existing secrets are preserved. Missing secrets are generated with secure
random values and appended to ansible/inventory/group_vars/secret_vault.yml
(re-encrypted with ansible/.vault_pass).
"""

import argparse
import json
import os
import secrets
import shutil
import string
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    sys.stderr.write("Missing dependency: PyYAML. Run with ./venv/bin/python or: pip install -r requirements.txt\n")
    sys.exit(1)


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_VAULT = os.path.join(REPO_ROOT, "ansible", "inventory", "group_vars", "secret_vault.yml")
DEFAULT_VAULT_PASS = os.path.join(REPO_ROOT, "ansible", ".vault_pass")


def generate_alnum_secret(length=64):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def generate_iris_password(length=24):
    alphabet = string.ascii_letters + string.digits + "!@#%^*-_=+"
    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in password)
                and any(c.isupper() for c in password)
                and any(c.isdigit() for c in password)
                and any(c in "!@#%^*-_=+" for c in password)):
            return password


def generate_secret(key):
    if key == "iris_adm_password":
        return generate_iris_password()
    if key == "iris_adm_api_key":
        return secrets.token_urlsafe(48)
    if key in ("iris_secret_key", "iris_security_password_salt"):
        return generate_alnum_secret(64)
    if key in ("postgres_password", "postgres_admin_password"):
        return generate_alnum_secret(40)
    raise ValueError(f"Unknown secret key: {key}")


REQUIRED_KEYS = [
    "iris_adm_password",
    "iris_adm_api_key",
    "iris_secret_key",
    "iris_security_password_salt",
    "postgres_password",
    "postgres_admin_password",
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", default=DEFAULT_VAULT, help="Path to secret_vault.yml")
    parser.add_argument("--vault-pass", default=DEFAULT_VAULT_PASS, help="Path to vault password file")
    args = parser.parse_args()

    ansible_vault = shutil.which("ansible-vault")
    if not ansible_vault:
        sys.stderr.write("ansible-vault not found in PATH.\n")
        return 1
    if not os.path.isfile(args.vault):
        sys.stderr.write(f"Vault file not found: {args.vault}\n")
        return 1
    if not os.path.isfile(args.vault_pass):
        sys.stderr.write(f"Vault password file not found: {args.vault_pass}\n")
        return 1

    view = subprocess.run(
        [ansible_vault, "view", "--vault-password-file", args.vault_pass, args.vault],
        capture_output=True, text=True,
    )
    if view.returncode != 0:
        sys.stderr.write(f"Failed to decrypt vault: {view.stderr.strip()}\n")
        return 1

    plaintext = view.stdout
    try:
        data = yaml.safe_load(plaintext) or {}
    except Exception as exc:
        sys.stderr.write(f"Vault contents are not valid YAML: {exc}\n")
        return 1
    if not isinstance(data, dict):
        sys.stderr.write("Vault contents are not a YAML mapping.\n")
        return 1

    missing = [key for key in REQUIRED_KEYS if key not in data or data[key] in (None, "")]
    if not missing:
        print("All DFIR-IRIS secrets are already present in the vault.")
        return 0

    additions = []
    if not plaintext.endswith("\n"):
        plaintext += "\n"
    additions.append("\n# DFIR-IRIS\n")
    for key in missing:
        value = generate_secret(key)
        # JSON strings are valid double-quoted YAML scalars, so special
        # characters in generated passwords cannot corrupt the vault.
        additions.append(f"{key}: {json.dumps(value)}\n")
    new_plaintext = plaintext + "".join(additions)

    try:
        verified = yaml.safe_load(new_plaintext) or {}
        for key in missing:
            if key not in verified:
                raise ValueError(f"generated key {key} missing after serialization")
    except Exception as exc:
        sys.stderr.write(f"Refusing to write vault: {exc}\n")
        return 1

    vault_dir = os.path.dirname(os.path.abspath(args.vault))
    try:
        with tempfile.TemporaryDirectory(dir=vault_dir, prefix=".vault-iris-") as tmpdir:
            plain_path = os.path.join(tmpdir, "plain.yml")
            enc_path = os.path.join(tmpdir, "secret_vault.yml")
            fd = os.open(plain_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(new_plaintext)
            encrypt = subprocess.run(
                [
                    ansible_vault, "encrypt", "--encrypt-vault-id", "default",
                    "--vault-password-file", args.vault_pass,
                    "--output", enc_path, plain_path,
                ],
                capture_output=True, text=True,
            )
            if encrypt.returncode != 0:
                sys.stderr.write(f"Failed to encrypt vault: {encrypt.stderr.strip()}\n")
                return 1
            # Sanity-check that the encrypted vault decrypts to the expected keys.
            check = subprocess.run(
                [ansible_vault, "view", "--vault-password-file", args.vault_pass, enc_path],
                capture_output=True, text=True,
            )
            if check.returncode != 0:
                sys.stderr.write(f"Encrypted vault failed verification: {check.stderr.strip()}\n")
                return 1
            checked = yaml.safe_load(check.stdout) or {}
            for key in REQUIRED_KEYS:
                if key not in checked:
                    sys.stderr.write(f"Encrypted vault verification missing key: {key}\n")
                    return 1
            os.chmod(enc_path, 0o600)
            os.replace(enc_path, args.vault)
    except Exception as exc:
        sys.stderr.write(f"Failed to update vault: {exc}\n")
        return 1

    print(f"Added {len(missing)} missing DFIR-IRIS secret(s) to {args.vault}:")
    for key in missing:
        print(f"  - {key}")
    print("View them with: ansible-vault view ansible/inventory/group_vars/secret_vault.yml")
    return 0


if __name__ == "__main__":
    sys.exit(main())
