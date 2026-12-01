# Live probe of fix/delegation-ux on slate-fix-deleg

Deployed fix/delegation-ux bc6a5f5 plus 4bbab9f (isolated speech model volumes) plus a throwaway merge of fix/guard-readonly-clicks, as Modal app slate-fix-deleg with slate-fix-deleg-stt, Gemini TTS and its own browser sandbox, using a read-only copy of the live Hermes login. The device was a ProtocolDevice playing U5's natural speech clips.

| Step | Turn | What happened |
|---|---|---|
| 1 | "Research three noise-cancelling headphones under $350 ..." | start_background_task, first reply 14.7 s, outcome completed. The worker run started 3 subagents, joined all 3 inside the same run, kept working, reported, and ended finished after 353 s. |
| 2 | "Hey Slate, how's that going?" while it ran | list_tasks ("Checking on your tasks"), first reply 5.9 s: "It's still running, with all three headphone lookups underway in parallel. None has finished yet." |
| 3 | Result announcement | Delivery dt0d91...-1, outcome completed, played sent, ledger spoken_at set. Summary ends on a whole sentence. |
| 4 | "Help me plan a weekend trip ... Chicago ..." then socket dropped | Task ran 3 subagents and finished offline (516 s). On reconnect the result was delivered once with outcome completed, played sent, spoken_at set. |

Earlier pass: the three sites request was answered inline without a background task, and "how's that going?" then called list_tasks and said honestly that nothing was running and no result was recorded.

Cleanup: slate-fix-deleg, slate-fix-deleg-stt and slate-fix-deleg-browser stopped with modal app stop; /hermes/auth.json deleted from slate-fix-deleg-hermes; live slate-hermes auth.json SHA-256 prefix 178f8478bc68d2c4 before and after.
