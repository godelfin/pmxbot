"""Offline selection, provider, identity and admin integration tests."""

# ruff: noqa: F811

import json
import random
from contextlib import closing
from dataclasses import asdict
from unittest.mock import Mock

import irc.client
import pytest
import requests

import pmxbot
from pmxbot import images, quotes
from pmxbot import music_scoring as scoring
from pmxbot.dictlib import ConfigDict
from pmxbot.irc import LoggingCommandBot, verified_account
from pmxbot.music import MusicLibrary, generate_album_image
from pmxbot.users import UserStore
from tests.unit.test_images import config, music_store, post, r2  # noqa: F401
from tests.unit.test_web_auth import web  # noqa: F401


@pytest.fixture
def catalog(config, music_store):
    cache = images.ImageCache(config)
    library = MusicLibrary(cache.database)
    library.create_album('Band', 'Old')
    library.create_album('Band', 'New')
    music_store.db.execute(
        'CREATE TABLE logs (id INTEGER, message TEXT, datetime TEXT)'
    )
    music_store.db.executemany(
        'INSERT INTO quotes(library, quote) VALUES (?, ?)',
        [('band', 'Band'), ('band', 'Other'), ('album', 'Old'), ('album', 'New')],
    )
    return library, cache


def scores(library, **options):
    with closing(library.connect()) as db:
        return scoring.quote_pools(db, scoring.Settings(**options), {})


@pytest.mark.parametrize('kind', ['band', 'album'])
def test_new_quote_priority_then_normal_after_selection_or_expiry(catalog, kind):
    library, _ = catalog
    assert quotes.quote_command('add: Fresh', library=kind) == f'{kind} added!'
    pool = scores(library)[kind]
    assert [q['waiting'] for q in pool] == [False, False, True]
    rng = random.Random(42)
    hits = sum(scoring.draw(pool, rng) == 'Fresh' for _ in range(10000))
    assert hits / 10000 == pytest.approx(0.8 + 0.2 / 3, abs=0.015)
    pair = ('Fresh', 'Old') if kind == 'band' else ('Band', 'Fresh')
    album = library.create_album(*pair)
    with closing(library.connect()) as db, db:
        scoring.selected(db, album['id'])
    assert all(q['chance'] == pytest.approx(1 / 3) for q in scores(library)[kind])
    quotes.quote_command('add: Expired', library=kind)
    with closing(library.connect()) as db, db:
        db.execute(
            "UPDATE quotes SET added_at=datetime('now','-16 minutes') WHERE quote='Expired'"
        )
    assert not scores(library)[kind][-1]['waiting']
    assert scores(library, recent_quote_minutes=20)[kind][-1]['waiting']


def test_waiting_quotes_share_boost_without_duplicate_tickets(catalog, music_store):
    library, _ = catalog
    for value in ('Fresh', ' ＦＲＥＳＨ ', 'Another'):
        music_store.add(value, library='album')
    pools = scores(library)
    assert [q['chance'] for q in pools['album']] == pytest.approx(
        [0.05, 0.05, 0.45, 0.45]
    )
    assert [q['chance'] for q in pools['band']] == [0.5, 0.5]


def test_upgrade_preserves_old_quotes_and_images(config, post):
    cache = images.ImageCache(config)
    cache.get('historical')
    library = MusicLibrary(cache.database)
    album = library.create_album('Band', 'Title')
    library.record_image(album['id'], cache.cache_key('historical'))
    with closing(library.connect()) as db, db:
        db.execute(
            'CREATE TABLE quotes (quoteid INTEGER PRIMARY KEY, library TEXT, quote TEXT)'
        )
        db.execute("INSERT INTO quotes VALUES (17,'band','Band')")
        db.execute('CREATE TABLE logs (id INTEGER, message TEXT, datetime TEXT)')
    assert not scores(library)['band'][0]['waiting']
    for _ in range(2):
        with closing(quotes.SQLiteQuotes(config['database'])) as store:
            assert store.db.execute(
                'SELECT added_at FROM quotes WHERE quoteid=17'
            ).fetchone() == (None,)
        old = scores(library)['band'][0]
        assert not old['waiting'] and old['weight'] == 1
        assert cache.latest_album_image_record(album['id'])['id'] == 1
    with closing(quotes.SQLiteQuotes(config['database'])) as store:
        store.add('Fresh', library='band')
    assert scores(library)['band'][1]['waiting']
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
        row = scores(library)['band'][0]
        attempt = db.execute('SELECT * FROM music_attempts').fetchone()
        assert attempt['outcome'] == category
        assert attempt['provider_error_code'] == (
            'rate_limit_exceeded' if category == 'rate_limit' else None
        )
        assert attempt['started_at'] and attempt['completed_at']
        assert not row['safety'] and row['weight'] == 1


