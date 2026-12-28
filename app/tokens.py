"""The saved connection to Xero and the encryption of its tokens."""

from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.db import XeroConnection


class TokenStore:
    def __init__(self, sessions: sessionmaker, fernet: Fernet):
        self.sessions = sessions
        self.fernet = fernet

    def encrypt(self, text):
        return self.fernet.encrypt(text.encode()).decode()

    def decrypt(self, text):
        return self.fernet.decrypt(text.encode()).decode()

    def connection(self):
        """Returns the saved row, or None."""
        with self.sessions() as db:
            return db.get(XeroConnection, 1)

    def tenant_id(self):
        """Returns the ID of the connected organisation."""
        row = self.connection()
        if row is None:
            raise HTTPException(409, "Not connected to Xero.")
        return row.tenant_id

    def save(self, row):
        with self.sessions.begin() as db:
            db.merge(row)  # inserts the row, or replaces the old one

    def delete(self):
        with self.sessions.begin() as db:
            row = db.get(XeroConnection, 1)
            if row:
                db.delete(row)
