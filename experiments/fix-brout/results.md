# Live probe of fix/browser-outcome-ux on slate-fix-brout

Deployed fix/browser-outcome-ux 5f51f71 plus 4bbab9f, which gives the experiment its own speech model volumes, as Modal app slate-fix-brout with slate-fix-brout-stt, Gemini TTS and its own browser sandbox. The probe was a ProtocolDevice playing U1's natural speech clips, and the run used a read-only copy of the live Hermes login.

| Turn | Transcript | Tool frames and labels | Outcome | Final reply |
|---|---|---|---|---|
| dead_domain | Use the browser to open non-existent.invalid and tell me what is on the home page. | browser_navigate "Opening a webpage", report_outcome "Checking it worked" | unsuccessful | The browser blocked the address as private or internal, so I couldn't view a home page. |
| background_ack | Compare the latest MacBook Air and Dell XPS-13 specs ... | start_background_task "Starting it in the background" | completed | Started in the background: Compare MacBook Air and Dell XPS 13. I'll tell you when it's done. |
| approve_first_deny_rest | Go to httpbin.org, forms post page, fill out customer name, Alex Tester, with a medium pizza order, and submit the form. | browser_navigate, browser_type, browser_click, report_outcome, all labelled | unable_to_continue | That didn't work. You declined the next OK it needed, so it stopped there after the steps you allowed. The form was filled with Alex Tester and medium pizza, but submission was blocked because approval was denied. |

The background task's announcement arrived later with outcome completed and was acknowledged with played.

A first pass of the approval turn (approve_then_deny in probe-results.json) approved every step, because the agent drove the form with browser_cdp and the guard named each step "Run browser cdp, which may change something", so the probe's submit rule never matched. That pass ended unsuccessful (no checked report). The httpbin form only echoes its input, so nothing real happened.

Cleanup: slate-fix-brout, slate-fix-brout-stt and slate-fix-brout-browser stopped with modal app stop; /hermes/auth.json deleted from slate-fix-brout-hermes; live slate-hermes auth.json SHA-256 prefix b21cd672dbf76c0f before and after.