def test_confirmed_safety_and_floor(catalog, post):
    library, cache = catalog
    for i, code in enumerate(
        ['moderation_blocked', 'content_policy_violation', 'content_filter'], 1
    ):
        post.side_effect = failure(400, code)
        with pytest.raises(images.ImageError):
            generate_album_image(library, cache, 1)
        pools = scores(library)
        for kind in ('band', 'album'):
            affected, unaffected = pools[kind]
            assert affected['safety'] == i
            assert affected['weight'] == pytest.approx(1 / (1 + 0.6 * i))
            assert unaffected['weight'] == 1
    assert scores(library, safety_penalty_weight=10)['band'][0]['weight'] == 0.05
    assert scores(library, safety_penalty_weight=0)['album'][0]['weight'] == 1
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
    assert scores(library)['band'][0]['safety'] == 1


def test_success_cache_hits_and_upload_retries_leave_ratings_neutral(catalog, post, r2):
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
        assert scores(library)['album'][1]['weight'] == 1
        assert db.execute('SELECT count(*) FROM music_attempts').fetchone()[0] == 1
        assert tuple(
            db.execute('SELECT image_id, source FROM music_attempts').fetchone()
        ) == (1, 'irc')


def test_live_settings_pick_independent_quotes_and_keep_explicit_lookup(
    catalog, music_store, config, post
):
    library, cache = catalog
    config['irc_generation_standalone'] = True
    generate_album_image(library, cache, 1)
    with closing(library.connect()) as db, db:
        scoring.Settings(recent_quote_probability=1).save(db)
    for kind, value in [('band', 'First'), ('album', 'Blue'), ('band', 'Second')]:
        music_store.add(value, library=kind)
    assert 'Album: Old' in images.music('#music', 'a', '#1')
    result = images.music('#music', 'a')
    assert 'Album: Blue; #3' in result
    assert library.get_album(3)['artist_name'] in ('First', 'Second')
    assert 'Album cover queued' in images.music('#music', 'a')
    assert library.get_album(4)['artist_name'] != library.get_album(3)['artist_name']
    assert not any(q['waiting'] for q in scores(library)['band'])
    post.assert_called_once()


def test_votes_follow_each_quote_across_different_partners(catalog, post):
    library, cache = catalog
    third = library.create_album('Other', 'Old')
    for album_id in (1, 2, third['id']):
        generate_album_image(library, cache, album_id)

    def up(image_id):
        return images.music('#test', 'nick', f'up {image_id}', irc_account='user')

    up(1)  # Band / Old
    pools = scores(library)
    for pool in pools.values():
        assert [q['up'] for q in pool] == [1, 0]
        assert pool[0]['chance'] > pool[1]['chance']
    up(2)  # Band / New
    up(3)  # Other / Old
    for pool in scores(library).values():
        assert [q['up'] for q in pool] == [2, 1]
        assert [q['feedback'] for q in pool] == pytest.approx([2 / 6, 1 / 5])
        assert [q['weight'] for q in pool] == pytest.approx([1 + 0.35 / 3, 1.07])
    images.music('#test', 'nick', 'unvote 1', irc_account='user')
    for pool in scores(library).values():
        assert [q['chance'] for q in pool] == [0.5, 0.5]


