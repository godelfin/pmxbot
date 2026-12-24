"""OpenAI image generation with a persistent local cache and Cloudflare R2 hosting."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import mimetypes
import os
import queue
import re
import socket
import sqlite3
import tempfile
import threading
import unicodedata
import uuid
from collections.abc import Mapping
from contextlib import closing
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urlsplit

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image, ImageOps

import pmxbot

from . import music_scoring, quotes, urls
from .core import SwitchChannel, command, execdelay
from .music import MusicLibrary, generate_album_image

log = logging.getLogger(__name__)
_busy = threading.BoundedSemaphore(3)
_results: queue.Queue[tuple[str, str]] = queue.Queue()
# Commands and result delivery run on the bot thread. Keep provider load bounded.
_pending: queue.Queue[dict] = queue.Queue(maxsize=10)


class ImageError(Exception):
    """An error safe to display in IRC (no provider response or credentials)."""


class GenerationError(ImageError):
    """Keep structured classifications separate from display diagnostics."""

    def __init__(self, message, category, code=None):
        super().__init__(message)
        self.failure_category = category
        self.provider_error_code = code


def generation_error(message, status=None, body=None, timeout=False):
    error = body.get('error') if isinstance(body, dict) else None
    error = error if isinstance(error, dict) else {}
    codes = (error.get('code'), error.get('type'))
    safety = (
        'moderation_blocked',
        'content_policy_violation',
        'content_filter',
        'safety_rejection',
    )
    if timeout or status in (408, 504):
        return GenerationError(message, 'timeout')
    if status == 429 or 'rate_limit_exceeded' in codes:
        return GenerationError(
            message,
            'rate_limit',
            'rate_limit_exceeded' if 'rate_limit_exceeded' in codes else None,
        )
    if type(status) is int and status >= 500:
        return GenerationError(message, 'provider_error')
    for code in safety:
        if code in codes:
            return GenerationError(message, 'safety_rejection', code)
    if status in (400, 422) or 'invalid_request_error' in codes:
        return GenerationError(message, 'invalid_request')
    return GenerationError(message, 'provider_error')


def generation_metadata(image):
    """Read optional metadata without reinterpreting legacy image identifiers."""
    try:
        value = json.loads(image.get('generation_metadata_json') or '{}')
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def response_reference(image):
    metadata = generation_metadata(image)
    identifier = metadata.get('response_id')
    if (
        metadata.get('api') == 'responses'
        and metadata.get('store') is True
        and isinstance(identifier, str)
        and re.fullmatch(r'resp_[A-Za-z0-9_-]+', identifier)
    ):
        return identifier
    return None


def normalize_prompt(prompt):
    return ' '.join(unicodedata.normalize('NFKC', prompt).split()).casefold()


def openai_error_message(response, secrets=()):
    """Read only allowlisted diagnostics; never stringify an exception or body."""
    fallback = 'OpenAI request failed; please try again later.'

    def safe(value, token=False):
        if not isinstance(value, str) or not value or len(value) > 400:
            return None
        if any(secret and secret in value for secret in secrets):
            return None
        # Reject credentials, dumps, binary payloads and multiline diagnostics.
        if re.search(
            r'authorization|bearer|cookie|api[ _-]?key|secret|password|'
            r'credential|sk-|base64|b64_json|data:image|traceback|'
            r'[A-Za-z0-9+/=]{80,}|[\r\n\x00-\x1f\x7f]|[{}<>]',
            value,
            re.IGNORECASE,
        ):
            return None
        if token and not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', value):
            return None
        return value

    details = []
    message = None
    try:
        status = getattr(response, 'status_code', None)
        if type(status) is int and 400 <= status <= 599:
            details.append(f'HTTP {status}')
        try:
            body = response.json()
        except (ValueError, AttributeError):
            body = None
        error = body.get('error') if isinstance(body, dict) else None
        if isinstance(error, dict):
            for name in ('code', 'type'):
                value = safe(error.get(name), token=True)
                if value:
                    details.append(f'{name}={value}')
            message = safe(error.get('message'))
        headers = getattr(response, 'headers', {})
        for header, label in (
            ('x-request-id', 'request_id'),
            ('Retry-After', 'retry_after'),
        ):
            value = safe(headers.get(header), token=True)
            if value:
                details.append(f'{label}={value}')
    except Exception:
        # Diagnostic extraction must never replace the original request failure.
        pass
    if not details and not message:
        return fallback
    suffix = f" ({', '.join(details)})" if details else ''
    return f'OpenAI image request failed{suffix}' + (f': {message}' if message else '.')


def post_json(url, provider, **kwargs):
    response = None
    try:
        response = requests.post(url, **kwargs)
        response.raise_for_status()
        body = response.json()
        if provider == 'OpenAI' and isinstance(body, dict):
            if isinstance(body.get('error'), dict) and any(
                body['error'].get(key) for key in ('type', 'code')
            ):
                raise generation_error('OpenAI image request failed.', body=body)
            details = body.get('incomplete_details')
            if isinstance(details, dict) and details.get('reason') == 'content_filter':
                raise GenerationError(
                    'OpenAI image request was filtered.',
                    'safety_rejection',
                    'content_filter',
                )
        return body
    except (requests.RequestException, ValueError) as exc:
        message = f'{provider} request failed; please try again later.'
        if provider == 'OpenAI':
            # requests.Response is falsey on HTTP errors; test explicitly for None.
            error_response = getattr(exc, 'response', None)
            if error_response is not None:
                response = error_response
            authorization = kwargs.get('headers', {}).get('Authorization', '')
            message = openai_error_message(
                response, secrets=(authorization, authorization.split(' ', 1)[-1])
            )
            # exc_info would also print arbitrary exception text and chained causes.
            log.warning('%s', message)
            try:
                body = response.json() if response is not None else None
            except Exception:
                # A malformed error body cannot replace the original diagnostic.
                body = None
            raise generation_error(
                message,
                getattr(response, 'status_code', None),
                body,
                isinstance(exc, requests.Timeout),
            ) from exc
        raise ImageError(message) from exc


def initialize_image_records(db):
    """Initialize image storage and migrate existing records in place."""
    db.execute(
        '''CREATE TABLE IF NOT EXISTS image_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cache_key TEXT NOT NULL UNIQUE, prompt TEXT NOT NULL,
            normalized_prompt TEXT NOT NULL, settings_json TEXT NOT NULL,
            local_filename TEXT NOT NULL, hosted_url TEXT, thumb_url TEXT,
            host TEXT NOT NULL DEFAULT 'r2', host_metadata_json TEXT,
            generation_metadata_json TEXT NOT NULL, requested_by TEXT,
            channel TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            uploaded_at TEXT, last_accessed_at TEXT,
            hit_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
            parent_image_id INTEGER REFERENCES image_cache(id)
        )'''
    )

    # CREATE above obtains the schema write lock for fresh databases. Serialize
    # migration checks too, including connections in autocommit mode.
    db.execute('SAVEPOINT image_ancestry')
    try:
        db.execute('UPDATE image_cache SET id = id WHERE 0')
        columns = {row[1] for row in db.execute('PRAGMA table_info(image_cache)')}
        if 'thumb_url' not in columns:
            db.execute('ALTER TABLE image_cache ADD COLUMN thumb_url TEXT')
        if 'parent_image_id' not in columns:
            db.execute(
                'ALTER TABLE image_cache ADD COLUMN '
                'parent_image_id INTEGER REFERENCES image_cache(id)'
            )
        db.execute(
            '''CREATE TRIGGER IF NOT EXISTS image_ancestry_insert
            AFTER INSERT ON image_cache WHEN NEW.parent_image_id IS NOT NULL
            BEGIN
                SELECT RAISE(ABORT, 'Invalid image parent')
                WHERE NOT EXISTS (
                    SELECT 1 FROM image_cache WHERE id = NEW.parent_image_id
                );
                SELECT RAISE(ABORT, 'Image ancestry cycle') WHERE NEW.id IN (
                    WITH RECURSIVE ancestors(id) AS (
                        SELECT NEW.parent_image_id
                        UNION
                        SELECT image_cache.parent_image_id FROM image_cache
                        JOIN ancestors ON image_cache.id = ancestors.id
                        WHERE image_cache.parent_image_id IS NOT NULL
                    ) SELECT id FROM ancestors
                );
            END'''
        )
        db.execute(
            '''CREATE TRIGGER IF NOT EXISTS image_ancestry_replace
            BEFORE INSERT ON image_cache
            WHEN EXISTS (SELECT 1 FROM image_cache WHERE id = NEW.id)
            OR EXISTS (SELECT 1 FROM image_cache WHERE cache_key = NEW.cache_key
                AND parent_image_id IS NOT NEW.parent_image_id)
            BEGIN SELECT RAISE(ABORT, 'Image ID is already persisted'); END'''
        )
        db.execute(
            '''CREATE TRIGGER IF NOT EXISTS image_ancestry_update
            BEFORE UPDATE OF parent_image_id, id ON image_cache
            WHEN NEW.parent_image_id IS NOT OLD.parent_image_id OR NEW.id != OLD.id
            BEGIN SELECT RAISE(ABORT, 'Image ancestry is immutable'); END'''
        )
        db.execute(
            '''CREATE TRIGGER IF NOT EXISTS image_ancestry_delete
            BEFORE DELETE ON image_cache
            WHEN EXISTS (SELECT 1 FROM image_cache WHERE parent_image_id = OLD.id)
            BEGIN SELECT RAISE(ABORT, 'Image has children'); END'''
        )
    except Exception:
        db.execute('ROLLBACK TO image_ancestry')
        raise
    finally:
        db.execute('RELEASE image_ancestry')


def image_database_path(config):
    """Resolve shared persistent SQLite storage without provider configuration."""
    database_uri = config.get('database', 'sqlite:pmxbot.sqlite')
    parsed = urlsplit(database_uri)
    if parsed.scheme != 'sqlite' and not (
        not parsed.scheme and database_uri.endswith('.sqlite')
    ):
        raise ImageError('Image caching requires a SQLite main bot database.')
    if not parsed.path or parsed.path == ':memory:':
        raise ImageError(
            'Image caching requires a persistent SQLite main bot database.'
        )
    # Match SQLiteStorage's URI path handling; only the connection is separate,
    # because the image worker cannot use the IRC thread's SQLite connection.
    # Python 3.8 on Windows can leave a nonexistent relative path unresolved.
    return Path(parsed.path).absolute().resolve()


class ImageCache:
    def __init__(self, config):
        self.directory = (
            Path(config.get('images_directory', 'images')).expanduser().resolve()
        )
        self.database = image_database_path(config)
        self.settings = {
            'model': config.get('images_model', 'gpt-image-1'),
            'size': config.get('images_size', '1024x1024'),
            'quality': config.get('images_quality', 'low'),
            'moderation': 'low',
            'output_format': 'png',
        }
        self.image_api = config.get('image_api', 'images')
        if self.image_api not in ('images', 'responses'):
            raise ImageError('image_api must be images or responses.')
        self.responses_model = config.get('responses_model')
        self.responses_store = config.get('responses_store', True)
        if self.image_api == 'responses':
            if (
                not isinstance(self.responses_model, str)
                or not self.responses_model.strip()
            ):
                raise ImageError(
                    'Configure responses_model with an image-tool-capable model.'
                )
            if type(self.responses_store) is not bool:
                raise ImageError('responses_store must be true or false.')
        self._credentials(config)

    def continuation_capability(self, image):
        """Local eligibility only: remote retention/access is checked by OpenAI."""
        metadata = generation_metadata(image)
        if metadata.get('api') != 'responses':
            return False, (
                'Responses continuation unavailable: this image uses the Images API.'
                if metadata.get('api') == 'images'
                else 'Responses continuation unavailable: this legacy image has no Responses context.'
            )
        if not response_reference(image):
            return (
                False,
                'Responses continuation unavailable: no stored response context.',
            )
        if self.image_api != 'responses':
            return (
                False,
                'Responses continuation unavailable: configure image_api: responses.',
            )
        return True, (
            'Responses continuation available from this image, subject to OpenAI context retention '
            'and project access.'
        )

    def variation_capability(self, image):
        if self.image_api == 'responses':
            return self.continuation_capability(image)
        if (
            not self.settings['model'].startswith('gpt-image-')
            and self.settings['model'] != 'chatgpt-image-latest'
        ):
            return (
                False,
                'Images variation unavailable: configure a GPT Image editing model.',
            )
        try:
            present = Path(image['local_filename'] or '').is_file()
        except OSError:
            present = False
        if not present:
            return (
                False,
                'Images variation unavailable: the source PNG is missing or unreadable.',
            )
        return True, 'Images variation available using the saved source PNG.'

    def stage_album_image(self, prompt, key, inputs, nick='', channel=''):
        """Save recoverable artwork before a new album is published by its job.

        The durable job supplies a stable key so persistence/hosting retries reuse
        the saved original. Album association is committed with album creation.
        """
        return self._get(prompt, nick, channel, key, inputs=inputs)

    def create_image(self, prompt, nick='', channel='', *, inputs):
        """Explicit standalone request: fresh key, no source or Responses context."""
        key = uuid.uuid4().hex
        self._get(prompt, nick, channel, key, inputs=inputs, link_album=True)
        with closing(self.read_connection()) as db:
            return dict(
                db.execute(
                    'SELECT * FROM image_cache WHERE cache_key = ?', (key,)
                ).fetchone()
            )

    def vary_image(self, source_image_id, prompt, nick='', channel='', *, inputs):
        if self.image_api == 'responses':
            return self.continue_image(
                source_image_id, prompt, nick, channel, inputs=inputs
            )
        if type(source_image_id) is not int or not 0 < source_image_id <= 2**63 - 1:
            raise ImageError('Invalid source image ID.')
        try:
            source = self.get_image(source_image_id)
        except LookupError:
            raise ImageError('Unknown source image ID.') from None
        except (sqlite3.Error, OSError):
            raise ImageError(
                'Could not read the source; check image storage.'
            ) from None
        available, message = self.variation_capability(source)
        if not available:
            raise ImageError(message)
        key = uuid.uuid4().hex
        try:
            self._get(
                prompt,
                nick,
                channel,
                key,
                source_image_id,
                inputs=inputs,
                source_filename=source['local_filename'],
            )
            with closing(self.read_connection()) as db:
                return dict(
                    db.execute(
                        'SELECT * FROM image_cache WHERE cache_key = ?', (key,)
                    ).fetchone()
                )
        except (sqlite3.Error, OSError):
            raise ImageError(
                'Could not save the variation; check image storage.'
            ) from None

    def _credentials(self, config):
        self.openai_key = config.get('openai_api_key') or os.environ.get(
            'OPENAI_API_KEY'
        )
        self.r2 = {
            name: config.get('r2_' + name) or os.environ.get('R2_' + name.upper(), '')
            for name in (
                'endpoint_url',
                'access_key_id',
                'secret_access_key',
                'bucket',
                'public_url',
            )
        }

    def destination(self, key):
        for name in ('endpoint_url', 'bucket', 'public_url'):
            if not self.r2[name]:
                raise ImageError(
                    f'Configure R2_{name.upper()} before generating images.'
                )
        for name in ('endpoint_url', 'public_url'):
            url = self.r2[name]
            parsed = urlsplit(url)
            if (
                parsed.scheme != 'https'
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or any(char.isspace() for char in url)
            ):
                raise ImageError(
                    f'R2_{name.upper()} must be an HTTPS URL without credentials, query, or fragment.'
                )
        return {
            'endpoint_url': self.r2['endpoint_url'].rstrip('/'),
            'bucket': self.r2['bucket'],
            'key': f'{key}.png',
        }

    def cache_key(self, prompt):
        value = dict(self.settings, prompt=normalize_prompt(prompt), version=1)
        if self.image_api == 'responses':
            value.update(
                api='responses',
                responses_model=self.responses_model,
                store=self.responses_store,
                prompt=prompt,
                version=2,
            )
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def connect(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.database), timeout=20, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys = ON')
            initialize_image_records(db)
        except Exception:
            db.close()
            raise
        return db

    def read_connection(self):
        """Open existing storage without schema initialization or filesystem writes."""
        if not self.database.is_file():
            raise LookupError('Unknown image ID')
        db = sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True, timeout=20)
        db.row_factory = sqlite3.Row
        return db

    def get_image(self, image_id):
        """Return a persisted image record without generating or mutating storage."""
        with closing(self.read_connection()) as db:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            row = (
                db.execute(
                    'SELECT * FROM image_cache WHERE id = ?', (image_id,)
                ).fetchone()
                if 'image_cache' in tables
                else None
            )
            if row is None:
                raise LookupError('Unknown image ID')
            return dict(row)

    def get_album_page(self, album_id, source_image_id=None, user_id=None):
        """Read an album and its resolved default artwork without modifying storage."""
        with closing(self.read_connection()) as db:
            db.execute('BEGIN')
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not {'albums', 'artists'} <= tables:
                raise LookupError('Unknown album ID')
            row = db.execute(
                '''SELECT albums.*, artists.name AS artist_name,
                artists.genre AS artist_genre,
                artists.description AS artist_description
                FROM albums JOIN artists ON artists.id = albums.artist_id
                WHERE albums.id = ?''',
                (album_id,),
            ).fetchone()
            if row is None:
                raise LookupError('Unknown album ID')
            from .favorites import resolve_album_artwork

            choice = resolve_album_artwork(
                db, [album_id], user_id, source_image_id
            ).get(album_id)
            image = choice.image if choice else None
            if source_image_id is not None and (
                image is None or image['id'] != source_image_id
            ):
                raise LookupError('Unknown source image ID')
            album = dict(row)
            album['favorite_image_id'] = choice.favorite_image_id if choice else None
            return album, image

    def list_albums(self):
        """Read all album titles and bands without initializing storage."""
        if not self.database.is_file():
            return []
        with closing(self.read_connection()) as db:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not {'albums', 'artists'} <= tables:
                return []
            return [
                dict(row)
                for row in db.execute(
                    '''SELECT albums.id, albums.title, artists.name AS artist_name
                    FROM albums JOIN artists ON artists.id = albums.artist_id
                    ORDER BY artists.normalized_name, albums.normalized_title,
                    albums.id'''
                )
            ]

    def generation_leaderboard(self, limit=10):
        """Count persisted generations linked to albums, using historical requesters."""
        if not self.database.is_file():
            return []
        with closing(self.read_connection()) as db:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not {'albums', 'album_images', 'image_cache'} <= tables:
                return []
            # Cache records are written only after successful generation. Hosting
            # errors and cache hits do not change that generation's attribution.
            # EXISTS also avoids counting duplicate historical album links twice.
            return [
                dict(row)
                for row in db.execute(
                    '''SELECT TRIM(requested_by, ?) AS username, COUNT(*) AS image_count
                    FROM image_cache
                    WHERE TRIM(requested_by, ?) != '' AND EXISTS (
                        SELECT 1 FROM album_images JOIN albums
                        ON albums.id = album_images.album_id
                        WHERE album_images.cache_key = image_cache.cache_key
                    )
                    GROUP BY username
                    ORDER BY image_count DESC, username COLLATE BINARY
                    LIMIT ?''',
                    (' \t\r\n\v\f', ' \t\r\n\v\f', limit),
                )
            ]

    def album_image_failures(self, album_id):
        """Read failure history, including databases predating failure logging."""
        with closing(self.read_connection()) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'album_image_failures'"
            ).fetchone():
                return []
            return [
                dict(row)
                for row in db.execute(
                    '''SELECT * FROM album_image_failures WHERE album_id = ?
                    ORDER BY created_at DESC, id DESC''',
                    (album_id,),
                )
            ]

    def album_image_history(self, album_id):
        """Read all linked artwork versions without modifying storage."""
        with closing(self.read_connection()) as db:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not {'album_images', 'image_cache'} <= tables:
                return []
            columns = {row[1] for row in db.execute('PRAGMA table_info(image_cache)')}
            parent = (
                'image_cache.parent_image_id'
                if 'parent_image_id' in columns
                else 'NULL'
            )
            thumbnail = 'image_cache.thumb_url' if 'thumb_url' in columns else 'NULL'
            return [
                dict(row, operation=generation_metadata(dict(row)).get('operation'))
                for row in db.execute(
                    f'''SELECT image_cache.id, image_cache.hosted_url,
                    image_cache.prompt, image_cache.requested_by,
                    image_cache.channel, image_cache.created_at,
                    image_cache.generation_metadata_json,
                    {parent} AS parent_image_id, {thumbnail} AS thumb_url
                    FROM image_cache JOIN album_images USING (cache_key)
                    WHERE album_images.album_id = ?
                    ORDER BY image_cache.created_at DESC, image_cache.id DESC''',
                    (album_id,),
                )
            ]

    def gallery_albums(
        self, page, page_size=24, sort='date_desc', user_id=None, include_nsfw=False
    ):
        """Read one page of albums and their preferred artwork without writes."""
        column, direction = {
            'band': ('artist', 'asc'),
            'album': ('album', 'asc'),
            'date_asc': ('chronology', 'asc'),
            'date_desc': ('chronology', 'desc'),
            'genre': ('genre', 'asc'),
        }[sort]
        return self.catalog_albums(
            page,
            page_size,
            sort=column,
            order=direction,
            user_id=user_id,
            include_nsfw=include_nsfw,
        )

    @staticmethod
    def _collection_query(db, q, artist, album_title, sort, order, include_nsfw=False):
        """Share filtering, sort keys, and deterministic ties with album navigation."""
        columns = {
            'artist': 'artist_sort',
            'album': 'title_sort',
            'chronology': 'created_at',
            'variations': 'image_count',
        }
        direction = {'asc': 'ASC', 'desc': 'DESC'}[order]
        if sort == 'genre':
            ordering = (
                "NULLIF(TRIM(genre), '') IS NULL, "
                f"LOWER(TRIM(genre)) {direction}, "
                f"artist_sort {direction}, title_sort {direction}, id {direction}"
            )
        else:
            ordering = f'{columns[sort]} {direction}, id {direction}'
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if not {'albums', 'artists'} <= tables:
            return None
        db.create_function('casefold', 1, lambda value: value.casefold())
        conditions, values = [], []
        if not include_nsfw:
            db.create_function(
                'is_torta',
                1,
                lambda value: bool(
                    re.search(
                        r'\b(?:tortas?|nalgas?|pawg)\b', value or '', re.IGNORECASE
                    )
                ),
            )
            conditions.append('NOT (is_torta(albums.title) OR is_torta(artists.name))')
        if q:
            conditions.append(
                '(instr(casefold(albums.title), ?) > 0 OR instr(casefold(artists.name), ?) > 0)'
            )
            values.extend([q.casefold(), q.casefold()])
        for column, value in (('artists.name', artist), ('albums.title', album_title)):
            if value:
                conditions.append(f'instr(casefold({column}), ?) > 0')
                values.append(value.casefold())
        source = 'FROM albums JOIN artists ON artists.id = albums.artist_id'
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        artwork = (
            """(SELECT image_cache.{column} FROM image_cache
            JOIN album_images USING (cache_key)
            WHERE album_images.album_id = albums.id
            ORDER BY image_cache.created_at DESC, image_cache.id DESC LIMIT 1)"""
            if {'album_images', 'image_cache'} <= tables
            else 'NULL'
        )
        image_count = (
            """(SELECT COUNT(DISTINCT image_cache.id) FROM image_cache
            JOIN album_images USING (cache_key)
            WHERE album_images.album_id = albums.id)"""
            if {'album_images', 'image_cache'} <= tables
            else '0'
        )
        image_columns = {row[1] for row in db.execute('PRAGMA table_info(image_cache)')}
        thumbnail = (
            artwork.format(column='thumb_url')
            if 'thumb_url' in image_columns
            else 'NULL'
        )
        selection = (
            f'SELECT albums.id, albums.title, albums.genre, artists.name AS artist_name, '
            f'artists.normalized_name AS artist_sort, albums.normalized_title AS title_sort, '
            f'albums.created_at, {image_count} AS image_count, '
            f"{artwork.format(column='hosted_url')} AS hosted_url, {thumbnail} AS thumb_url "
            f'{source}{where}'
        )
        return selection, ordering, source + where, values

    def catalog_albums(
        self,
        page,
        page_size=24,
        q='',
        artist='',
        album_title='',
        sort='chronology',
        order='desc',
        user_id=None,
        include_nsfw=False,
    ):
        """Read a filtered album page and count in one consistent read snapshot."""
        if not self.database.is_file():
            return [], 0
        with closing(self.read_connection()) as db:
            db.execute('BEGIN')
            query = self._collection_query(
                db, q, artist, album_title, sort, order, include_nsfw
            )
            if query is None:
                return [], 0
            selection, ordering, source, values = query
            total = db.execute(f'SELECT COUNT(*) {source}', values).fetchone()[0]
            rows = db.execute(
                f'SELECT * FROM ({selection}) ORDER BY {ordering} LIMIT ? OFFSET ?',
                values + [page_size, (page - 1) * page_size],
            )
            albums = [dict(row) for row in rows]
            from .favorites import resolve_album_artwork

            choices = resolve_album_artwork(
                db, [album['id'] for album in albums], user_id
            )
            for album in albums:
                choice = choices.get(album['id'])
                if choice:
                    album['hosted_url'] = choice.image['hosted_url']
                    album['thumb_url'] = choice.image.get('thumb_url')
            return albums, total

    def album_neighbors(
        self,
        album_id,
        q='',
        artist='',
        album_title='',
        sort='chronology',
        order='desc',
        include_nsfw=False,
    ):
        """Find neighbors across the entire filtered collection, ignoring page limits."""
        empty = dict(previous=None, next=None)
        with closing(self.read_connection()) as db:
            db.execute('BEGIN')
            query = self._collection_query(
                db, q, artist, album_title, sort, order, include_nsfw
            )
            if query is None:
                return empty
            selection, ordering, _, values = query
            row = db.execute(
                f"""WITH collection AS ({selection}), ranked AS (
                SELECT id, LAG(id) OVER (ORDER BY {ordering}) AS previous,
                LEAD(id) OVER (ORDER BY {ordering}) AS next FROM collection)
                SELECT previous, next FROM ranked WHERE id = ?""",
                values + [album_id],
            ).fetchone()
            return dict(row) if row else empty

    def latest_album_image(self, album_id):
        """Return the newest hosted cache entry linked to an existing album."""
        return self.latest_album_image_record(album_id)['hosted_url']

    def latest_album_image_record(self, album_id):
        """Return the newest hosted image record and count its reuse."""
        MusicLibrary(self.database).get_album(album_id)
        with closing(self.connect()) as db:
            row = db.execute(
                '''SELECT image_cache.* FROM image_cache
                JOIN album_images USING (cache_key)
                WHERE album_id = ? AND hosted_url IS NOT NULL AND hosted_url != ''
                ORDER BY image_cache.created_at DESC, image_cache.rowid DESC
                LIMIT 1''',
                (album_id,),
            ).fetchone()
            if row is None:
                raise ImageError(f'No cached image for album #{album_id}.')
            db.execute(
                '''UPDATE image_cache SET hit_count = hit_count + 1,
                last_accessed_at = CURRENT_TIMESTAMP WHERE cache_key = ?''',
                (row['cache_key'],),
            )
            return dict(row)

    def get(self, prompt, nick='', channel='', *, inputs=None):
        return self._get(prompt, nick, channel, self.cache_key(prompt), inputs=inputs)

    def continue_image(
        self, source_image_id, prompt, nick='', channel='', *, inputs=None
    ):
        """Create a distinct child using only the source's Responses reference.

        Returns its numeric image record. No source bitmap is opened or sent.
        Structured album inputs, when supplied, are linked in the insert transaction.
        """
        if type(source_image_id) is not int or not 0 < source_image_id <= 2**63 - 1:
            raise ImageError('Invalid source image ID.')
        try:
            source = self.get_image(source_image_id)
        except LookupError:
            raise ImageError('Unknown source image ID.') from None
        except (sqlite3.Error, OSError):
            raise ImageError(
                'Could not read the source; check image storage.'
            ) from None
        available, message = self.continuation_capability(source)
        if not available:
            raise ImageError(message)
        key = uuid.uuid4().hex
        try:
            self._get(
                prompt,
                nick,
                channel,
                key,
                source_image_id,
                response_reference(source),
                inputs,
            )
            with closing(self.read_connection()) as db:
                row = db.execute(
                    'SELECT * FROM image_cache WHERE cache_key = ?', (key,)
                ).fetchone()
            return dict(row)
        except (sqlite3.Error, OSError):
            raise ImageError(
                'Could not save the continuation; check image storage.'
            ) from None

    def retry_upload(self, image_id):
        """Retry hosting a saved result by ID without replacing Responses context."""
        image = self.get_image(image_id)
        self._get(image['prompt'], '', '', image['cache_key'])
        return self.get_image(image_id)

    def _get(
        self,
        prompt,
        nick,
        channel,
        key,
        parent_image_id=None,
        previous_response_id=None,
        inputs=None,
        source_filename=None,
        link_album=False,
    ):
        if not normalize_prompt(prompt):
            raise ImageError('Usage: !image <prompt>')
        destination = self.destination(key)
        url = self.r2['public_url'].rstrip('/') + '/' + quote(destination['key'])
        thumbnail_destination = dict(destination, key=f'{key}_thumb.jpg')
        thumb_url = (
            self.r2['public_url'].rstrip('/')
            + '/'
            + quote(thumbnail_destination['key'])
        )
        with closing(self.connect()) as db:
            row = db.execute(
                'SELECT * FROM image_cache WHERE cache_key = ?', (key,)
            ).fetchone()
            metadata = json.loads(row['host_metadata_json'] or '{}') if row else {}
            original_hosted = bool(
                row
                and row['host'] == 'r2'
                and row['hosted_url']
                and all(
                    metadata.get(name) == value for name, value in destination.items()
                )
            )
            if original_hosted and row['thumb_url']:
                db.execute(
                    '''UPDATE image_cache SET hit_count = hit_count + 1,
                    hosted_url = ?, thumb_url = ?,
                    last_accessed_at = CURRENT_TIMESTAMP WHERE cache_key = ?''',
                    (url, thumb_url, key),
                )
                return url
            for name in ('access_key_id', 'secret_access_key'):
                if not self.r2[name]:
                    raise ImageError(
                        f'Configure R2_{name.upper()} before generating images.'
                    )
            filename = (
                Path(row['local_filename']) if row else self.directory / f'{key}.png'
            )
            if not row or not filename.is_file():
                if row and row['hosted_url']:
                    raise ImageError(
                        'Saved original is missing; cannot create its thumbnail. '
                        'Restore the original file and retry hosting by image ID.'
                    )
                if row and generation_metadata(dict(row)).get('generation_inputs'):
                    raise ImageError(
                        'Saved variation PNG is missing; refusing to replace immutable artwork.'
                    )
                if row and generation_metadata(dict(row)).get('api') == 'responses':
                    raise ImageError(
                        'Saved Responses image file is missing; refusing to replace its conversation context.'
                    )
                if not self.openai_key:
                    raise ImageError(
                        'Configure OPENAI_API_KEY before generating images.'
                    )
                if (
                    inputs is not None
                    and not db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='music_attempts'"
                    ).fetchone()
                ):
                    # A queued web job can be the first library access after upgrade.
                    MusicLibrary(self.database).connect().close()
                if parent_image_id is not None:
                    source = 'variation'
                elif link_album:
                    source = 'create_new'
                elif inputs is not None and not inputs['album_id']:
                    source = 'manual'
                else:
                    source = 'irc' if channel else 'album'
                with music_scoring.attempt(db, inputs, key, source) as attempt_id:
                    if previous_response_id:
                        image, metadata = self.generate_responses(
                            prompt, previous_response_id
                        )
                    elif source_filename:
                        image, metadata = self.generate_edit(prompt, source_filename)
                    else:
                        image, metadata = self.generate(prompt)
                if inputs is not None:
                    metadata['generation_inputs'] = inputs
                    if link_album or parent_image_id is not None:
                        metadata['operation'] = (
                            'edit' if parent_image_id is not None else 'create_new'
                        )
                filename = self.directory / f'{key}.png'
                db.execute('BEGIN IMMEDIATE')
                try:
                    # Another worker may have populated this key during the API call.
                    existing = db.execute(
                        'SELECT * FROM image_cache WHERE cache_key = ?', (key,)
                    ).fetchone()
                    if (
                        existing
                        and generation_metadata(dict(existing)).get('api')
                        == 'responses'
                    ):
                        raise ImageError(
                            'Responses image is already persisted; repeat the request to reuse it.'
                        )
                    self.save(filename, image)
                    self.persist_image(
                        db,
                        key,
                        prompt,
                        filename,
                        metadata,
                        nick,
                        channel,
                        parent_image_id,
                    )
                    if attempt_id is not None:
                        db.execute(
                            """UPDATE music_attempts SET image_id =
                            (SELECT id FROM image_cache WHERE cache_key = ?) WHERE id = ?""",
                            (key, attempt_id),
                        )
                    if inputs is not None and (
                        link_album or parent_image_id is not None
                    ):
                        db.execute(
                            'INSERT INTO album_images (album_id, cache_key) VALUES (?, ?)',
                            (inputs['album_id'], key),
                        )
                    db.execute('COMMIT')
                except Exception:
                    db.execute('ROLLBACK')
                    raise
            try:
                if not original_hosted:
                    metadata = self.upload(filename, destination)
                    db.execute(
                        '''UPDATE image_cache SET hosted_url = ?, thumb_url = NULL,
                        host_metadata_json = ?, host = 'r2',
                        uploaded_at = CURRENT_TIMESTAMP WHERE cache_key = ?''',
                        (url, json.dumps(metadata), key),
                    )
                thumbnail = self.save_thumbnail(filename, key)
                self.upload(thumbnail, thumbnail_destination)
            except ImageError as exc:
                db.execute(
                    'UPDATE image_cache SET last_error = ? WHERE cache_key = ?',
                    (str(exc), key),
                )
                if parent_image_id is not None or link_album:
                    identifier = db.execute(
                        'SELECT id FROM image_cache WHERE cache_key = ?', (key,)
                    ).fetchone()[0]
                    raise ImageError(
                        f'Image #{identifier} saved locally, but upload failed. Retry hosting by image ID.'
                    ) from None
                raise ImageError(
                    'Image saved locally, but upload failed. Repeat the prompt to retry.'
                ) from None
            db.execute(
                '''UPDATE image_cache SET hosted_url = ?, thumb_url = ?,
                last_accessed_at = CURRENT_TIMESTAMP,
                last_error = NULL WHERE cache_key = ?''',
                (url, thumb_url, key),
            )
            return url

    def persist_image(
        self,
        db,
        key,
        prompt,
        filename,
        metadata,
        nick='',
        channel='',
        parent_image_id=None,
    ):
        """Persist image bytes' metadata; retries retain the original ancestry.

        A supplied parent must already exist. An existing key may only be
        reused with the same parent (or omitted parent for ordinary retries).
        Invalid ancestry raises sqlite3.IntegrityError.
        """
        row = db.execute(
            'SELECT parent_image_id, generation_metadata_json FROM image_cache WHERE cache_key = ?',
            (key,),
        ).fetchone()
        if row is not None:
            if (
                metadata.get('api') == 'responses'
                or generation_metadata(dict(row)).get('api') == 'responses'
                or generation_metadata(dict(row)).get('generation_inputs')
            ):
                raise sqlite3.IntegrityError('Responses image generation is immutable')
            if parent_image_id is not None and row[0] != parent_image_id:
                raise sqlite3.IntegrityError('Image ancestry is immutable')
            parent_image_id = row[0]
        db.execute(
            '''INSERT INTO image_cache
            (cache_key, prompt, normalized_prompt, settings_json,
             local_filename, generation_metadata_json, requested_by, channel, host, parent_image_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'r2', ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                prompt = excluded.prompt,
                normalized_prompt = excluded.normalized_prompt,
                settings_json = excluded.settings_json,
                local_filename = excluded.local_filename,
                generation_metadata_json = excluded.generation_metadata_json,
                hosted_url = NULL, thumb_url = NULL, host_metadata_json = NULL,
                uploaded_at = NULL, last_error = NULL, host = 'r2' ''',
            (
                key,
                prompt,
                normalize_prompt(prompt),
                json.dumps(
                    dict(
                        self.settings,
                        api='responses',
                        responses_model=self.responses_model,
                        store=self.responses_store,
                    )
                    if self.image_api == 'responses'
                    else self.settings
                ),
                str(filename),
                json.dumps(metadata),
                nick,
                str(channel),
                parent_image_id,
            ),
        )

    def generate(self, prompt):
        if self.image_api == 'responses':
            return self.generate_responses(prompt)
        request = dict(self.settings, prompt=prompt, n=1)
        data = post_json(
            'https://api.openai.com/v1/images/generations',
            'OpenAI',
            headers={'Authorization': f'Bearer {self.openai_key}'},
            json=request,
            timeout=(10, 300),
        )
        image, metadata = self.decode_images(data)
        metadata['generation_request'] = request
        return image, metadata

    def generate_edit(self, prompt, source_filename):
        request = dict(self.settings, prompt=prompt, n=1)
        try:
            with open(source_filename, 'rb') as source:
                data = post_json(
                    'https://api.openai.com/v1/images/edits',
                    'OpenAI',
                    headers={'Authorization': f'Bearer {self.openai_key}'},
                    data=request,
                    files={'image[]': ('source.png', source, 'image/png')},
                    timeout=(10, 300),
                )
        except OSError:
            raise ImageError(
                'Could not read the source PNG; check image storage.'
            ) from None
        image, metadata = self.decode_images(data)
        metadata['generation_request'] = request
        return image, metadata

    @staticmethod
    def decode_images(data):
        try:
            item = data['data'][0]
            image = base64.b64decode(item['b64_json'], validate=True)
            if not image.startswith(b'\x89PNG\r\n\x1a\n'):
                raise ValueError('Not a PNG')
            metadata = {key: value for key, value in data.items() if key != 'data'}
            metadata['revised_prompt'] = item.get('revised_prompt')
            metadata['api'] = 'images'
            return image, metadata
        except (KeyError, IndexError, TypeError, ValueError, binascii.Error):
            raise ImageError('OpenAI returned no valid PNG image.') from None

    def generate_responses(self, prompt, previous_response_id=None):
        tool = dict(self.settings, type='image_generation')
        request = dict(
            model=self.responses_model,
            input=prompt,
            tools=[tool],
            tool_choice={'type': 'image_generation'},
            store=self.responses_store,
        )
        if previous_response_id:
            request['previous_response_id'] = previous_response_id
        try:
            data = post_json(
                'https://api.openai.com/v1/responses',
                'OpenAI',
                headers={'Authorization': f'Bearer {self.openai_key}'},
                json=request,
                timeout=(10, 300),
            )
        except ImageError as exc:
            if previous_response_id:
                exc.args = (
                    'Responses continuation failed; its context may be expired, deleted, '
                    'or inaccessible in this project. No source image was uploaded. '
                    + str(exc),
                )
            raise
        try:
            identifier = data['id']
            if not isinstance(identifier, str) or not re.fullmatch(
                r'resp_[A-Za-z0-9_-]+', identifier
            ):
                raise ValueError('Missing response reference')
            if data['status'] != 'completed' or data.get('error'):
                raise ValueError('Incomplete response')
            outputs = data['output']
            if not isinstance(outputs, list):
                raise ValueError('Invalid output')
            candidates = []
            for item in outputs:
                if (
                    not isinstance(item, dict)
                    or item.get('type') != 'image_generation_call'
                    or item.get('status') != 'completed'
                ):
                    continue
                try:
                    image = base64.b64decode(item['result'], validate=True)
                    if image.startswith(b'\x89PNG\r\n\x1a\n') and isinstance(
                        item.get('id'), str
                    ):
                        candidates.append((image, item))
                except (KeyError, TypeError, ValueError, binascii.Error):
                    continue
            if len(candidates) != 1:
                raise ValueError('Requires one unambiguous image')
            image, item = candidates[0]
            metadata = {
                'api': 'responses',
                'generation_request': request,
                'response_id': identifier,
                'previous_response_id': previous_response_id,
                'store': self.responses_store and data.get('store') is True,
                'model': data.get('model'),
                'requested_model': self.responses_model,
                'tool': tool,
                'image_generation_call_id': item['id'],
                'revised_prompt': item.get('revised_prompt'),
                'created': data.get('created_at'),
                'usage': data.get('usage'),
                'image_settings': {
                    name: item[name] for name in self.settings if name in item
                },
            }
            return image, metadata
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise ImageError(
                'OpenAI returned no single completed PNG image with a Responses reference.'
            ) from None

    @staticmethod
    def save(filename, image):
        # Keep partial files out of the cache, even if the process is interrupted.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=filename.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(image)
            temporary.replace(filename)
        finally:
            if temporary and temporary.exists():
                temporary.unlink()

    def save_thumbnail(self, filename, key):
        """Save a square JPEG with the full original fitted on a white canvas."""
        thumbnail = self.directory / f'{key}_thumb.jpg'
        try:
            with Image.open(filename) as original:
                image = ImageOps.exif_transpose(original).convert('RGBA')
                image = ImageOps.contain(
                    image, (512, 512), method=Image.Resampling.LANCZOS
                )
                canvas = Image.new('RGB', (512, 512), 'white')
                offset = ((512 - image.width) // 2, (512 - image.height) // 2)
                canvas.paste(image, offset, image)
                with BytesIO() as output:
                    canvas.save(output, format='JPEG', quality=85)
                    self.save(thumbnail, output.getvalue())
            return thumbnail
        except (OSError, ValueError, Image.DecompressionBombError):
            raise ImageError(
                'Thumbnail creation failed; check the saved original and image storage.'
            ) from None

    def upload(self, filename, destination):
        try:
            with closing(
                boto3.client(
                    's3',
                    endpoint_url=destination['endpoint_url'],
                    region_name='auto',
                    aws_access_key_id=self.r2['access_key_id'],
                    aws_secret_access_key=self.r2['secret_access_key'],
                    config=Config(
                        signature_version='s3v4',
                        connect_timeout=10,
                        read_timeout=60,
                        retries={'mode': 'standard', 'total_max_attempts': 3},
                        s3={'addressing_style': 'path'},
                    ),
                )
            ) as client, filename.open('rb') as stream:
                result = client.put_object(
                    Bucket=destination['bucket'],
                    Key=destination['key'],
                    Body=stream,
                    ContentType=(
                        'image/webp'
                        if filename.suffix.lower() == '.webp'
                        else mimetypes.guess_type(str(filename))[0]
                    )
                    or 'application/octet-stream',
                )
            return dict(destination, etag=result.get('ETag'))
        except (BotoCoreError, ClientError, OSError):
            raise ImageError(
                'Cloudflare R2 upload failed; please try again later.'
            ) from None


def _generate(cache, prompt, channel, nick, album_id=None, snapshot=None):
    try:
        if album_id is None:
            result = cache.get(prompt, nick, channel)
        else:
            record = generate_album_image(
                MusicLibrary(cache.database),
                cache,
                album_id,
                nick,
                channel,
                include_metadata=False,
                snapshot=snapshot,
                exact_prompt=prompt,
                return_record=True,
            )
            result = f"#{album_id} {record['hosted_url']}\n{_album_url(album_id)}\n{_vote_hint(record['id'])}"
    except ImageError as exc:
        result = str(exc)
    except Exception as exc:  # noqa: BLE001 - worker must always deliver a safe result
        # Exceptions may contain request credentials; never echo or log their text.
        log.error('Image request failed (%s)', type(exc).__name__)
        result = 'Image request failed; check the bot storage and configuration.'
    _results.put((channel, f'{nick}: {result}'))


def _album_url(album_id):
    url = pmxbot.config.get('albums_url') or pmxbot.config.get('logs URL')
    if not url:
        base = pmxbot.config.get('web_base', '/').strip('/')
        url = f'http://{socket.getfqdn()}/{base}'
    return urls.append_path(url, f'albums/{album_id}')


def _vote_hint(image_id):
    return f'Image #{image_id} · !music up {image_id} or !music down {image_id}'


def _music_vote(parts, account):
    if len(parts) != 2 or not re.fullmatch(r'#?[0-9]{1,19}', parts[1]):
        return 'Usage: !music up|down|score|unvote <image ID>'
    image_id = int(parts[1].lstrip('#'))
    if not 0 < image_id < 2**63:
        return 'Invalid image ID.'
    try:
        library = MusicLibrary(image_database_path(pmxbot.config))
        with closing(library.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            up, down = music_scoring.vote(db, image_id, account, parts[0].lower())
    except LookupError:
        return f'Unknown album image #{image_id}.'
    except ValueError as exc:
        return str(exc)
    except (sqlite3.Error, OSError, ImageError):
        return 'Could not access image votes.'
    return f'Image #{image_id}: {up} up, {down} down, score {music_scoring.image_score(up, down):+.3f}'


@command()
def music(channel, nick, rest='', irc_account=None):
    """Select an album, look up an album ID or use up/down/score/unvote with an image ID."""
    parts = rest.split()
    if parts and parts[0].lower() in ('up', 'down', 'unvote', 'score'):
        return _music_vote(parts, irc_account)
    if not pmxbot.config.get('images_enabled', False):
        return 'Image generation is disabled; configure images_enabled to enable it.'
    if rest.strip():
        value = rest.strip()
        if value.startswith('#'):
            value = value[1:]
        if not re.fullmatch(r'[0-9]{1,19}', value) or not 0 < int(value) < 2**63:
            return 'Usage: !music [album ID]'
        album_id = int(value)
        try:
            cache = ImageCache(pmxbot.config)
            album = MusicLibrary(cache.database).get_album(album_id)
            image = cache.latest_album_image_record(album_id)
        except LookupError:
            return f'Unknown album ID: #{album_id}.'
        except ImageError as exc:
            return str(exc)
        except Exception:  # noqa: BLE001 - never expose storage details in IRC
            return 'Could not look up album image; check the bot storage and configuration.'
        return _cached_reply(album, image, include_id=True)
    try:
        library = MusicLibrary(image_database_path(pmxbot.config))
        with closing(library.connect()) as db:
            selected_album = music_scoring.select_album(db)
    except (sqlite3.Error, OSError, ImageError, ValueError):
        return 'Could not select an album. Check music storage and scoring settings.'
    if selected_album:
        return _start_image(
            None, channel, nick, None, album_data={'album_id': selected_album['id']}
        )
    # Bootstrap an empty catalog using the original configured quote libraries.
    configured = pmxbot.config.get('quote_libraries', {})
    libraries = (
        {
            name.lower(): library
            for name, library in configured.items()
            if isinstance(name, str) and isinstance(library, str) and library.strip()
        }
        if isinstance(configured, Mapping)
        else {}
    )
    selected = {}
    for name in ('band', 'album'):
        value, _, _ = quotes.Quotes.store.lookup(library=libraries.get(name, name))
        if not value:
            return f'No {name} entries found. Add one with !{name} add: <text>.'
        selected[name] = value
    return _start_image(
        None,
        channel,
        nick,
        None,
        album_data={
            'artist': selected['band'],
            'title': selected['album'],
        },
    )


def _album_details(album):
    def short(value):
        return ' '.join(value.split()).encode()[:100].decode(errors='ignore')

    return f"Band: {short(album['artist_name'])}; Album: {short(album['title'])}"


def _cached_reply(album, image, *, include_id=False):
    details = _album_details(album)
    if include_id:
        details += f"; Image #{image['id']}"
    link = f"#{album['id']} {image['hosted_url']}"
    reply = f'{details}; {link}'
    return reply if len(reply.encode()) <= 400 else [details, link]


def _selected_album(library, data, nick):
    if 'album_id' in data:
        return library.get_album(data['album_id'])
    return library.create_album(**data, created_by=nick)


def _record_selection(library, album_id):
    try:
        with closing(library.connect()) as db, db:
            music_scoring.selected(db, album_id)
    except (sqlite3.Error, OSError):
        log.warning('Could not store last music selection')


def _start_image(rest, channel, nick, acknowledgement, album_data=None):
    "Start or queue an image request with a command-specific acknowledgement."
    if not pmxbot.config.get('images_enabled', False):
        return 'Image generation is disabled; configure images_enabled to enable it.'
    if album_data is not None and pmxbot.config.get('irc_generation_standalone', False):
        return _queue_music(album_data, channel, nick)
    started = _busy.acquire(blocking=False)
    if not started and _pending.full():
        return 'The image request queue is full; please try again shortly.'
    try:
        cache = ImageCache(pmxbot.config)
        album_id = None
        snapshot = None
        if album_data is not None:
            library = MusicLibrary(cache.database)
            album = _selected_album(library, album_data, nick)
            album_id = album['id']
            snapshot = dict(
                album,
                genre=None,
                description=None,
                format=None,
                format_description=None,
            )
            from .music import album_prompt

            rest = album_prompt(snapshot, database=cache.database)
            acknowledgement = (
                f"Looking up or generating your album cover... {_album_details(album)}"
            )
        job = dict(
            target=_generate,
            args=(cache, rest, channel, nick),
            kwargs={'album_id': album_id, 'snapshot': snapshot},
            daemon=True,
        )
        if started:
            threading.Thread(**job).start()
        else:
            _pending.put_nowait(job)
            acknowledgement = (
                f'Image request queued ({_pending.qsize()} waiting). '
                f'{acknowledgement}'
            )
    except ImageError as exc:
        if started:
            _busy.release()
        return str(exc)
    except Exception:  # noqa: BLE001 - release the worker slot on startup failure
        if started:
            _busy.release()
        return 'Could not start image request; check the image configuration.'
    if album_id is not None:
        _record_selection(library, album_id)
    return acknowledgement


def _queue_music(album_data, channel, nick):
    try:
        from .jobs import JobStore

        cache = ImageCache(pmxbot.config)
        library = MusicLibrary(cache.database)
        album = _selected_album(library, album_data, nick)
        try:
            image = cache.latest_album_image_record(album['id'])
        except ImageError:
            pass  # Albums without hosted artwork still need a generation job.
        else:
            _record_selection(library, album['id'])
            reply = _cached_reply(album, image)
            lines = [reply] if isinstance(reply, str) else reply
            return lines + [_album_url(album['id']), _vote_hint(image['id'])]
        JobStore(cache.database).enqueue_music(
            library.get_album(album['id']), cache, nick, channel
        )
        _record_selection(library, album['id'])
        return f"Album cover queued... {_album_details(album)}; #{album['id']}"
    except Exception as exc:  # noqa: BLE001 - never expose credentials in IRC
        log.error('Could not enqueue IRC generation (%s)', type(exc).__name__)
        return 'Could not queue album cover; check the bot configuration.'


@execdelay('durable music results', None, 1, repeat=True)
def durable_music_results():
    # Drain persisted notifications even after switching back to local generation.

    if not pmxbot.config.get('images_enabled', False):
        return
    try:
        cache = ImageCache(pmxbot.config)
        # Avoid creating a job database just to poll legacy-only deployments.
        if not cache.database.is_file():
            return
        with closing(cache.read_connection()) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'generation_jobs'"
            ).fetchone():
                return
        from .jobs import JobStore

        store = JobStore(cache.database)
        job = store.take_irc_result()
        if not job:
            return
        if job['operation'] == 'create_album':
            from .creations import announcement

            result = announcement(job, pmxbot.config)
        elif job['status'] == 'failed':
            result = job['error']
        else:
            image = cache.get_image(job['result_image_id'])
            result = f"#{job['album_id']} {image['hosted_url']}\n{_album_url(job['album_id'])}"
    except LookupError:
        return
    except Exception as exc:  # noqa: BLE001 - scheduled polling must keep running
        log.error('Could not deliver IRC generation (%s)', type(exc).__name__)
        return
    yield SwitchChannel(job['channel'])
    yield from f"{job['requested_by']}: {result}".splitlines()
    if job['status'] == 'succeeded':
        yield _vote_hint(job['result_image_id'])


@execdelay('image results', None, 1, repeat=True)
def image_results():
    "Deliver worker results on the bot thread, preserving logging and silent mode."
    try:
        channel, result = _results.get_nowait()
    except queue.Empty:
        return
    try:
        job = _pending.get_nowait()
    except queue.Empty:
        _busy.release()
    else:
        try:
            threading.Thread(**job).start()
        except Exception:  # noqa: BLE001 - keep draining after a startup failure
            _, _, next_channel, nick = job['args']
            _results.put(
                (
                    next_channel,
                    f'{nick}: Could not start image request; check the image configuration.',
                )
            )
    yield SwitchChannel(channel)
    yield from result.splitlines()
