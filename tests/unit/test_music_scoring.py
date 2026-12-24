"""Offline selection, provider, identity and admin integration tests."""

# ruff: noqa: F811

import json
import random
from contextlib import closing
from dataclasses import asdict, replace
from unittest.mock import Mock

import irc.client
import pytest
import requests

import pmxbot
from pmxbot import images
from pmxbot import music_scoring as scoring
from pmxbot.dictlib import ConfigDict
from pmxbot.irc import LoggingCommandBot, verified_account
from pmxbot.music import MusicLibrary, generate_album_image
from pmxbot.users import UserStore
from tests.unit.test_images import config, post, r2  # noqa: F401
from tests.unit.test_web_auth import web  # noqa: F401


@pytest.fixture
def catalog(config):
    cache = images.ImageCache(config)
    library = MusicLibrary(cache.database)
    library.create_album('Band', 'Old')
    library.create_album('Band', 'New')
    with closing(library.connect()) as db, db:
        db.execute(
            "UPDATE albums SET created_at = datetime('now', '-31 days') WHERE id = 1"
        )
        db.execute("UPDATE artists SET created_at = '1999-01-01'")
    return library, cache


def test_seeded_distribution_and_age(catalog):
    library, _ = catalog
    settings = scoring.Settings()
    with closing(library.connect()) as db:
        rows = scoring.diagnostics(db, settings)
        assert [r['fresh'] for r in rows] == [False, True]
        selection = scoring.Selection(rows, settings)
        assert rows[1]['chance'] == pytest.approx(0.667)
        rng = random.Random(42)
        count = sum(selection.draw(rng)['fresh'] for _ in range(30000))
        assert count / 30000 == pytest.approx(0.667, abs=0.01)
        assert scoring.Selection([], settings).draw() is None
        for row in rows:
            assert scoring.Selection([row], settings).draw() == row
            assert row['chance'] == 1
        assert all(
            r['fresh']
            for r in scoring.diagnostics(
                db, replace(settings, new_album_window_days=32)
            )
        )
        assert not db.execute('SELECT * FROM music_selections').fetchall()


def test_within_pool_weighted_distribution():
    rows = [{'fresh': True, 'weight': weight} for weight in (0.25, 1)]
    rng = random.Random(42)
    selection = scoring.Selection(rows, scoring.Settings())
    count = sum(selection.draw(rng) is rows[0] for _ in range(10000))
    assert count / 10000 == pytest.approx(0.2, abs=0.015)


def test_upgrade_preserves_undated_album_and_image(config, post):
    cache = images.ImageCache(config)
    cache.get('historical')
    key = cache.cache_key('historical')
    with closing(cache.connect()) as db:
        db.executescript(
            """
            CREATE TABLE artists (id INTEGER PRIMARY KEY, name TEXT, normalized_name TEXT UNIQUE, created_by TEXT);
            INSERT INTO artists VALUES(9, 'A', 'a', 'alice');
            CREATE TABLE albums (id INTEGER PRIMARY KEY AUTOINCREMENT, artist_id INTEGER,
                title TEXT, normalized_title TEXT, created_by TEXT, genre TEXT, format TEXT,
                format_description TEXT, description TEXT, UNIQUE(artist_id, normalized_title));
            INSERT INTO albums(id, artist_id, title, normalized_title) VALUES (17, 9, 'Old', 'old');
            CREATE TABLE album_images (album_id INTEGER, cache_key TEXT, PRIMARY KEY(album_id, cache_key));
        """
        )
        db.execute('INSERT INTO album_images VALUES(17, ?)', (key,))
    library = MusicLibrary(cache.database)
    library.create_album('A', 'Old')
    library.create_album('A', 'Recent')
    for _ in range(2):
        with closing(library.connect()) as db:
            old, new = scoring.diagnostics(db, scoring.Settings())
            assert old['created_at'] is None and not old['fresh']
            assert old['attempts'] == old['up'] == old['down'] == 0
            assert old['weight'] == new['weight'] == 1
            assert new['fresh'] and new['created_at']
        assert cache.latest_album_image_record(17)['id'] == 1
    post.assert_called_once()


def failure(status, code):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(
        {'error': {'code': code, 'message': 'safety'}}
    ).encode()
    return requests.HTTPError(response=response)