def rated_quote(up, down, safety=0):
    return {
        'up': up,
        'down': down,
        'safety': safety,
        'added_at': None,
        'last_selected': None,
    }


@pytest.mark.parametrize(
    'up,down,feedback',
    [(0, 0, 0), (1, 0, 0.2), (0, 1, -0.2), (51, 50, 1 / 105), (1000, 1000, 0)],
)
def test_feedback_smoothed_by_total_votes(up, down, feedback):
    quote = rated_quote(up, down)
    scoring._set_chances([quote], scoring.Settings(), '2026-01-01', '2026-01-02')
    assert quote['feedback'] == pytest.approx(feedback)


def test_heavy_voting_has_bounded_influence():
    popular = rated_quote(1_000_000, 0)
    unpopular = rated_quote(0, 1_000_000)
    neutral = rated_quote(0, 0)
    pool = [popular, unpopular, neutral]
    scoring._set_chances(pool, scoring.Settings(), '2026-01-01', '2026-01-02')
    assert 1.34 < popular['weight'] < 1.35
    assert 1 / 1.35 < unpopular['weight'] < 0.75
    assert popular['chance'] / neutral['chance'] < 1.35
    assert sum(q['chance'] for q in pool) == pytest.approx(1)

    rejected = rated_quote(1_000_000, 0, safety=1)
    scoring._set_chances(
        [rejected, neutral], scoring.Settings(), '2026-01-01', '2026-01-02'
    )
    assert rejected['chance'] < neutral['chance']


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
    assert '0 up, 20 down, net -20' in command('score 2')
    pools = scores(library)
    for row in (pools['band'][0], pools['album'][1]):
        assert (row['up'], row['down']) == (1, 20)
        assert row['feedback'] == pytest.approx(-19 / 25)
        assert row['chance'] < 0.5
    assert scores(library, community_feedback_weight=0)['album'][1]['weight'] == 1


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
        ('recent_quote_minutes', 0),
        ('recent_quote_minutes', 1.2),
        ('recent_quote_probability', 'nan'),
        ('community_feedback_weight', '-inf'),
        ('safety_penalty_weight', 11),
        ('minimum_selection_weight', 0),
        ('recent_quote_probability', 1.1),
        ('recent_quote_probability', -0.5),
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
    with closing(quotes.SQLiteQuotes(pmxbot.config.database)) as store:
        store.db.execute(
            "INSERT INTO quotes(library,quote) VALUES ('band','Untrusted <tag>')"
        )
        store.db.execute(
            "INSERT INTO quotes(library,quote,added_at) VALUES ('band','Recent',datetime('now','-7 minutes'))"
        )
        store.db.execute("INSERT INTO quotes(library,quote) VALUES ('album','Title')")
    data = dict(asdict(scoring.Settings()), recent_quote_minutes=3, operation='preview')
    assert web.request(path, 'POST', data)['status'] == 403
    data['csrf_token'] = web.token(path)
    preview = web.request(path, 'POST', data)
    assert preview['status'] == 200
    assert 'Unsaved preview' in preview['body'] and '50%' in preview['body']
    assert 'Untrusted &lt;tag&gt;' in preview['body']
    assert '90%' in web.request(path)['body']
    data['operation'] = 'save'
    error = web.request(path, 'POST', dict(data, recent_quote_probability='nan'))
    assert error['status'] == 400 and 'finite number' in error['body']
    assert web.request(path, 'POST', data)['status'] == 303
    assert '50%' in web.request(path)['body']
    with closing(library.connect()) as db:
        assert scoring.Settings.load(db).recent_quote_minutes == 3
        assert not db.execute('SELECT * FROM music_selections').fetchall()
        assert not db.execute('SELECT * FROM music_attempts').fetchall()
    assert web.request(path, 'POST', dict(data, operation='reset'))['status'] == 303
    with closing(library.connect()) as db:
        assert scoring.Settings.load(db) == scoring.Settings()
