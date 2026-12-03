"""Middle Manager Command Center: the local web app that shows the user everything
mm needs from them, live from ``.mm/state.db``, and takes their answers straight
back into state.

- :mod:`server` is the stdlib HTTP server (loopback only; Host, Origin and token
  checks). The supervisor starts it; ``mm app serve`` runs it in the foreground.
- :mod:`web` is the page frame: the title bar, the nav and route registries, and
  the extension points a later section (Maps, Routines) uses.
- :mod:`pages` holds the four sections: Your desk (the deck, on the home page with
  :mod:`home`'s plan lanes and Live operations), Replies (Slack
  mentions), Proposals (documents to comment on) and History.
- :mod:`wake` records what the browser asked for and raises the events that wake
  the manager; it also tracks when the manager last checked in.
- :mod:`docs` and :mod:`inbox` are the stores behind Proposals and Replies.
- :mod:`cli` is ``mm app``, ``mm doc`` and ``mm inbox``.
"""