@pytest.mark.parametrize(
    'error,category',
    [
        (failure(429, 'rate_limit_exceeded'), 'rate_limit'),
        (failure(503, 'server_error'), 'provider_error'),
        (requests.Timeout(), 'timeout'),
        (requests.ConnectionError(), 'provider_error'),
        (RuntimeError('sensitive'), 'unknown_failure'),
        (failure(400, 'bad_size'), 'invalid_request'),
    ],
)
def test_failure_categories(catalog, post, error, category):
    library, cache = catalog
    post.side_effect = error
    with pytest.raises((images.ImageError, RuntimeError)):
        generate_album_image(library, cache, 1)
    with closing(library.connect()) as db:
        row = scoring.diagnostics(db, scoring.Settings())[0]
        attempt = db.execute('SELECT * FROM music_attempts').fetchone()
        assert attempt['outcome'] == category
        assert attempt['provider_error_code'] == (
            'rate_limit_exceeded' if category == 'rate_limit' else None
        )
        assert attempt['started_at'] and attempt['completed_at']
        assert row['attempts'] == 1 and not row['safety']
        assert row['weight'] == pytest.approx(
            0.92 if category == 'invalid_request' else 1
        )


def test_confirmed_safety_and_floor(catalog, post):
    library, cache = catalog
    for i, code in enumerate(
        ['moderation_blocked', 'content_policy_violation', 'content_filter'], 1
    ):
        post.side_effect = failure(400, code)
        with pytest.raises(images.ImageError):
            generate_album_image(library, cache, 1)
        with closing(library.connect()) as db:
            row = scoring.diagnostics(db, scoring.Settings())[0]
            assert row['reliability'] == 0 and row['safety'] == i
            assert row['weight'] == pytest.approx(1 - 0.6 * i / (i + 4))
            assert (
                scoring.diagnostics(db, scoring.Settings(safety_penalty_weight=10))[0][
                    'weight'
                ]
                == 0.05
            )
            assert (
                scoring.diagnostics(db, scoring.Settings(safety_penalty_weight=0))[0][
                    'weight'
                ]
                == 1
            )
    assert post.call_count == 3


def test_responses_filter(catalog, post):
    library, cache = catalog
    cache.image_api = 'responses'
    post.return_value.json.return_value = {
        'status': 'incomplete',
        'incomplete_details': {'reason': 'content_filter'},
    }
    with pytest.raises(images.ImageError):
        generate_album_image(library, cache, 1)
    with closing(library.connect()) as db:
        assert scoring.diagnostics(db, scoring.Settings())[0]['safety'] == 1


def test_cache_hits_and_upload_retries_do_not_vote_for_reliability(catalog, post, r2):
    library, cache = catalog
    r2.put_object.side_effect = images.ClientError(
        {'Error': {'Code': '500'}}, 'PutObject'
    )
    with pytest.raises(images.ImageError):
        generate_album_image(library, cache, 2, 'a', '#music')
    r2.put_object.side_effect = None
    for _ in range(2):
        generate_album_image(library, cache, 2, 'a', '#music')
    post.assert_called_once()
    with closing(library.connect()) as db:
        row = scoring.diagnostics(db, scoring.Settings())[1]
        assert row['fresh'] and row['attempts'] == row['successes'] == 1
        assert row['weight'] == pytest.approx(1.08)
        assert tuple(
            db.execute('SELECT image_id, source FROM music_attempts').fetchone()
        ) == (1, 'irc')


def test_command_uses_live_settings_and_explicit_lookup(catalog, post, config):
    library, cache = catalog
    config['irc_generation_standalone'] = True
    for album_id in (1, 2):
        generate_album_image(library, cache, album_id)
    for probability, title in [(0, 'Old'), (1, 'New')]:
        with closing(library.connect()) as db, db:
            scoring.Settings(
                new_album_selection_probability=probability,
                established_album_selection_probability=1 - probability,
            ).save(db)
        assert f'Album: {title}' in images.music('#music', 'a')[0]
        assert 'Album: Old' in images.music('#music', 'a', '#1')
        with closing(library.connect()) as db:
            assert (
                db.execute('SELECT count(*) FROM music_selections').fetchone()[0]
                == probability + 1
            )
    assert post.call_count == 2


