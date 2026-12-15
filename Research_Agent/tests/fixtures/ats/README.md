# ATS adapter fixtures

Where each file came from. None of them was read from the boards of the companies Research is checking.

- `gem_job_posts.json`: Gem's own public board (`api.gem.com/job_board/v0/gem/job_posts/`, documented in
  Gem's "The Job Board API" help article), read on 2026-12-15. One post, trimmed to the fields the adapter
  reads; the description text is shortened and the department and office ids are cut.
- `jazzhr_feed.xml`: the sample feed JazzHR documents in "Integrate JazzHR with Your Career Page/Website -
  Advanced Methods" (help.jazzhr.com), with the `<status>` and `<description>` elements the same article lists.
  No live feed with openings was read: JazzHR's own account feed answered 410 (career page inactive).
- `trinet_board.html`: TriNet's own public TriNet Hire board (`app.trinethire.com/companies/1-trinet-cloud/jobs`),
  read on 2026-12-15, trimmed to its job table. Scripts, styles, the location filter and signed asset links were
  removed. TriNet documents no API or feed for this board.

Dayforce and Paylocity have no fixture: neither has a documented public job feed that can be read without the
company's own enablement or a guessed address, so no adapter was written for them.
