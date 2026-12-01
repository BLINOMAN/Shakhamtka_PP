import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4


def now():
    return datetime.now(timezone.utc).isoformat()


def uid():
    return uuid4().hex


class Store:
    """Connection per operation, WAL, explicit atomic application mutations."""
    def __init__(self, path):
        self.path = str(path)
        self.lock = threading.RLock()
        with self.connection() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS entities (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, project_id TEXT NOT NULL,
                payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS entity_scope ON entities(kind, project_id);
            CREATE TABLE IF NOT EXISTS fragments (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL, version_id TEXT NOT NULL,
                page INTEGER NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS fragment_scope ON fragments(project_id,version_id,page);
            PRAGMA user_version=1;
            ''')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def put(self, kind, item):
        with self.lock, self.connection() as db:
            db.execute('INSERT OR REPLACE INTO entities VALUES(?,?,?,?)',
                       (item['id'], kind, item.get('project_id', item['id']), json.dumps(item, ensure_ascii=False)))
        return item

    def get(self, kind, item_id, project_id=None):
        with self.connection() as db:
            row = db.execute('SELECT payload FROM entities WHERE id=? AND kind=?', (item_id, kind)).fetchone()
        if not row:
            return None
        item = json.loads(row[0])
        if project_id is not None and item.get('project_id', item['id']) != project_id:
            return None
        return item

    def list(self, kind, project_id=None):
        with self.connection() as db:
            if project_id is None:
                rows = db.execute('SELECT payload FROM entities WHERE kind=? ORDER BY rowid', (kind,)).fetchall()
            else:
                rows = db.execute('SELECT payload FROM entities WHERE kind=? AND project_id=? ORDER BY rowid', (kind, project_id)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def page_fragments(self, project_id, version_id, page, fragments, overview=None):
        with self.lock, self.connection() as db:
            db.execute('DELETE FROM fragments WHERE project_id=? AND version_id=? AND page=?', (project_id, version_id, page))
            if overview is not None:
                db.execute('INSERT OR REPLACE INTO entities VALUES(?,?,?,?)', (overview['id'], 'page', project_id, json.dumps(overview, ensure_ascii=False)))
            db.executemany('INSERT INTO fragments VALUES(?,?,?,?,?)', [
                (f['id'], project_id, version_id, page, json.dumps(f, ensure_ascii=False)) for f in fragments])

    def clear_fragments(self, project_id, version_id):
        with self.lock, self.connection() as db:
            db.execute('DELETE FROM fragments WHERE project_id=? AND version_id=?', (project_id, version_id))

    def fragments(self, project_id, version_ids):
        # Stream one version at a time; do not load a whole project into memory.
        with self.connection() as db:
            for version_id in version_ids:
                cursor = db.execute('SELECT payload FROM fragments WHERE project_id=? AND version_id=? ORDER BY page,rowid', (project_id, version_id))
                for row in cursor:
                    yield json.loads(row[0])
