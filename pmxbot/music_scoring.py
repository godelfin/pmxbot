"""Adaptive selection, generation outcomes and image votes in the music library."""

import json
import math
import random
from contextlib import contextmanager
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Settings:
    new_album_window_days: int = 30
    new_album_selection_probability: float = 0.667
    established_album_selection_probability: float = 0.333
    reliability_weight: float = 0.40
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
            if key == 'new_album_window_days':
                if not number.is_integer() or not 1 <= number <= 3650:
                    raise ValueError('Choose a whole number of days from 1 to 3650.')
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
        settings = cls(**parsed)
        if not math.isclose(
            settings.new_album_selection_probability
            + settings.established_album_selection_probability,
            1,
            rel_tol=1e-12,
        ):
            raise ValueError('The two pool probabilities must add up to 1.')
        return settings

    @classmethod
    def load(cls, db):
        row = db.execute('SELECT settings FROM music_scoring WHERE id = 1').fetchone()
        return cls.parse(json.loads(row[0])) if row else cls()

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


def image_score(up, down):
    return (up - down) / (up + down + 4)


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


def diagnostics(db, settings):
    """One row per release. Aggregate votes and attempts separately to avoid fan-out."""
    feedback = {}
    if db.execute('SELECT 1 FROM music_votes LIMIT 1').fetchone():
        for album_id, up, down in db.execute(
            '''
            SELECT album_id, sum(vote = 1), sum(vote = -1)
            FROM music_votes JOIN image_cache ON image_cache.id = music_votes.image_id
            JOIN album_images USING(cache_key) GROUP BY album_id, image_id'''
        ):
            totals = feedback.setdefault(album_id, {'up': 0, 'down': 0, 'scores': []})
            totals['up'] += up
            totals['down'] += down
            totals['scores'].append(image_score(up, down))
    rows = db.execute(
        '''
        SELECT albums.id, artists.name AS artist, title, albums.created_at,
            julianday('now') - julianday(albums.created_at) BETWEEN 0 AND ? AS fresh,
            last_selected, count(m.id) AS attempts,
            coalesce(sum(outcome = 'success'), 0) AS successes,
            coalesce(sum(outcome = 'invalid_request'), 0) AS invalid,
            coalesce(sum(outcome = 'safety_rejection'), 0) AS safety
        FROM albums JOIN artists ON artists.id = albums.artist_id
        LEFT JOIN music_attempts m ON m.album_id = albums.id
        LEFT JOIN music_selections s ON s.album_id = albums.id
        GROUP BY albums.id ORDER BY albums.id''',
        (settings.new_album_window_days,),
    )
    result = []
    for row in rows:
        votes = feedback.get(row['id'], {'up': 0, 'down': 0, 'scores': []})
        scores = votes['scores']
        community = sum(scores) / len(scores) if scores else 0
        successes, invalid, safety = row['successes'], row['invalid'], row['safety']
        reliability = (successes - invalid) / (successes + invalid + 4)
        penalty = safety / (safety + 4)
        weight = max(
            settings.minimum_selection_weight,
            1
            + settings.reliability_weight * reliability
            + settings.community_feedback_weight * community
            - settings.safety_penalty_weight * penalty,
        )
        result.append(
            dict(
                row,
                fresh=bool(row['fresh']),
                up=votes['up'],
                down=votes['down'],
                reliability=reliability,
                community=community,
                penalty=penalty,
                weight=weight,
            )
        )
    return result


class Selection:
    """Snapshot shared by live draws and the read-only probability preview."""

    def __init__(self, rows, settings):
        self.pools = {True: [], False: []}
        for row in rows:
            self.pools[row['fresh']].append(row)
        self.probability = settings.new_album_selection_probability
        if not all(self.pools.values()):
            self.probability = float(bool(self.pools[True]))
        for fresh, pool in self.pools.items():
            share = self.probability if fresh else 1 - self.probability
            total = sum(row['weight'] for row in pool)
            for row in pool:
                row['chance'] = share * row['weight'] / total

    def draw(self, rng=random):
        pool = self.pools[rng.random() < self.probability]
        if pool:
            return rng.choices(pool, weights=[row['weight'] for row in pool])[0]


def select_album(db, rng=random):
    settings = Settings.load(db)
    return Selection(diagnostics(db, settings), settings).draw(rng)


def selected(db, album_id):
    db.execute(
        '''INSERT INTO music_selections VALUES (?, CURRENT_TIMESTAMP)
        ON CONFLICT(album_id) DO UPDATE SET last_selected = CURRENT_TIMESTAMP''',
        (album_id,),
    )
