Adaptive Music Scoring
======================

Using the bot
-------------

``!music`` chooses from all saved artist and album pairs, including releases
with artwork. The first request on an empty catalog uses the configured
band and album quote libraries. Once a release exists, adding a quote alone
does not add another candidate. Use Create album or
``MusicLibrary.create_album`` to expand the catalog. The normal prompt rules,
image cache and worker settings still apply. A selection may show cached
artwork without making a provider request.

Use ``!music 123`` to retrieve album 123's latest hosted artwork. This lookup
leaves selection history unchanged. Use the **image number** in the reply or
announcement to rate that specific version, even after newer artwork appears.

====================== ===================================================
Command                Effect
====================== ===================================================
``!music up 1842``      Approve image 1842 or replace your previous vote.
``!music down 1842``    Disapprove of image 1842 or replace your previous vote.
``!music unvote 1842``  Remove your vote.
``!music score 1842``   Show approvals, disapprovals and the smoothed score.
====================== ===================================================

The bot requests the IRCv3 ``account-tag`` capability on welcome. Only a
server-supplied account on the current message can change a vote. On networks
without that capability, or when signed out, users can still read scores.
Nicknames, client tags and web permissions confer no voting identity.
Each case-folded account gets one vote per linked image across channels
and nickname changes. Use one IRC network per database. A person with
multiple registered accounts can vote from each account.

Tuning and preview
------------------

Sign in as an application administrator and open **Adaptive Music Scoring**
at ``/admin/music_scoring``. Image generation and prompt management grants
alone do not provide access. **Preview chances** calculates exact probabilities
with the submitted settings without saving, drawing an album or generating an
image. **Save settings** and **Restore defaults** affect the next draw,
including draws by another process using the same database.

The first draw picks a pool. ``new_album_window_days`` defaults to 30 whole
days and accepts 1 through 3650. The comparison uses elapsed UTC time since
``albums.created_at``. An age from zero through the window counts as new.
Missing, unreadable or future timestamps count as established. Artist age,
release dates, generation history and subsequent edits never reset the clock.

The defaults are ``new_album_selection_probability = 0.667`` and
``established_album_selection_probability = 0.333``. The probabilities
must each be between 0 and 1 and sum to 1. Setting either to zero excludes
that pool while the other has candidates. If only one pool has albums, it
gets every draw.

Within a pool the second draw uses relative weights. The default formula is::

    R = (successes - invalid requests) / (successes + invalid requests + 4)
    image score = (up - down) / (up + down + 4)
    F = mean of rated image scores, or 0 without votes
    P = confirmed safety rejections / (confirmed safety rejections + 4)
    weight = max(0.05, 1 + 0.40 * R + 0.35 * F - 0.60 * P)
    chance = pool probability * weight / sum of weights in that pool

The four neutral observations temper small samples. One approval scores
0.2 while 20 approvals score about 0.833. Averaging gives each rated image
equal influence and prevents the number of images alone from raising a
release's weight. A first rejection costs 0.12 at the default penalty.
Successes and invalid requests alone determine reliability.

The three coefficients independently accept finite values from 0 to 10.
Zero turns off that factor.

* Raise ``reliability_weight`` to favor successes and discount invalid requests.
* Raise ``community_feedback_weight`` to amplify both approval and disapproval.
* Raise ``safety_penalty_weight`` to discount repeated confirmed rejections.
* Raise ``minimum_selection_weight`` to give poorly scoring albums a better
  chance. The range is 0.0001 to 1. Every eligible album retains positive weight.

For example, a new album with two successes, no invalid requests, one
rejection and a single image with three up and one down has R = 0.3333,
F = 0.25 and P = 0.2. Its weight is 1.1008. If its only new competitor
has neutral weight 1 and both pools exist, its overall chance is about
34.95%. The diagnostics show these components, raw counts, creation time
and last accepted automatic selection.

Reproducing the pool ratio
--------------------------

Run this Python snippet in the project environment. It uses the live draw
implementation and two synthetic neutral candidates, with no database or
network access.

.. code-block:: python

    import random
    from pmxbot.music_scoring import Selection, Settings

    rows = [dict(fresh=True, weight=1), dict(fresh=False, weight=1)]
    draw = Selection(rows, Settings()).draw
    rng = random.Random(42)
    new = sum(draw(rng)['fresh'] for _ in range(30000))
    print(new, 30000 - new, new / (30000 - new))

Seed 42 gives 20,011 new and 9,989 established selections, a ratio of
approximately 2.003 to 1. Individual runs can include consecutive repeats.

Storage and upgrades
--------------------

Back up the primary SQLite file before upgrading. Opening the music library
creates ``music_scoring``, ``music_selections``, ``music_votes`` and
``music_attempts`` transactionally and safely on repeated opens. Existing
dates and artwork stay intact. If a legacy catalog lacks ``created_at``,
old rows keep an unknown date and a trigger stamps future inserts. Existing
artwork and failure logs are never converted into observations. All albums
start with neutral weight 1.

Each actual album generation call records its start and completion, source,
outcome, album and saved image ID when available. Artist identity follows
the album. Manual creation uses the job's stable cache key until publication
assigns an album ID. An interrupted attempt without an outcome is neutral.
Cache hits and hosting retries add no attempts. A successful provider call
still counts if hosting fails. Only allowlisted diagnostic codes are copied
to the scoring table.

Explicit moderation codes or a structured content filter result count as
``safety_rejection``. An ordinary HTTP 400 or 422 counts as
``invalid_request``. Rate limits, timeouts, network and provider errors,
and unknown failures have no effect. Scoring never retries or rewrites a
prompt. The original job, image and failure histories remain available.
