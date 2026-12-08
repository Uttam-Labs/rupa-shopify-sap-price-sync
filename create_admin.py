from getpass import getpass

from sqlalchemy import select

from app.database.connection import SessionLocal
from app.models.user import User
from app.services.password_service import hash_password


email = input("Admin email: ").strip().lower()
password = getpass("Admin password: ")
confirm_password = getpass("Confirm password: ")

if not email or "@" not in email:
    raise SystemExit("A valid email is required.")

if len(password) < 12:
    raise SystemExit("Use a password with at least 12 characters.")

if password != confirm_password:
    raise SystemExit("Passwords do not match.")

with SessionLocal() as db:
    existing_user = db.scalar(select(User).where(User.email == email))

    if existing_user:
        raise SystemExit("This email already exists.")

    admin = User(
        email=email,
        hashed_password=hash_password(password),
        is_active=True,
    )
    db.add(admin)
    db.commit()

print("Admin account created.")