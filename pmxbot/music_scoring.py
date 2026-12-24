"""Adaptive selection, generation outcomes and image votes in the music library."""

import json
import math
import random
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from .music import normalize


@dataclass(frozen=True)
class Settings:
    recent_quote_minutes: int = 15
    recent_quote_probability: float = 0.8
    community_feedback_weight: float = 0.35
    safety_penalty_weight: float = 0.60
    minimum_selection_weight: float = 0.05

    @classmethod
    def parse(cls, values):
        if values.keys() != asdict(cls()).keys():
            raise ValueError('Provide exactly one value for each setting.')
        parsed = {}
        for key, value in values.items():
            label = key.replace('_', ' ').capitalize()
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f'{label} must be a number.') from None
            if isinstance(value, bool) or not math.isfinite(number):
                raise ValueError(f'{label} must be a finite number.')
            if key == 'recent_quote_minutes':
                if not number.is_integer() or not 1 <= number <= 1440:
                    raise ValueError('Choose a whole number of minutes from 1 to 1440.')
                number = int(number)
            elif key.endswith('_probability'):
                if not 0 <= number <= 1:
                    raise ValueError(f'{label} must be between 0 and 1.')
            elif key == 'minimum_selection_weight':
                if not 0.0001 <= number <= 1:
                    raise ValueError(
                        'Minimum selection weight must be between 0.0001 and 1.'
                    )
            elif not 0 <= number <= 10:
                raise ValueError(f'{label} must be between 0 and 10.')
            parsed[key] = number
        return cls(**parsed)

    @classmethod
    def load(cls, db):
        row = db.execute('SELECT settings FROM music_scoring WHERE id = 1').fetchone()
        if not row:
            return cls()
        saved = json.loads(row[0])
        # Ignore obsolete catalog settings while preserving shared weights.
        return cls.parse(
            {key: saved.get(key, default) for key, default in asdict(cls()).items()}
        )

    def save(self, db):
        values = asdict(self)
        self.parse(values)
        db.execute(
            '''INSERT INTO music_scoring VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET settings = excluded.settings''',
            (json.dumps(values),),
        )


def initialize(db):
    """Run inside MusicLibrary's migration transaction, including empty catalogs."""
    if 'created_at' not in {row[1] for row in db.execute('PRAGMA table_info(albums)')}:
        db.execute('ALTER TABLE albums ADD COLUMN created_at TEXT')
        # SQLite cannot add a nonconstant default to a populated table.
        db.execute(
            '''CREATE TRIGGER album_creation_time AFTER INSERT ON albums
            WHEN NEW.created_at IS NULL BEGIN
            UPDATE albums SET created_at = CURRENT_TIMESTAMP WHERE id = NEW.id;
            END'''
        )
    db.execute(
        '''CREATE TABLE IF NOT EXISTS music_scoring (
        id INTEGER PRIMARY KEY CHECK(id = 1), settings TEXT NOT NULL)'''
    )
    db.execute(
        '''CREATE TABLE IF NOT EXISTS music_selections (
        album_id INTEGER PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE,
        last_selected TEXT NOT NULL)'''
    )
    db.execute(
        '''CREATE TABLE IF NOT EXISTS music_attempts (
        id INTEGER PRIMARY KEY, album_id INTEGER REFERENCES albums(id) ON DELETE CASCADE,
        cache_key TEXT NOT NULL, image_id INTEGER, source TEXT NOT NULL,
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        completed_at TEXT, outcome TEXT, provider_error_code TEXT)'''
    )
    db.execute(
        'CREATE INDEX IF NOT EXISTS attempts_by_album ON music_attempts(album_id)'
    )
    db.execute(
        '''CREATE TABLE IF NOT EXISTS music_votes (
        image_id INTEGER NOT NULL REFERENCES image_cache(id) ON DELETE CASCADE,
        account TEXT NOT NULL, vote INTEGER NOT NULL CHECK(vote IN (-1, 1)),
        PRIMARY KEY(image_id, account))'''
    )


@contextmanager
def attempt(db, inputs, key, source):
    """Bracket only a real provider call on the cache's autocommit connection."""
    if inputs is None:
        yield None
        return
    identifier = db.execute(
        'INSERT INTO music_attempts(album_id, cache_key, source) VALUES (?, ?, ?)',
        (inputs['album_id'] or None, key, source),
    ).lastrowid
    outcome, code = 'success', None
    try:
        yield identifier
    except Exception as error:
        outcome = getattr(error, 'failure_category', 'unknown_failure')
        code = getattr(error, 'provider_error_code', None)
        raise
    finally:
        db.execute(
            '''UPDATE music_attempts SET completed_at = CURRENT_TIMESTAMP,
            outcome = ?, provider_error_code = ? WHERE id = ?''',
            (outcome, code, identifier),
        )


