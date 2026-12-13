# This file runs once at startup and fills the "accounts" table with the
# grandparents' Upace logins, read from the .env file.
#
# Set these variables in backend/.env:
#   PASSWORD=shared_upace_password
#   SEED_UPACE_EMAILS=grandma@example.com,grandpa@example.com
#
# Running this twice is safe — if an account already exists, we update it
# instead of creating a duplicate.

import os
import uuid
from pathlib import Path

from dotenv import load_dotenv

from database import Account, SessionLocal
from booking import profile_full_name
from upace import UpaceClient


BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(BACKEND_DIR / ".env", override=False)


def read_seed_emails_from_env():
    """Read the list of emails from SEED_UPACE_EMAILS in .env."""
    value = os.getenv("SEED_UPACE_EMAILS", "")
    return [email.strip() for email in value.split(",") if email.strip()]


def seed_accounts():
    """Create or update an Account row for every email in .env."""
    password = os.getenv("PASSWORD")
    emails = read_seed_emails_from_env()

    if not password or not emails:
        print("Skipping seed: set PASSWORD and SEED_UPACE_EMAILS in backend/.env")
        return

    db = SessionLocal()
    upace = UpaceClient()

    try:
        for email in emails:
            # Log in with the password to check it works and get a token.
            upace.api_key = None
            login = upace.login(email, password)
            if login.get("error") not in (None, 0):
                print(f"Skipping {email}: {login.get('message')}")
                continue

            # The display name comes from the profile, not the login reply.
            profile = upace.get_profile()
            full_name = ""
            if profile.get("error") in (None, 0):
                full_name = profile_full_name(profile)

            # If this account already exists in the DB, update it.
            existing = db.query(Account).filter(Account.email == email).first()
            if existing:
                existing.name = existing.name or full_name or email
                existing.upace_password = password
                existing.api_key = upace.api_key
            else:
                db.add(Account(
                    id=str(uuid.uuid4()),
                    name=full_name or email,
                    email=email,
                    upace_password=password,
                    api_key=upace.api_key,
                ))

            db.commit()
            print(f"Seeded account: {email}")
    finally:
        upace.close()
        db.close()


if __name__ == "__main__":
    seed_accounts()
