How !music picks quotes
=======================

Each ``!music`` request picks one random band and one random album title.
The two draws are independent. If the combination is new, the bot saves
it. If it already exists, the bot reuses the album ID and follows the
existing artwork and cache rules. The combination has no rating.

Getting a new quote into rotation
---------------------------------

Add a quote with ``!band add: The Owls`` or ``!album add: Blue``.
For the next 15 minutes, each ``!music`` request gives waiting quotes
an 80% chance of being picked in their own library. That priority ends
on the quote's first automatic selection. When several quotes are waiting,
they share the priority equally. The other draw is independent, so a new
band and a new title can appear together.

The remaining 20% uses the usual weighted draw from the entire library,
including waiting quotes. If nothing is waiting, every draw uses the full
library. For example, with one new band and nine equally rated older bands,
the new band's chance on the next request is 82%. Its chance of appearing
within two requests is about 97%, assuming no other changes.

Someone must run ``!music`` during that window. Adding a quote does not
schedule generation or spend API credits. A queued request or cached
result counts as a selection. Looking up an album with ``!music 123``
and voting leave the priority window alone.

How votes work
--------------

Use the **image ID** in the announcement. If image 42 shows The Owls / Blue,
``!music up 42`` gives one upvote to The Owls and one to Blue. The Owls
now has better odds with any title. Blue has better odds with any band.

* ``!music up 42`` or ``!music down 42`` sets your vote.
* ``!music unvote 42`` removes it from both quotes.
* ``!music score 42`` shows that image's upvotes, downvotes and net votes.

Each IRC account gets one active vote per image across nicknames and
channels. Changing a vote replaces it. The bot requests IRCv3
``account-tag`` and requires a server-supplied account to change votes.
Anyone can read the totals. Web permissions are irrelevant. Use one IRC
network per database. A person with multiple accounts can vote from each.

The bot adds up active votes for each quote across all its partners and
images. A confirmed safety rejection reduces the odds of both quotes.
Timeouts, rate limits, other provider errors and successful generations
leave the ratings alone. Cache hits and upload retries add no attempts.

Admin settings and preview
--------------------------

Open **Adaptive Music Scoring** at ``/admin/music_scoring`` as an
administrator. **Preview chances** shows separate band and title lists
without saving, selecting anything or requesting artwork. **Save settings**
and **Restore defaults** take effect on the next request.

* **New quote window** defaults to 15 minutes and accepts 1 through 1440.
* **New quote probability** defaults to 0.8. Use 0 to disable priority
  or 1 to always pick a waiting quote when available.

Under **Adjust voting and safety weights**, increase the vote weight
to favor positive net votes or the safety penalty to discourage rejected
quotes. Both accept 0 through 10. The minimum weight keeps poorly rated
quotes eligible and accepts 0.0001 through 1.

The bot divides net votes by the total number of votes plus four. This
is equivalent to starting with two votes on each side. It tempers the
first few votes and keeps feedback between −1 and +1 regardless of how
many images or votes a quote accumulates. The extra votes appear only
in the calculation. IRC and the admin page still show actual counts.

The default calculation for each quote is::

    feedback = (upvotes - downvotes) / (upvotes + downvotes + 4)
    bonus = 0.35 * max(feedback, 0)
    penalty = 0.35 * max(-feedback, 0) + 0.60 * safety_rejections
    weight = max(0.05, (1 + bonus) / (1 + penalty))

A quote with no votes or rejections weighs 1. One upvote raises it to
1.07. Even 100 upvotes with no downvotes raise it only to about 1.337.
With the default vote weight, votes alone keep the weight between about
0.741 and 1.35. One confirmed rejection on a neutral quote lowers its
weight to 0.625. In a normal draw the chance is the quote's weight
divided by the total weight of its library.

Storage
-------

The bot reads the configured ``band`` and ``album`` quote libraries.
Each library groups equivalent text using the same case, whitespace and
Unicode normalization as the music catalog. The first matching entry
supplies the timestamp, so duplicate entries do not renew priority.
Manual releases can contribute votes and safety outcomes when their
names match quotes. Adding a release alone does not add a quote.

Back up the primary SQLite file before upgrading. The quote store adds
``quotes.added_at`` and stamps new entries in UTC. Existing undated quotes
stay eligible at normal priority. Opening the music library initializes
settings, last selections, provider attempts and image votes. These upgrades
are safe to rerun and preserve artwork. Scores are computed from current
votes and confirmed rejections without backfilling historical feedback.