def vote(db, image_id, account, action):
    """Read or change one account's vote on an existing album image."""
    if (
        not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='image_cache'"
        ).fetchone()
        or not db.execute(
            'SELECT 1 FROM image_cache JOIN album_images USING(cache_key) WHERE id = ?',
            (image_id,),
        ).fetchone()
    ):
        raise LookupError('Unknown album image.')
    if action != 'score':
        if not account:
            raise ValueError('Voting requires a verified IRC account.')
        account = account.casefold()
        if action == 'unvote':
            db.execute(
                'DELETE FROM music_votes WHERE image_id = ? AND account = ?',
                (image_id, account),
            )
        else:
            db.execute(
                '''INSERT INTO music_votes VALUES (?, ?, ?)
                ON CONFLICT(image_id, account) DO UPDATE SET vote = excluded.vote''',
                (image_id, account, {'up': 1, 'down': -1}[action]),
            )
    return db.execute(
        '''SELECT count(CASE WHEN vote = 1 THEN 1 END),
        count(CASE WHEN vote = -1 THEN 1 END) FROM music_votes WHERE image_id = ?''',
        (image_id,),
    ).fetchone()


def quote_entries(db, configured):
    """Use the same normalized labels in the music draw and creation form."""
    libraries = {
        key.lower(): value
        for key, value in (
            configured.items() if isinstance(configured, Mapping) else ()
        )
        if isinstance(key, str) and isinstance(value, str) and value.strip()
    }
    entries = {'band': {}, 'album': {}}
    columns = {row[1] for row in db.execute('PRAGMA table_info(quotes)')}
    if not columns:
        return entries
    # The viewer can open a legacy library before the bot upgrades it.
    date = 'added_at' if 'added_at' in columns else 'NULL'
    for kind, quotes in entries.items():
        for text, added_at in db.execute(
            f'SELECT quote, {date} FROM quotes WHERE library = ? ORDER BY quoteid',
            (libraries.get(kind, kind),),
        ):
            key = normalize(text) if text else ''
            if key:
                quotes.setdefault(key, {'text': text.strip(), 'added_at': added_at})
    return entries


def quote_pools(db, settings, configured):
    """Credit each image's votes and rejections equally to both quote libraries."""
    entries = quote_entries(db, configured)
    for quotes in entries.values():
        for quote in quotes.values():
            quote.update(up=0, down=0, safety=0, last_selected=None)
    votes = {}
    if db.execute('SELECT 1 FROM music_votes LIMIT 1').fetchone():
        for album_id, up, down in db.execute(
            """SELECT album_id, sum(vote = 1), sum(vote = -1)
            FROM music_votes JOIN image_cache ON image_cache.id = music_votes.image_id
            JOIN album_images USING(cache_key) GROUP BY album_id"""
        ):
            votes[album_id] = up, down
    for album_id, artist, title, safety, last in db.execute(
        """SELECT albums.id, normalized_name, normalized_title, count(m.id), last_selected
        FROM albums JOIN artists ON artists.id = albums.artist_id
        LEFT JOIN music_attempts m ON m.album_id = albums.id AND m.outcome = 'safety_rejection'
        LEFT JOIN music_selections s ON s.album_id = albums.id GROUP BY albums.id"""
    ):
        up, down = votes.get(album_id, (0, 0))
        for quote in (entries['band'].get(artist), entries['album'].get(title)):
            if quote is None:
                continue
            quote['up'] += up
            quote['down'] += down
            quote['safety'] += safety
            if last and last > (quote['last_selected'] or ''):
                quote['last_selected'] = last

    start, now = db.execute(
        "SELECT datetime('now', ?), CURRENT_TIMESTAMP",
        (f'-{settings.recent_quote_minutes} minutes',),
    ).fetchone()
    pools = {kind: list(quotes.values()) for kind, quotes in entries.items()}
    for pool in pools.values():
        _set_chances(pool, settings, start, now)
    return pools


def _set_chances(pool, settings, start, now):
    """Mix the usual weighted draw with a uniform draw among waiting quotes."""
    for quote in pool:
        added = quote['added_at'] or ''
        quote['waiting'] = (
            start <= added <= now and (quote['last_selected'] or '') < added
        )
        # Two prior votes on each side temper small samples and bound feedback.
        up, down = quote['up'], quote['down']
        quote['feedback'] = (up - down) / (up + down + 4)
        adjustment = settings.community_feedback_weight * quote['feedback']
        penalty = max(-adjustment, 0) + settings.safety_penalty_weight * quote['safety']
        quote['weight'] = max(
            settings.minimum_selection_weight, (1 + max(adjustment, 0)) / (1 + penalty)
        )
    waiting = sum(q['waiting'] for q in pool)
    boost = settings.recent_quote_probability if waiting else 0
    total = sum(q['weight'] for q in pool)
    for quote in pool:
        quote['chance'] = (1 - boost) * quote['weight'] / total
        if quote['waiting']:
            quote['chance'] += boost / waiting


def draw(pool, rng=random):
    """Draw one quote using exactly the chances shown in the admin preview."""
    return rng.choices(pool, weights=[q['chance'] for q in pool])[0]['text']


def selected(db, album_id):
    db.execute(
        '''INSERT INTO music_selections VALUES (?, CURRENT_TIMESTAMP)
        ON CONFLICT(album_id) DO UPDATE SET last_selected = CURRENT_TIMESTAMP''',
        (album_id,),
    )
