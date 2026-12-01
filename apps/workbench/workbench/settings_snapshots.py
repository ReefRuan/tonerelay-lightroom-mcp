"""Durable observations used for field-level optimistic concurrency.

Tokens identify an observation, never permission to overwrite a changed field.
Ordinary copy names and UI selection are not part of Develop identity.
"""
import json
import sqlite3
from pathlib import Path


def connection(root):
    path = Path(root) / 'settings-operations'
    path.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path / 'snapshots.sqlite3', timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS snapshots '
               '(token TEXT PRIMARY KEY, scope TEXT NOT NULL, settings TEXT NOT NULL)')
    return db


def remember(root, token, scope, settings):
    db = connection(root)
    try:
        with db:
            db.execute('INSERT OR IGNORE INTO snapshots VALUES (?,?,?)',
                       (token, json.dumps(scope, sort_keys=True), json.dumps(settings)))
    finally:
        db.close()


def lookup(root, token, scope):
    db = connection(root)
    try:
        row = db.execute('SELECT scope, settings FROM snapshots WHERE token=?', (token,)).fetchone()
        if row is None or json.loads(row[0]) != scope:
            return None
        return json.loads(row[1])
    finally:
        db.close()
