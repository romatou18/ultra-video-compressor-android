 Review queue for files that cannot meet either target

 ▎ Continues the VMAF-gate work in this file. Already done and verified: resolution-aware
 ▎ candidate bar (7M@720p / 12M@1080p / 30M@4K), cq band --cq 28 --max-cq 32 --min-cq 24 with
 ▎ inverted-bound guards, escalate-on-size + VMAF-veto search, 15s frame-indexed VMAF sampling,
 ▎ atomic commit, push verification, no scaling. Originals of the other agent's code are in
 ▎ .review-backup-20260911/.

 Context

 The gate now catches bad encodes, but it has nowhere to put them. Two paths currently do the wrong
 thing at the end of the search:

 - recompress.py:520 — escalation hits --max-cq without reaching --min-saving. Prints SKIP and
   writes the file to processed_videos.log, so it is never reconsidered.
 - recompress.py:556 — backoff hits --min-cq with the score still under target. Prints WARN and
   commits the file anyway. Measured: two rafting clips committed at VMAF 82.77 and 83.33.

 Both are decisions only Romain can make, and an unattended 1,800-file run must never block on a
 human. So: park the file, keep going, decide later in one sitting.

 Outcome: every committed file either meets both targets or misses quality by less than
 --vmaf-slack. Anything worse is parked, untouched, with its measurements recorded.

 Already applied in the working tree

 - --vmaf-check-saving default 0 (systematic) — sampling costs ~6s, so a trigger threshold only
   creates a blind spot. Measured earlier: a file landing at -46% was never checked under a 50% bar.
 - New options --vmaf-slack (2.0), --review-queue, --review.
 - load_queue / save_queue / queue_file helpers. save_queue writes tmp + os.replace so a
   crash never leaves a half-written queue.

 Remaining work, all in recompress.py

 1. Queue instead of mis-handling (the two paths above)

 Saving miss (~line 520): replace the SKIP + log_fh.write with queue_file(..., "saving", ...).
 Crucially stop writing it to processed_videos.log — that is what currently makes the decision
 irreversible.

 Quality miss (~line 556): if score < args.vmaf_target - args.vmaf_slack, queue with reason
 "quality" and return without committing. Within slack, keep today's behaviour: commit with the
 existing [NOTE], since Romain asked for "or get near it".

 Record in both cases: orig_size, best_size, best_cq, best_vmaf, saving_pct, and the full
 attempts ladder [(cq, size, vmaf), ...] so the review has the evidence without re-encoding.

 2. Main loop honours the queue (recompress.py:848)

 Load the queue next to the skip list. Per file:
 - pending → skip silently, it is awaiting a decision; the main queue keeps flowing.
 - decided → pass the decision into process() as an override.
 - absent → normal path.

 3. Decisions

 ┌────────┬─────────────────────────────────────────────────────────────────────────────┐
 │ action │                           effect on the next run                            │
 ├────────┼─────────────────────────────────────────────────────────────────────────────┤
 │ keep   │ never recompress; write to processed_videos.log, drop from queue            │
 ├────────┼─────────────────────────────────────────────────────────────────────────────┤
 │ accept │ re-encode at best_cq and commit, bypassing both gates                       │
 ├────────┼─────────────────────────────────────────────────────────────────────────────┤
 │ retry  │ re-encode at a chosen cq, gates applied normally; requeue if it fails again │
 ├────────┼─────────────────────────────────────────────────────────────────────────────┤
 │ defer  │ leave pending                                                               │
 └────────┴─────────────────────────────────────────────────────────────────────────────┘

 process() grows an override parameter. accept/retry reuse the existing encode path with a
 fixed cq instead of the search — no new encoding code.

 4. --review mode

 Interactive, runs then exits. Per pending entry print the ladder and prompt [k]eep / [a]ccept / [r]etry cq / [d]efer. Writes decisions back and reports how many are ready. It does not encode:
 the next normal run applies them, which is what keeps review and batch independent.

 Concurrency: queue_file re-reads before writing and save_queue is atomic, so a review running
 alongside a batch is safe in practice. A simultaneous write to the same entry could still lose
 one; note it rather than adding locking.

 5. Reporting

 Add stats["queued"]. Summary line prints the pending count and the exact command to review them.