def test_account_votes_and_aggregation(catalog, post, config):
    library, cache = catalog
    for prompt in ('one', 'two'):
        cache.get(prompt)
        library.record_image(2, cache.cache_key(prompt))
    config['images_enabled'] = False

    def command(text, account=None):
        return images.music('#music', 'nick', text, irc_account=account)

    assert 'verified' in command('up 1')
    for value in ('0', '-1', 'abc', '9' * 100, '42'):
        assert command('up ' + value, 'a').startswith(('Invalid', 'Usage', 'Unknown'))
    assert '1 up, 0 down' in command('up #1', 'A')
    assert '1 up, 0 down' in command('up 1', 'a')
    assert '0 up, 1 down' in command('down 1', 'a')
    assert '0 up, 0 down' in command('unvote 1', 'a')
    assert '1 up, 0 down' in command('up 1', 'a')
    for i in range(20):
        command('down 2', str(i))
    assert '0 up, 20 down, score -0.833' in command('score 2')
    with closing(library.connect()) as db:
        rows = scoring.diagnostics(db, scoring.Settings(new_album_window_days=60))
        assert rows[0]['community'] == 0
        assert (rows[1]['up'], rows[1]['down']) == (1, 20)
        assert rows[1]['community'] == pytest.approx((1 / 5 - 20 / 24) / 2)
        scoring.Selection(rows, scoring.Settings())
        assert rows[1]['chance'] < rows[0]['chance']
        assert (
            scoring.diagnostics(db, scoring.Settings(community_feedback_weight=0))[1][
                'weight'
            ]
            == 1
        )


def test_server_account_dispatch(catalog, post, config, monkeypatch):
    library, cache = catalog
    generate_album_image(library, cache, 1)
    monkeypatch.setattr(pmxbot, 'config', ConfigDict(**config, log_channels=[]))
    bot = LoggingCommandBot.__new__(LoggingCommandBot)
    bot.out = Mock()
    for nick, method in [('alice', bot.on_pubmsg), ('alias', bot.on_privmsg)]:
        event = irc.client.Event(
            'pubmsg',
            irc.client.NickMask(nick + '!u@host'),
            '#test',
            ['!music up 1'],
            [{'key': 'account', 'value': 'verified'}],
        )
        method(None, event)
        assert '1 up, 0 down' in bot.out.call_args.args[1]
    for tags in (
        [],
        [{'key': '+account', 'value': 'spoof'}],
        [{'key': 'account', 'value': '*'}],
    ):
        event.tags = tags
        assert verified_account(event) is None
        bot.on_pubmsg(None, event)
        assert 'verified IRC account' in bot.out.call_args.args[1]


@pytest.mark.parametrize(
    'key,invalid',
    [
        ('new_album_window_days', 0),
        ('new_album_window_days', 1.2),
        ('reliability_weight', 'nan'),
        ('community_feedback_weight', '-inf'),
        ('safety_penalty_weight', 11),
        ('minimum_selection_weight', 0),
        ('new_album_selection_probability', 1.1),
        ('established_album_selection_probability', 0.5),
    ],
)
def test_validation(key, invalid):
    with pytest.raises(ValueError):
        scoring.Settings.parse(dict(asdict(scoring.Settings()), **{key: invalid}))


def test_admin_settings_and_diagnostics(web):
    path = '/admin/music_scoring'
    assert web.request(path)['status'] == 404
    with closing(UserStore(pmxbot.config.database)) as store:
        store.update(
            web.user_id, can_generate_images=True, can_manage_prompt_rules=True
        )
        web.login()
        assert web.request(path)['status'] == 403
        assert web.request(path, 'POST')['status'] == 403
        store.bootstrap_admin('Alice')
    web.login()
    assert web.base + path in web.request('/')['body']
    library = MusicLibrary(images.image_database_path(pmxbot.config))
    library.create_album('Untrusted <tag>', 'Album')
    with closing(library.connect()) as db, db:
        db.execute(
            "UPDATE albums SET created_at = datetime('now', '-7 days') WHERE id=1"
        )
    data = dict(
        asdict(scoring.Settings()), new_album_window_days=3, operation='preview'
    )
    assert web.request(path, 'POST', data)['status'] == 403
    data['csrf_token'] = web.token(path)
    preview = web.request(path, 'POST', data)
    assert preview['status'] == 200
    assert 'Unsaved preview' in preview['body'] and '33.3%' in preview['body']
    assert 'Untrusted &lt;tag&gt;' in preview['body']
    assert '2 new' in web.request(path)['body']
    data['operation'] = 'save'
    error = web.request(path, 'POST', dict(data, reliability_weight='nan'))
    assert error['status'] == 400 and 'finite number' in error['body']
    assert web.request(path, 'POST', data)['status'] == 303
    assert '1 established' in web.request(path)['body']
    with closing(library.connect()) as db:
        assert scoring.Settings.load(db).new_album_window_days == 3
        assert not db.execute('SELECT * FROM music_selections').fetchall()
        assert not db.execute('SELECT * FROM music_attempts').fetchall()
    assert web.request(path, 'POST', dict(data, operation='reset'))['status'] == 303
    with closing(library.connect()) as db:
        assert scoring.Settings.load(db) == scoring.Settings()
